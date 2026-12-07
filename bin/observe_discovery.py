"""Resolve local inventory and provider-neutral network data for Observe."""

from dataclasses import dataclass
from getpass import getuser
import json
from pathlib import Path
import re


@dataclass(frozen=True)
class Network:
    provider: str
    name: str
    hosts: dict


def path(profile, value):
    """Resolve a configured path against the selected checkout."""
    return Path(profile.get("checkout", Path(__file__).resolve().parents[1])) / Path(value).expanduser()


def inventory_groups(inventory):
    """Return nonempty groups whose membership can be selected explicitly."""
    return sorted(name for name, group in inventory.items() if name not in ("_meta", "all")
                  and (group.get("hosts") or group.get("children")))


def inventory_defaults(root):
    """Offer a single unambiguous local inventory or saved Terraform state."""
    inventory = root / "inventory"
    candidates = [inventory] if inventory.is_file() else sorted(
        entry for entry in inventory.glob("*") if entry.is_file() and not entry.name.startswith(".")
    )
    candidates += [root / "hosts.yml"] if (root / "hosts.yml").is_file() else []
    states = [entry for entry in (root / "terraform.tfstate", root / "tf/terraform.tfstate") if entry.is_file()]
    return {
        "inventory": str(candidates[0]) if len(candidates) == 1 else "",
        "terraform_state": str(states[0]) if len(states) == 1 else "",
        "ssh_user": getuser(),
    }


def read_profile(file, root, overrides):
    """Combine the selected checkout, persisted profile, and explicit overrides."""
    saved = json.loads(file.read_text()) if file else {}
    if not isinstance(saved, dict):
        raise ValueError("Observe profile must be a JSON object")
    root = Path(overrides.get("checkout") or saved.get("checkout", root))
    profile = {**inventory_defaults(root), **saved}
    selected_inventory = overrides.get("inventory")
    current_inventory = profile.get("inventory")
    if (selected_inventory and current_inventory
            and (root / Path(selected_inventory).expanduser()).resolve() != (root / Path(current_inventory).expanduser()).resolve()):
        for field in ("host_group", "services", "containers", "service_intervals_seconds", "web_probes", "log_roots", "host_regions"):
            profile.pop(field, None)
    profile.update({key: value for key, value in overrides.items() if value is not None})
    profile["checkout"] = str(root)
    return profile


def networks(profile, state, hosts):
    """Load explicit network memberships from inventory exports or Terraform outputs."""
    if profile.get("topology"):
        declarations = json.loads(path(profile, profile["topology"]).read_text())
    else:
        declarations = state.get("outputs", {}).get("observe_networks", {}).get("value")
    if declarations is None:
        return [Network("", profile.get("network_name") or "Inventory network", dict.fromkeys(hosts, ""))]
    if not isinstance(declarations, list) or not 1 <= len(declarations) <= 30:
        raise ValueError("Topology must contain one to 30 networks")
    topology = []
    assigned = set()
    identifiers = set()
    for declaration in declarations:
        if not isinstance(declaration, dict):
            raise ValueError("Each topology network must be an object")
        provider, name, members = (declaration.get(key) for key in ("provider", "name", "hosts"))
        if (not isinstance(provider, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,23}", provider)
                or not isinstance(name, str) or not 1 <= len(name.encode()) <= 40
                or not isinstance(members, dict) or not members):
            raise ValueError("Each topology network needs a provider key, name, and hostname map")
        if (provider, name) in identifiers:
            raise ValueError(f"Duplicate topology network {provider}/{name}")
        identifiers.add((provider, name))
        selected = {}
        for alias, instance in members.items():
            if not isinstance(instance, str) or len(instance.encode()) > 80:
                raise ValueError(f"Invalid instance name for {alias}")
            if alias in hosts:
                if alias in assigned:
                    raise ValueError(f"Choose one primary topology network for {alias}")
                assigned.add(alias)
                selected[alias] = instance
        if selected:
            topology.append(Network(provider, name, selected))
    if missing := hosts.keys() - assigned:
        raise ValueError("Assign a topology network to: " + ", ".join(sorted(missing)))
    return topology


def configured_sources(profile, hosts):
    """Select native GCP state or the provider-neutral inventory export."""
    state = json.loads(path(profile, profile["terraform_state"]).read_text()) if profile.get("terraform_state") else {}
    outputs = {key: entry.get("value") for key, entry in state.get("outputs", {}).items()
               if key in ("gcp_network_name", "domain", "dns_records", "observe_networks")}
    legacy_gcp = not profile.get("topology") and "observe_networks" not in outputs and "gcp_network_name" in outputs
    if legacy_gcp:
        topology = [Network("gcp", outputs["gcp_network_name"], dict.fromkeys(hosts, ""))]
    else:
        topology = networks(profile, state, hosts)
    return topology, state if legacy_gcp else {}, outputs
