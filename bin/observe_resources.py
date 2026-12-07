"""Project non-secret Terraform resource and SSH inventory fields for Observe."""

import re

from observe_ssh_snapshot import KEY_TYPES, utc_date

USERNAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,47}")
REGION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def leaf(value):
    """Display the name from a Terraform resource reference."""
    return (value or "").rsplit("/", 1)[-1]


def property_text(value):
    """Format a selected detail as a readable line."""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, list):
        return ", ".join(str(part) for part in value)
    return str(value) if value is not None else ""


def summarize(properties):
    """Join selected properties into bounded plain text."""
    lines = [f"{label}: {text}" for label, value in properties if (text := property_text(value))]
    return "\n".join(lines).encode()[:4096].decode(errors="ignore")


def firewall_rules(rules):
    """Render Terraform rule protocol and port ranges."""
    return [f"{rule['protocol']} {' '.join(str(port) for port in rule.get('ports') or [])}".strip()
            for rule in rules or []]


def terraform_resource(kind, resource, data):
    """Return the label, type, address, and allowed details for a zone resource."""
    if kind == "google_compute_firewall":
        details = [
            ("Direction", data.get("direction")), ("Priority", data.get("priority")),
            ("Disabled", data.get("disabled")), ("Network", leaf(data.get("network"))),
            ("Source ranges", data.get("source_ranges")), ("Destination ranges", data.get("destination_ranges")),
            ("Source tags", data.get("source_tags")), ("Target tags", data.get("target_tags")),
            ("Source service accounts", data.get("source_service_accounts")),
            ("Target service accounts", data.get("target_service_accounts")),
            ("Allow", firewall_rules(data.get("allow"))), ("Deny", firewall_rules(data.get("deny"))),
            ("Logging", bool(data.get("log_config") or data.get("enable_logging"))),
        ]
        return data["name"], "firewall", "", "Terraform firewall rule", summarize(details)
    if kind == "google_compute_subnetwork":
        details = [
            ("Primary CIDR", data.get("ip_cidr_range")), ("Gateway", data.get("gateway_address")),
            ("Region", leaf(data.get("region"))), ("Network", leaf(data.get("network"))),
            ("Stack type", data.get("stack_type")), ("Purpose", data.get("purpose")),
            ("Private Google access", data.get("private_ip_google_access")),
            ("Secondary ranges", [f"{item['range_name']} {item['ip_cidr_range']}"
                                  for item in data.get("secondary_ip_range") or []]),
        ]
        return data["name"], "subnet", data["ip_cidr_range"], "Terraform subnet", summarize(details)
    if kind == "google_compute_address":
        details = [
            ("IP address", data.get("address")), ("Address type", data.get("address_type")),
            ("IP version", data.get("ip_version")), ("Region", leaf(data.get("region"))),
            ("Network tier", data.get("network_tier")), ("Purpose", data.get("purpose")),
            ("Assigned to", [leaf(user) for user in data.get("users") or []]),
        ]
        return data["name"], "address", data["address"], "Terraform reserved address", summarize(details)
    if kind == "google_project_service":
        return data["service"], "project_service", "", "Terraform project service", summarize([
            ("API", data.get("service")), ("Disable on destroy", data.get("disable_on_destroy")),
        ])
    if kind == "google_compute_project_metadata_item" and data.get("key") == "ssh-keys":
        return "ssh-keys", "ssh_keys", "", "SSH key inventory", ""
    return resource["name"], "terraform_resource", "", "Terraform resource", summarize([
        ("Resource type", kind), ("Metadata name", data.get("key") if kind == "google_compute_project_metadata_item" else ""),
    ])


def installed_region(profile, variables, host, instance=None):
    """Prefer provider-neutral region overrides and derive a matched GCP instance's region."""
    regions = profile.get("host_regions", {})
    configured = variables.get("observe_region") or (regions.get(host) if isinstance(regions, dict) else None)
    if configured is not None:
        return configured if isinstance(configured, str) and REGION.fullmatch(configured) else ""
    zone = leaf((instance or {}).get("zone"))
    return zone.rsplit("-", 1)[0] if re.fullmatch(r"[a-z][a-z0-9-]{0,62}\d-[a-z]", zone) else ""


def installed_ssh_keys(rows, username, hostname, region):
    """Accept only expected fields before attaching account, host and region labels."""
    if USERNAME.fullmatch(username):
        for row in rows:
            if isinstance(row, dict) and isinstance(key_type := row.get("key_type"), str) and key_type in KEY_TYPES:
                yield {"username": username, "key_type": key_type, "origin": hostname,
                       "created_on": utc_date(row.get("created_on")), "last_used_on": utc_date(row.get("last_used_on")),
                       "installed_region": region}


def ssh_key_rows(entries):
    """Assign ordering identifiers to sanitized entries without collapsing identical key types."""
    ordered = sorted(entries, key=lambda row: (row["username"], row["key_type"], row["origin"]))
    return [{"entry": str(index), **row} for index, row in enumerate(ordered[:60], 1)]
