"""Read Spaceship DNS and project the status of managed DNS and mail records."""

import json
import re
from urllib import error, request


class NoRedirect(request.HTTPRedirectHandler):
    """Keep provider and Observe credentials bound to their selected origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def host_name(value):
    """Normalize a DNS name for comparisons against Terraform and inventory."""
    return value.rstrip(".").lower()


def record_key(row):
    """Compare the routing payload of each managed address or mail record."""
    kind = row["type"]
    owner = host_name(row["name"])
    if kind in ("A", "AAAA"):
        target = row["address"]
    elif kind == "MX":
        target = (host_name(row["exchange"]), int(row["preference"]))
    elif kind == "CNAME":
        target = host_name(row["cname"])
    else:
        return None
    return kind, owner, target


def provider_records(domain, credentials):
    """Fetch the configured zone using only Spaceship's read endpoint."""
    if not re.fullmatch(r"(?=.{4,253}$)[a-z0-9-]+(?:\.[a-z0-9-]+)+", domain):
        raise ValueError("Invalid Spaceship domain")
    if credentials.stat().st_mode & 0o077:
        raise ValueError("Spaceship credential file must be private")
    keys = json.loads(credentials.read_text())
    headers = {"X-API-Key": keys["spaceship_api_key"], "X-API-Secret": keys["spaceship_api_secret"]}
    client = request.build_opener(request.ProxyHandler({}), NoRedirect())
    records = []
    for offset in range(0, 2000, 100):
        url = f"https://spaceship.dev/api/v1/dns/records/{domain}?take=100&skip={offset}"
        try:
            with client.open(request.Request(url, headers=headers), timeout=15) as response:
                payload = json.loads(response.read(2 * 1024 * 1024))
        except error.HTTPError as exc:
            raise ValueError(f"Spaceship DNS read returned HTTP {exc.code}") from None
        items, total = payload["items"], payload["total"]
        if not isinstance(items, list) or len(items) > 100 or not isinstance(total, int):
            raise ValueError("Spaceship returned an invalid DNS record page")
        records.extend(items)
        if len(records) == total:
            return records
        if not items or len(records) > total or total > 2000:
            raise ValueError("Spaceship returned inconsistent DNS pagination")
    raise ValueError("Spaceship zone exceeds the configured poll limit")


def summarize_dns(records, expected):
    """Compare managed routing and report mail DNS without exposing TXT values."""
    actual = {record_key(row) for row in records if row.get("type") in ("A", "AAAA", "MX", "CNAME")}
    desired = {record_key(row) for row in expected if row.get("type") in ("A", "AAAA", "MX", "CNAME")}
    missing_dns = sorted({f"{kind} {name}" for kind, name, value in desired - actual if kind != "MX"})
    missing_mx = any(kind == "MX" for kind, _, _ in desired - actual)
    exchanges = sorted({f"{row['exchange']} (priority {row['preference']})" for row in records
                        if row.get("type") == "MX" and host_name(row["name"]) == "@"})
    text = [(host_name(row["name"]), row.get("value", "")) for row in records if row.get("type") == "TXT"]
    mail = {
        "MX": bool(exchanges),
        "SPF": any(name == "@" and value.casefold().startswith("v=spf1") for name, value in text),
        "DKIM": any("._domainkey" in host_name(row["name"]) and row.get("type") in ("TXT", "CNAME")
                    for row in records),
        "DMARC": any(name == "_dmarc" and value.casefold().startswith("v=dmarc1") for name, value in text),
    }
    return {
        "dns_status": "degraded" if missing_dns or not records else "healthy",
        "dns_summary": (f"{len(records)} records. Managed DNS differences: {', '.join(missing_dns)}."
                        if missing_dns else f"{len(records)} records. Managed address and alias records match Terraform."),
        "mail_status": "healthy" if all(mail.values()) and not missing_mx else "degraded",
        "mail_summary": "; ".join(f"{name} {'present' if present else 'missing'}"
                                 for name, present in mail.items())
                        + (". Terraform MX differs." if missing_mx else ".")
                        + (" Routes: " + ", ".join(exchanges) if exchanges else ""),
    }
