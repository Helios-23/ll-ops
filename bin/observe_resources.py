"""Project non-secret Terraform resource and SSH inventory fields for Observe."""

import hashlib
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


def firewall_entry(name, key, data, actions, selectors, policy=""):
    """Keep each action and protocol/port tuple visible under its cloud rule name."""
    matching = [(label, value) for label, value in selectors if value]
    conditions = "   ".join(f"{label}: {property_text(value)}" for label, value in matching)
    lines = []
    for action, clauses in actions:
        if not clauses:
            continue
        lines.append(f"{action}:")
        for clause in clauses:
            protocol = clause.get("IPProtocol") or clause.get("ipProtocol") or clause.get("protocol")
            protocols_and_ports = " ".join(str(item) for item in (protocol, *(clause.get("ports") or [])) if item)
            item = f"Port  {protocols_and_ports}" if protocols_and_ports else "All protocols"
            lines.append("   ".join(part for part in (item, conditions) if part))
    priority = int(data.get("priority", 1000))
    labels = [("Direction", data.get("direction")), ("Priority", priority),
              ("Disabled", data.get("disabled")), ("Policy", policy),
              ("Target tags", data.get("targetTags", data.get("target_tags"))),
              ("Target service accounts", data.get("targetServiceAccounts", data.get("target_service_accounts"))),
              ("Target secure tags", [tag["name"] for tag in data.get("targetSecureTags", [])]),
              ("Logging", bool((data.get("logConfig") or {}).get("enable") or data.get("enableLogging")
                               or data.get("log_config") or data.get("enable_logging")))]
    if not lines:
        lines.extend(f"{label}: {property_text(value)}" for label, value in matching)
    details = "\n".join((*lines, summarize(labels)))
    if len(details.encode()) > 4096 or len(name.encode()) > 100 or priority < 0:
        raise ValueError("A GCP firewall rule exceeds Observe's display limit")
    identity = hashlib.sha256(key.encode()).hexdigest()[:32]
    return {"identity": identity, "name": name, "order": f"{priority:010d}", "details": details}


def classic_firewall(data):
    """Project a VPC rule from Compute Engine or the equivalent offline Terraform shape."""
    selectors = [
        ("Source ranges", data.get("sourceRanges", data.get("source_ranges"))),
        ("Destination ranges", data.get("destinationRanges", data.get("destination_ranges"))),
        ("Source tags", data.get("sourceTags", data.get("source_tags"))),
        ("Source service accounts", data.get("sourceServiceAccounts", data.get("source_service_accounts"))),
    ]
    actions = [("Allow", data.get("allowed", data.get("allow"))), ("Deny", data.get("denied", data.get("deny")))]
    return firewall_entry(data["name"], f"vpc/{data['name']}", data, actions, selectors)


def policy_firewall(policy, data):
    """Project an attached hierarchical, global or regional policy entry."""
    match = data.get("match") or {}
    priority = int(data["priority"])
    policy_name = policy.get("shortName") or policy.get("displayName") or policy["name"]
    name = data.get("ruleName") or f"{policy_name} · {priority}"
    action = data["action"].replace("_", " ").capitalize()
    selectors = [
        ("Source ranges", match.get("srcIpRanges")), ("Destination ranges", match.get("destIpRanges")),
        ("Source secure tags", [tag["name"] for tag in match.get("srcSecureTags", [])]),
        ("Source address groups", match.get("srcAddressGroups")),
        ("Destination address groups", match.get("destAddressGroups")),
        ("Source hostnames", match.get("srcFqdns")), ("Destination hostnames", match.get("destFqdns")),
        ("Source regions", match.get("srcRegionCodes")), ("Destination regions", match.get("destRegionCodes")),
        ("Source threat lists", match.get("srcThreatIntelligences")),
        ("Destination threat lists", match.get("destThreatIntelligences")),
    ]
    key = f"policy/{policy.get('type')}/{policy.get('name') or policy_name}/{priority}"
    return firewall_entry(name, key, data, [(action, match.get("layer4Configs") or [{}])], selectors, policy_name)


def effective_firewall_entries(documents):
    """Merge rule definitions by identity across the VPC and its monitored interfaces."""
    entries = {}
    for document in documents:
        rules = [classic_firewall(rule) for rule in document.get("firewalls", [])]
        for policy in document.get("firewallPolicys", []):
            rules.extend(policy_firewall(policy, rule) for rule in policy.get("rules", []))
        entries.update((rule["identity"], rule) for rule in rules)
    return list(entries.values())


def terraform_resource(kind, resource, data):
    """Return the label, type, address, and allowed details for a zone resource."""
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
