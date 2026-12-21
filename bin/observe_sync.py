"""Collect current ops inventory and telemetry into a local Pharos Observe instance."""

import argparse
from collections import Counter, defaultdict, deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import http.cookiejar
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time
from typing import Optional
from urllib import error, parse, request

from observe_alerts import Rule, check_time, component_check, probe_sites, publish_sites, report_check, sites_from_profile
from observe_discovery import configured_sources, inventory_groups, path as source_path, read_profile
from observe_gcp import GcpFirewallSource, credentials_path
from observe_resources import (classic_firewall, effective_firewall_entries, installed_region,
                               installed_ssh_keys, leaf, ssh_key_rows, terraform_resource)
from observe_spaceship import NoRedirect, host_name, provider_records, summarize_dns

ROOT = Path(__file__).resolve().parents[1]
LOG_BINDING = re.compile(r'data-log-node="([1-9][0-9]*)" data-log-key="([a-f0-9]{64})"')
REMOTE_SAMPLE = """set -eu
export LC_ALL=C
mode=$1
expected_containers=$2
journal_units=$3
nginx_host=$4
pharos_socket=$5
pharos_user=$6
shift 6
snapshot() {
    attempt=$1
    shift
    if [ "$mode" = full ]; then
        printf '#cpu%s\n' "$attempt"
        head -n 1 /proc/stat
    fi
    for unit in "$@"; do
        printf '#unit-cpu%s:%s\n' "$attempt" "$unit"
        systemctl show "$unit" --no-pager --property=InvocationID,CPUUsageNSec || true
    done
    printf '#uptime%s\n' "$attempt"
    cat /proc/uptime
    if [ "$mode" = full ]; then
        printf '#net%s\n' "$attempt"
        cat /proc/net/dev
    fi
}
if [ "$mode" = full ]; then
    cpu_units='nginx.service pharos.service'
else
    cpu_units="$*"
fi
snapshot 0 $cpu_units
sleep 1
snapshot 1 $cpu_units
printf '#time\n'
date -u +%Y-%m-%dT%H:%M:%SZ
if [ "$mode" = full ]; then
    printf '#host\n'
    hostname
    printf '#memory\n'
    grep -E '^(MemTotal|MemAvailable):' /proc/meminfo
    printf '#disk\n'
    df -P /
    printf '#routes\n'
    cat /proc/net/route
fi
http_probe() {
    check=$1
    shift
    result=$("$@" 2>/dev/null) || result='000||'
    printf '%s|%s\n' "$check" "$result"
}
probe_format='%{http_code}|%{time_total}|%{redirect_url}'
if [ -n "$nginx_host" ]; then
    printf '#http:nginx.service\n'
    http_probe redirect curl --noproxy '*' --connect-timeout 2 --max-time 4 \
        --silent --output /dev/null --write-out "$probe_format" \
        --header "Host: $nginx_host" http://127.0.0.1/
    http_probe tls curl --noproxy '*' --connect-timeout 2 --max-time 4 \
        --silent --output /dev/null --write-out "$probe_format" \
        --resolve "$nginx_host:443:127.0.0.1" "https://$nginx_host/"
fi
if [ -n "$pharos_socket" ]; then
    printf '#http:pharos.service\n'
    if sudo -n -u "$pharos_user" true 2>/dev/null; then
        for check in health ready; do
            http_probe "$check" sudo -n -u "$pharos_user" curl --noproxy '*' --connect-timeout 2 --max-time 4 \
                --silent --output /dev/null --write-out "$probe_format" \
                --unix-socket "$pharos_socket" "http://localhost/$check"
        done
    fi
fi
running=''
if [ "$mode" = full ]; then
    running=$(systemctl list-units --type=service --state=running,failed --no-legend --plain --no-pager | awk '{print $1}' | head -40)
fi
for unit in $(printf '%s\n' "$@" $running | awk 'NF && !seen[$0]++' | head -40); do
    printf '#service:%s\n' "$unit"
    systemctl show "$unit" --no-pager --property=LoadState,ActiveState,SubState,NRestarts,MemoryCurrent,TasksCurrent,ActiveEnterTimestampMonotonic || true
done
for unit in $journal_units; do
    printf '#journal:%s\n' "$unit"
    journalctl --quiet --no-pager --lines=6 -u "$unit" _PID=1 --output=json \
        --output-fields=__REALTIME_TIMESTAMP,PRIORITY,MESSAGE || true
done
if { [ "$mode" = full ] || [ -n "$expected_containers" ]; } && containers=$(sudo -n docker ps -a --format '{{.Names}}' 2>/dev/null); then
    printf '#containers\n%s\n' "$containers"
    selected=$expected_containers
    if [ "$mode" = full ]; then
        selected=$(printf '%s\n' $expected_containers $containers | awk 'NF && !seen[$0]++' | head -20)
    fi
    if [ -n "$selected" ]; then
        printf '#container-states\n'
        sudo -n docker inspect --format '{{.Name}}|{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{end}}|{{.RestartCount}}|{{.State.StartedAt}}' $selected 2>/dev/null || true
        printf '#container-stats\n'
        sudo -n docker stats --no-stream --format '{{.Name}}|{{.CPUPerc}}|{{.MemUsage}}|{{.PIDs}}' $selected 2>/dev/null || true
    fi
fi
"""
NODE_LINK = re.compile(r'<a href="(/observe/nodes/[1-9][0-9]*)" rel="observe-synced-node">')
CSRF_FIELD = re.compile(r'name="csrf_token" value="([^"]+)"')


def now():
    """Return the collector timestamp for observations made locally."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def inventory_document(profile):
    """Read Ansible inventory without expanding inventory vault data."""
    if not profile.get("inventory"):
        raise ValueError("Select an Ansible inventory file with --inventory")
    location = source_path(profile, profile["inventory"]).resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="observe-inventory-") as temporary:
        working = Path(temporary)
        configuration = working / "ansible.cfg"
        configuration.write_text("[defaults]\nvars_plugins_enabled=\n")
        result = subprocess.run(
            ["ansible-inventory", "--playbook-dir", str(working), "-i", str(location), "--list"],
            env={**os.environ, "ANSIBLE_CONFIG": str(configuration),
                 "ANSIBLE_LOCAL_TEMP": str(working / "ansible-tmp")},
            cwd=working, check=True, capture_output=True, timeout=25,
        )
    return json.loads(result.stdout)


def inventory_hosts(profile, inventory=None):
    """Resolve the selected inventory group and its child groups."""
    if inventory is None:
        inventory = inventory_document(profile)
    group = profile.get("host_group")
    if not group:
        choices = inventory_groups(inventory)
        if len(choices) > 1:
            raise ValueError("Select --host-group from: " + ", ".join(choices))
        group = choices[0] if choices else "all"
    if group not in inventory:
        raise ValueError(f"Inventory group {group} does not exist")
    groups = [group]
    visited, hosts = set(), set()
    while groups:
        group = groups.pop()
        if group in visited:
            continue
        visited.add(group)
        groups.extend(inventory[group].get("children", []))
        hosts.update(inventory[group].get("hosts", []))
    if not 1 <= len(hosts) <= 30:
        raise ValueError("Select an Ansible group with one to 30 tracked servers")
    if any(not 1 <= len(name.encode()) <= 39 for name in hosts):
        raise ValueError("Use Ansible host aliases between 1 and 39 UTF-8 bytes")
    return {name: inventory["_meta"]["hostvars"].get(name, {}) for name in sorted(hosts)}


def metrics(sections):
    """Calculate rates and usage from two remote kernel counter readings."""
    def cpu(label):
        values = [int(value) for value in sections[label][0].split()[1:9]]
        return sum(values), values[3] + values[4]

    def network(label, interface):
        for line in sections[label]:
            name, separator, columns = line.partition(":")
            if separator and name.strip() == interface:
                values = columns.split()
                return int(values[0]), int(values[8])
        raise ValueError("The default network interface has no counters")

    cpu_total, idle = cpu("cpu0")
    next_total, next_idle = cpu("cpu1")
    before = float(sections["uptime0"][0].split()[0])
    after = float(sections["uptime1"][0].split()[0])
    memory = {line.split(":")[0]: int(line.split()[1]) for line in sections["memory"]}
    routes = [line.split() for line in sections["routes"][1:]]
    interface = next(row[0] for row in routes if row[1] == "00000000" and int(row[3], 16) & 1)
    first_rx, first_tx = network("net0", interface)
    last_rx, last_tx = network("net1", interface)
    ticks = next_total - cpu_total
    if ticks <= 0 or after <= before or last_rx < first_rx or last_tx < first_tx:
        raise ValueError("The host counters changed during sampling")
    return {
        "sampled_at": sections["time"][0],
        "cpu_percent": min(100, max(0, round(100 * (ticks - next_idle + idle) / ticks))),
        "memory_percent": round(100 * (1 - memory["MemAvailable"] / memory["MemTotal"])),
        "disk_percent": int(sections["disk"][-1].split()[-2].removesuffix("%")),
        "uptime_seconds": int(after),
        "rx_bytes_second": round((last_rx - first_rx) / (after - before)),
        "tx_bytes_second": round((last_tx - first_tx) / (after - before)),
    }


def ssh_command(name, variables, profile):
    """Use inventory identity, pinned host keys, and the collector's configured key."""
    address = variables.get("ansible_host", name)
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.:-]{0,159}", address):
        raise ValueError("Invalid inventory target")
    user = ssh_user(variables, profile)
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", user):
        raise ValueError("Invalid SSH user")
    identity = profile.get("ssh_identity_override") or variables.get("ansible_ssh_private_key_file") or profile.get("ssh_identity")
    key = ["-i", str(source_path(profile, identity))] if identity else []
    return ["ssh", "-T", *key, "-p", str(int(variables.get("ansible_port", 22))),
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "IdentitiesOnly=yes",
            "-o", "ForwardAgent=no", "-o", "StrictHostKeyChecking=yes", f"{user}@{address}"]


def ssh_user(variables, profile):
    """Resolve an explicit account override, inventory account, or local profile default."""
    return profile.get("ssh_user_override") or variables.get("ansible_user") or profile["ssh_user"]


def read_host(name, variables, units, profile, tracked=(), *, target=None, independent=()):
    """Read counters and explicitly selected service status via the existing SSH trust."""
    container = target.removeprefix("container:") if target and target.startswith("container:") else None
    monitored = (() if container else (target,)) if target else tuple(dict.fromkeys((*units, *tracked)))[:40]
    if any(not re.fullmatch(r"[a-zA-Z0-9_.@-]{1,80}\.service", unit) for unit in monitored):
        raise ValueError("Invalid configured systemd unit")
    containers = (container,) if container else (() if target else profile.get("containers", {}).get(name, {}))
    if len(containers) > 20 or any(not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", item)
                                  for item in containers):
        raise ValueError("Invalid configured container selection")
    probes = profile.get("web_probes", {}).get(name, {})
    nginx_host = probes.get("nginx_host", "") if target == "nginx.service" or not target and "nginx.service" not in independent else ""
    pharos_socket = probes.get("pharos_socket", "") if target == "pharos.service" or not target and "pharos.service" not in independent else ""
    pharos_user = probes.get("pharos_user", "")
    if nginx_host and (not re.fullmatch(r"[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+", nginx_host)
                       or not re.fullmatch(r"/[a-zA-Z0-9/_-]*", probes.get("nginx_tls_redirect", ""))):
        raise ValueError("Invalid Nginx probe hostname or expected HTTPS redirect")
    if pharos_socket and (not re.fullmatch(r"/(?:var/)?run/[a-zA-Z0-9_/.-]+\.sock", pharos_socket)
                          or ".." in Path(pharos_socket).parts
                          or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", pharos_user)):
        raise ValueError("Invalid Pharos probe socket or service account")
    command = ssh_command(name, variables, profile)
    result = subprocess.run(
        [*command,
         shlex.join(["sh", "-s", "--", "targeted" if target else "full",
                     " ".join(containers), "" if target else " ".join(units),
                     nginx_host, pharos_socket, pharos_user, *monitored])],
        input=REMOTE_SAMPLE, text=True, capture_output=True, timeout=40,
    )
    if result.returncode:
        raise ValueError("Pinned SSH sampling failed")
    sections = {}
    section = None
    for line in result.stdout.splitlines():
        if line.startswith("#"):
            section = sections.setdefault(line[1:], [])
        elif section is not None:
            section.append(line)
    if nginx_host and sections.get("time"):
        attempts = read_nginx_requests(command, sections["time"][0])
        if attempts is not None:
            sections["nginx-requests"] = [str(attempts)]
    return sections


def read_nginx_requests(command, sampled_at):
    """Return the numeric aggregate without transferring access log contents."""
    try:
        result = subprocess.run(
            [*command, shlex.join(["python3", "-", "nginx-requests", sampled_at])],
            input=(ROOT / "bin/observe_log_snapshot.py").read_text(), text=True, capture_output=True, timeout=8,
        )
        value = json.loads(result.stdout) if result.returncode == 0 else None
        return value if type(value) is int and value >= 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def read_installed_keys(name, variables, profile):
    """Collect only the sanitized SSH inventory projection over the pinned SSH connection."""
    try:
        reported = subprocess.run(
            [*ssh_command(name, variables, profile), "python3 -"],
            input=(ROOT / "bin/observe_ssh_snapshot.py").read_text(),
            text=True, capture_output=True, timeout=18,
        )
        if reported.returncode == 0:
            rows = json.loads(reported.stdout)
            if isinstance(rows, list) and len(rows) <= 60:
                return rows
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    print(f"{name}: SSH key inventory unavailable", flush=True)
    return None


def publish_host_logs(observe, name, variables, profile, host, units, containers, cursors):
    """Publish the host catalog and scoped logs, advancing offsets only after publication."""
    route = f"/observe/sources/systems/{node_id(host)}/log-files"
    status, page = observe.fetch(route, fragment=True)
    if status != 200:
        raise ValueError(f"Observe log attachments returned HTTP {status}")
    log_units = {unit.removesuffix(".service"): node_id(node) for unit, node in units.items()}
    log_containers = {container: node_id(node) for container, node in containers.items()}
    allowed_nodes = set(log_units.values()) | set(log_containers.values())
    roots = profile.get("log_roots", {}).get(name, [])
    if (not isinstance(roots, list) or len(roots) > 6
            or any(not isinstance(root, str) or not root.startswith("/") or root == "/"
                   or ".." in Path(root).parts for root in roots)):
        raise ValueError("Configure up to six absolute log directories per host")
    settings = {
        "roots": [root.rstrip("/") for root in roots],
        "units": log_units,
        "containers": log_containers,
        "freshclam": [container for container in containers
                      if profile.get("containers", {}).get(name, {}).get(container, {}).get("freshclam_log") is True],
        "attachments": [(node, source) for node, source in LOG_BINDING.findall(page) if node in allowed_nodes][:60],
        "cursors": cursors,
    }
    result = subprocess.run(
        [*ssh_command(name, variables, profile), shlex.join(["python3", "-", json.dumps(settings)])],
        input=(ROOT / "bin/observe_log_snapshot.py").read_text(), text=True, capture_output=True, timeout=80,
    )
    if result.returncode:
        raise ValueError("Host log collection failed")
    snapshot = json.loads(result.stdout)
    observe.post(route, entries=json.dumps(snapshot["catalog"]))
    count = publish_log_batches(observe, snapshot["records"], allowed_nodes)
    print(f"{name}: checked {len(snapshot['catalog'])} host log files and submitted {count} service log entries",
          flush=True)
    return snapshot["cursors"], snapshot.get("issues", {})


def publish_log_batches(observe, records, allowed_nodes):
    """Serve each source in turn and stay below the route's write limit."""
    pending = deque()
    for node, entries in records.items():
        if node not in allowed_nodes:
            continue
        unique = list({entry["collector_key"]: entry for entry in entries}.values())
        if unique:
            pending.append((node, unique, 0))
    count = 0
    due = time.monotonic()
    while pending:
        node, entries, offset = pending.popleft()
        batch = entries[offset:offset + 12]
        payload = json.dumps(batch, ensure_ascii=False)
        while len(payload.encode()) > 24000 and len(batch) > 1:
            batch = batch[:len(batch) // 2]
            payload = json.dumps(batch, ensure_ascii=False)
        path = f"/observe/sources/services/{node}/logs"
        for backoff in (5, 15, 45, None):
            time.sleep(max(0, due - time.monotonic()))
            due = time.monotonic() + .6
            status, _ = observe.fetch(path, {"entries": payload})
            if status in (302, 303):
                break
            if status != 429 or backoff is None:
                raise ValueError(f"Observe log upload returned HTTP {status} at {path}")
            due = time.monotonic() + backoff
        count += len(batch)
        offset += len(batch)
        if offset < len(entries):
            pending.append((node, entries, offset))
    return count


class Observe:
    """Send observations through authenticated native Observe actions."""

    @classmethod
    def connect(cls, args):
        """Open a collector session for the selected and explicitly trusted destination."""
        return cls(args.url, args.credentials_file, getattr(args, "trusted_https_origin", None))

    def __init__(self, url, credentials, trusted_https_origin=None):
        parsed = parse.urlsplit(url)
        self.origin = f"{parsed.scheme}://{parsed.netloc}"
        loopback = parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1")
        trusted_https = (parsed.scheme == "https" and bool(parsed.hostname)
                         and trusted_https_origin == self.origin)
        if (not (loopback or trusted_https) or parsed.username is not None
                or parsed.password is not None or parsed.path not in ("/observe", "/observe/")
                or parsed.query or parsed.fragment):
            raise ValueError("Use a loopback HTTP Observe URL or explicitly trust the matching HTTPS origin")
        if credentials.is_symlink() or not credentials.is_file() or credentials.stat().st_mode & 0o077:
            raise ValueError("Use the private operator-access.txt file created by Observe setup")
        self.client = request.build_opener(request.ProxyHandler({}), NoRedirect(),
                                            request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        login = "/observe/accounts/login/"
        status, page = self.fetch(login)
        if status != 200:
            raise ValueError(f"Observe sign-in page returned HTTP {status}")
        self.token = self.csrf(page)
        account = dict(line.split(": ", 1) for line in credentials.read_text().splitlines())
        status, _ = self.fetch(login, {"username": account["Username"], "password": account["Password"]})
        if status not in (302, 303):
            raise ValueError(f"Observe sign-in returned HTTP {status}")
        status, page = self.fetch("/observe/")
        if status != 200:
            raise ValueError(f"Observe dashboard returned HTTP {status}")
        self.token = self.csrf(page)

    @staticmethod
    def csrf(page):
        """Require the token emitted for the current browser session."""
        token = CSRF_FIELD.search(page)
        if token is None:
            raise ValueError("Observe did not provide a session CSRF token")
        return token[1]

    def fetch(self, path, fields=None, fragment=False):
        """Apply the current session and keep redirects inside the local app."""
        headers = {"Origin": self.origin}
        body = None
        if fields is not None:
            body = parse.urlencode({**fields, "csrf_token": self.token}).encode()
        if fragment:
            headers["HX-Request"] = "true"
        try:
            response = self.client.open(request.Request(self.origin + path, body, headers), timeout=10)
        except error.HTTPError as exc:
            response = exc
        with response:
            return response.code, response.read(1024 * 1024).decode(errors="replace")

    def node(self, path, **fields):
        """Upsert a source node and return its stable local node URL."""
        status, html = self.fetch("/observe/sources" + path, fields, fragment=True)
        link = NODE_LINK.search(html)
        if status != 200 or link is None:
            raise ValueError(f"Observe source node upsert returned HTTP {status} at {path}")
        return link[1]

    def post(self, path, **fields):
        """Publish one typed observation without following a redirect."""
        status, _ = self.fetch(path, fields)
        if status not in (302, 303):
            raise ValueError(f"Observe publication returned HTTP {status} at {path}")

    def status(self, key, name, status, detail, interval=None):
        """Publish a bounded setup or collection result with its next scheduled poll."""
        route = "/observe/sources/status"
        fields = {"source_key": key, "name": name, "detail": detail}
        if status == "Ready":
            route += "/success"
        else:
            fields["status"] = status
        if interval:
            next_poll = datetime.now(timezone.utc) + timedelta(seconds=interval)
            fields["next_poll"] = next_poll.isoformat(timespec="seconds")
        for backoff in (.15, .45, None):
            code, _ = self.fetch(route, fields)
            if code in (302, 303):
                return
            if code == 409 and backoff is not None:
                time.sleep(backoff)
                continue
            raise ValueError(f"Observe source status returned HTTP {code}")

    def related(self, origin, target, label, reverse_label):
        """Publish the two directions of a topology relationship together."""
        self.post("/observe/sources/relationships", origin=node_id(origin), target=node_id(target),
                  label=label, reverse_label=reverse_label)


def node_id(path):
    """Read a native node ID from its validated local URL."""
    return path.rsplit("/", 1)[-1]


def add_system(observe, network, name, **fields):
    return observe.node(f"/networks/{node_id(network)}/systems", name=name, **fields)


def add_service(observe, system, name, description, *, group="ungrouped", identity=""):
    fields = {"identity": identity} if identity else {}
    return observe.node(f"/systems/{node_id(system)}/services", name=name, description=description,
                        group=group, **fields)


def unit_node(observe, host, unit, description, container_names):
    """Keep the established Docker identity when a systemd unit shares its name."""
    name = service_name(unit.removesuffix(".service"))
    identity = f"unit/{name}" if name in container_names else ""
    label = service_name(f"{name} (systemd)") if identity else name
    return add_service(observe, host, label, description, group="systemd", identity=identity)


def container_names(settings):
    """Reserve configured container display names across full and targeted polls."""
    return {entry.get("name", service_name(container)) for container, entry in settings.items()}


def note(observe, node, source, message, severity="info", observed_at=None):
    observe.post(node + "/logs", severity=severity, source=source, message=message,
                 observed_at=observed_at or now())


def duration(seconds):
    """Format measured uptime for service panels and dashboard cards."""
    if seconds is None or seconds < 0:
        return ""
    days, remainder = divmod(int(seconds), 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes = remainder // 60
    return f"{days}d {hours}h {minutes}m" if days else f"{hours}h {minutes}m"


def counter(value):
    """Omit unavailable counters and the systemd unsigned unset sentinel."""
    if not str(value).isdigit() or int(value) >= 2**63:
        return ""
    return str(value)


def service_name(name):
    """Keep discovered labels stable within the native node identity bound."""
    return name if len(name.encode()) <= 39 else f"{name[:29]}-{hashlib.sha256(name.encode()).hexdigest()[:9]}"


def service_observation(observe, node, health, probe, sampled_at, **metrics):
    """Publish a single service reading through its authenticated native action."""
    observe.post(f"/observe/sources/services/{node_id(node)}/observation", health=health,
                 probe=probe, observed_at=sampled_at, **metrics)


def service_cpu(unit, sections):
    """Measure one unit's cgroup CPU across the same two host timestamps."""
    def measurement(index):
        fields = dict(line.split("=", 1)
                      for line in sections.get(f"unit-cpu{index}:{unit}", []) if "=" in line)
        return fields.get("InvocationID"), counter(fields.get("CPUUsageNSec"))

    first_id, first = measurement(0)
    last_id, last = measurement(1)
    if not first_id or first_id != last_id or not first or not last:
        return ""
    elapsed = (float(sections["uptime1"][0].split()[0])
               - float(sections["uptime0"][0].split()[0]))
    used = int(last) - int(first)
    return f"{used / (elapsed * 10_000_000):.2f}%" if elapsed > 0 and used >= 0 else ""


def web_service_observation(unit, lines, probes):
    """Keep edge and backend health independent and retain their measured response times."""
    readings = {parts[0]: parts[1:] for line in lines if len(parts := line.split("|", 3)) == 4}

    def check(name, expected):
        status, elapsed, target = readings.get(name, ("000", "", ""))
        label = status if status != "000" else "no response"
        timing = f"{float(elapsed) * 1000:.2f} ms" if status != "000" and elapsed else ""
        matches = (status, target) == expected
        return label, timing, matches

    if unit == "nginx.service" and probes.get("nginx_host"):
        origin = f"https://{probes['nginx_host']}"
        http, redirect_time, redirect_ok = check("redirect", ("301", origin + "/"))
        tls, response_time, tls_ok = check("tls", ("301", origin + probes["nginx_tls_redirect"]))
        healthy = redirect_ok and tls_ok
        probe = f"Nginx listener · HTTP {http} · HTTPS {tls}"
        extra = {"response_time": response_time, "redirect_time": redirect_time}
        reachable = http != "no response" or tls != "no response"
    elif unit == "pharos.service" and probes.get("pharos_socket"):
        if not readings:
            return "unknown", "Pharos Unix socket · probe unavailable", {}
        health_status, response_time, health_ok = check("health", ("200", ""))
        ready_status, readiness_time, ready_ok = check("ready", ("200", ""))
        healthy = health_ok and ready_ok
        probe = f"Pharos Unix socket · /health {health_status} · /ready {ready_status}"
        extra = {"response_time": response_time, "readiness_time": readiness_time}
        reachable = health_status != "no response" or ready_status != "no response"
    else:
        return None
    return "healthy" if healthy else "degraded" if reachable else "down", probe, extra


def publish_service(observe, host, unit, sections, seen, probes, *, record=True, reserved=(), alert_host=None):
    """Publish systemd state and new, normalized lifecycle journal entries."""
    state = dict(line.split("=", 1) for line in sections.get("service:" + unit, []) if "=" in line)
    active = state.get("ActiveState", "unknown")
    substate = state.get("SubState", "unknown")
    service = unit_node(observe, host, unit, f"systemd · {unit} · {active}/{substate}", reserved)
    health = {"active": "healthy", "failed": "down", "inactive": "down",
              "activating": "degraded", "deactivating": "degraded"}.get(active, "unknown")
    if state.get("LoadState") != "loaded":
        health = "unknown"
    memory = counter(state.get("MemoryCurrent"))
    started = counter(state.get("ActiveEnterTimestampMonotonic"))
    running = None
    if active == "active" and started and int(started):
        running = float(sections["uptime1"][0].split()[0]) - int(started) / 1_000_000
    probe = f"systemd · {active}/{substate}"
    extra = {}
    observed = web_service_observation(unit, sections.get("http:" + unit, []), probes)
    if observed:
        measured_health, probe, extra = observed
        if health == "healthy":
            health = measured_health
    if unit == "nginx.service":
        extra["metrics_profile"] = "nginx"
        attempts = sections.get("nginx-requests")
        if attempts:
            extra["access_requests"] = attempts[0]
    if record:
        service_observation(observe, service, health, probe, sections["time"][0],
                            cpu=service_cpu(unit, sections),
                            memory=f"{int(memory) / 1048576:.1f} MiB" if memory else "",
                            tasks=counter(state.get("TasksCurrent")), restarts=counter(state.get("NRestarts")),
                            uptime=duration(running), **extra)
        if alert_host:
            component_alert(observe, alert_host, unit, service_name(unit.removesuffix(".service")), health, probe)
    for line in sections.get("journal:" + unit, []):
        event = json.loads(line)
        prefix = str(event.get("MESSAGE", "")).split(" ", 1)[0].rstrip(":")
        if prefix not in {"Starting", "Started", "Stopping", "Stopped", "Failed"}:
            continue
        micros = int(event["__REALTIME_TIMESTAMP"])
        key = (service, micros, prefix)
        if key in seen:
            continue
        timestamp = datetime.fromtimestamp(micros / 1_000_000, timezone.utc).isoformat()
        note(observe, service, "systemd journal", f"{prefix} {unit}",
             "error" if prefix == "Failed" else "info", timestamp)
        seen.add(key)
    return service


def container_observation(state, statistics, timestamp, label):
    """Project Docker process state, configured health, and available stats."""
    running, check, restarts, started = state
    health = {"healthy": "healthy", "unhealthy": "degraded", "starting": "unknown"}.get(check)
    if running != "running":
        health = "degraded" if running in ("paused", "restarting") else "down"
    elif health is None:
        health = "healthy"
    started_text = re.sub(r"(\.\d{6})\d+", r"\1", started).replace("Z", "+00:00")
    try:
        elapsed = (datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
                   - datetime.fromisoformat(started_text)).total_seconds()
    except ValueError:
        elapsed = None
    cpu, memory, tasks = statistics
    return {
        "health": health,
        "probe": f"{label if check else 'Docker process status'} · {running}{' / ' + check if check else ''}",
        "cpu": cpu if running == "running" else "",
        "memory": memory.split(" / ", 1)[0] if running == "running" else "",
        "tasks": counter(tasks) if running == "running" else "",
        "restarts": counter(restarts),
        "uptime": duration(elapsed) if running == "running" else "",
    }


def publish_containers(observe, host, sections, expected, *, independent=(), alert_host=None):
    """Publish discovered containers and keep configured monitors through outages."""
    states = {parts[0].lstrip("/"): parts[1:] for line in sections.get("container-states", [])
              if len(parts := line.split("|")) == 5}
    stats = {parts[0]: parts[1:] for line in sections.get("container-stats", [])
             if len(parts := line.split("|")) == 4}
    inventory = set(sections.get("containers", []))
    nodes = {}
    for container in sorted(set(states) | expected.keys()):
        setting = expected.get(container, {})
        label = setting.get("probe", "Docker health check")
        name = setting.get("name", service_name(container))
        node = add_service(observe, host, name, f"Docker · {container}", group="docker")
        if container in inventory:
            nodes[container] = node
        if "container:" + container in independent:
            continue
        state = states.get(container)
        if state is None:
            missing = "containers" in sections and container not in inventory
            observation = {"health": "down" if missing else "unknown",
                           "probe": "Configured container is absent" if missing else "Docker health unavailable"}
        else:
            observation = container_observation(state, stats.get(container, ["", "", ""]),
                                                sections["time"][0], label)
        service_observation(observe, node, sampled_at=sections["time"][0], **observation)
        if alert_host and container in expected:
            component_alert(observe, alert_host, f"container:{container}", name, observation["health"], observation["probe"])
    return nodes


def terraform_topology(observe, state, network):
    """Publish selected Terraform metadata while retaining the source identities."""
    references = {}
    for resource in state["resources"]:
        if resource["mode"] != "managed":
            continue
        kind = resource["type"]
        for instance in resource.get("instances", []):
            data = instance["attributes"]
            if kind in ("google_compute_network", "google_compute_instance", "google_compute_firewall",
                        "spaceship_dns_records"):
                continue
            name, kind_label, address, description, details = terraform_resource(kind, resource, data)
            node = add_system(observe, network, name=name[:39], address=address, description=description,
                              group="zone", resource_kind=kind_label, resource_details=details)
            references.setdefault(kind, []).append((name, node, data))
    return references


def managed_resources(state, kind):
    """Read the selected managed resource attributes from a saved state."""
    return (instance["attributes"] for resource in state.get("resources", [])
            if resource["mode"] == "managed" and resource["type"] == kind
            for instance in resource.get("instances", []))


def live_firewall_entries(source, profile, network, state, hosts):
    """Read a live VPC and its monitored VM interfaces, keeping each named rule once."""
    vpc = next((data for data in managed_resources(state, "google_compute_network")
                if data["name"] == network.name), {})
    project = profile.get("gcp_project") or vpc.get("project")
    documents = [source.effective(project, network=network.name)]
    interfaces = set()
    for name in network.hosts:
        if match := find_terraform_interface(state, hosts[name].get("ansible_host", name)):
            instance, interface = match
            if leaf(interface.get("network")) == network.name:
                interfaces.add((instance["project"], instance["zone"], instance["name"], interface["name"]))
    for vm_project, zone, instance, interface in sorted(interfaces):
        documents.append(source.effective(vm_project, zone=zone, instance=instance, interface=interface))
    return effective_firewall_entries(documents)


def publish_firewalls(observe, profile, topology, network_hosts, state, hosts, interval):
    """Replace complete per-VPC snapshots and retain the last one if polling fails."""
    credential_file = credentials_path(profile, source_path)
    source = GcpFirewallSource(credential_file) if credential_file else None
    groups = {}
    for network in topology:
        if network.provider != "gcp" or not (state or source):
            continue
        parent = network_hosts[next(iter(network.hosts))][0]
        key = "firewall-" + node_id(parent)
        label = f"{network.name} firewall"
        try:
            if source:
                entries = live_firewall_entries(source, profile, network, state, hosts)
            else:
                entries = [classic_firewall(data) for data in managed_resources(state, "google_compute_firewall")
                           if leaf(data.get("network")) == network.name]
            # Preserve line breaks through Observe's control-character-free row projection.
            rows = [{**entry, "details": entry["details"].replace("\n", "\u2028")} for entry in entries]
            payload = json.dumps(rows, separators=(",", ":"), ensure_ascii=False)
            if (len(rows) > 50 or len(payload.encode()) > 32768
                    or any(len(row["details"].encode()) > 4096 for row in rows)):
                raise ValueError("The firewall snapshot exceeds the supported size")
            node = observe.node(f"/networks/{node_id(parent)}/firewall")
            observe.post(f"/observe/sources/networks/{node_id(parent)}/firewalls/{node_id(node)}/rules", entries=payload,
                         captured_at=datetime.now(timezone.utc).isoformat(timespec="microseconds"))
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as failure:
            observe.status(key, label, "Needs attention", "Could not refresh firewall rules. Check the GCP project and read access.", interval)
            report_failure(label, failure)
        else:
            origin = "GCP" if source else "saved configuration"
            observe.status(key, label, "Ready", f"Read {len(entries)} configured rules from {origin}.", interval)
            groups[parent] = node
    return groups


def sync_ssh_inventory(observe, node, scope, entries):
    """Replace one SSH inventory scope with a typed snapshot of users and key types."""
    observe.post(f"/observe/sources/ssh_keys/{node_id(node)}", scope=scope,
                 entries=json.dumps(ssh_key_rows(entries), separators=(",", ":")))


def publish_dns(observe, profile, outputs, interval=None):
    """Publish a peer DNS tree and map its registered names to target addresses."""
    domain = profile.get("dns_domain") or outputs.get("domain")
    credentials = profile.get("spaceship_credentials")
    if not domain or not credentials:
        observe.status("dns", "DNS and mail", "Optional", "Set a DNS domain and a read-only credential to enable DNS and mail checks.")
        return None, {}
    root = observe.node("/dns", name=f"DNS · {domain}", address=domain,
                        description="Spaceship zone · Terraform expectations and current records")
    apex = add_system(observe, root, domain, address=domain, description="Spaceship-managed DNS zone")
    mail = add_service(observe, apex, "Mail DNS", "MX routing and published SPF, DKIM and DMARC records")
    try:
        records = provider_records(domain, source_path(profile, credentials))
        status = summarize_dns(records, outputs.get("dns_records", []))
    except (OSError, ValueError, KeyError):
        observe.post(root + "/health", health="unknown")
        observe.post(mail + "/health", health="unknown")
        note(observe, root, "Spaceship", "The API poll could not verify the current zone.", "warning")
        observe.status("dns", "DNS and mail", "Needs attention", "Check the DNS domain and the Spaceship credential's read access.", interval)
        return root, {}
    observe.post(root + "/health", health=status["dns_status"])
    observe.post(mail + "/health", health=status["mail_status"])
    observe.status("dns", "DNS and mail", "Ready", "Read the configured zone and checked its published mail records.", interval)
    note(observe, root, "Spaceship", status["dns_summary"])
    note(observe, mail, "Spaceship", status["mail_summary"],
         "info" if status["mail_status"] == "healthy" else "warning")
    by_name = {}
    for record in records:
        if record.get("type") not in ("A", "AAAA", "CNAME"):
            continue
        owner = host_name(record["name"])
        name = domain if owner == "@" else f"{owner}.{domain}"
        target = record.get("address", record.get("cname", ""))
        by_name.setdefault(name, set()).add((record["type"], host_name(target)))

    dns_hosts = {}
    for name, targets in sorted(by_name.items()):
        observe_name = name if len(name.encode()) <= 39 else f"{name[:29]}-{hashlib.sha256(name.encode()).hexdigest()[:9]}"
        addresses = ", ".join(destination for _, destination in sorted(targets))
        if len(addresses) > 160:
            addresses = f"{len(targets)} destinations"
        types = ", ".join(sorted({kind for kind, _ in targets}))
        node = add_system(
            observe, root, observe_name, address=addresses,
            description=f"{name} · Spaceship {types} records",
        )
        observe.post(node + "/health", health="healthy")
        dns_hosts[name] = (node, targets)
    return root, dns_hosts


def addresses_for_name(name, records):
    """Follow only CNAMEs observed in the same zone and stop at cycles."""
    pending, visited, addresses = [name], set(), set()
    while pending:
        current = pending.pop()
        if current in visited or current not in records:
            continue
        visited.add(current)
        for kind, target in records[current][1]:
            if kind == "CNAME":
                pending.append(target)
            else:
                addresses.add(str(ipaddress.ip_address(target)))
    return addresses


def find_terraform_interface(state, address):
    """Match an inventory address to the public IP of a managed Compute Engine interface."""
    for instance in managed_resources(state, "google_compute_instance"):
        for interface in instance.get("network_interface", []):
            if any(config.get("nat_ip") == address for config in interface.get("access_config", [])):
                return instance, interface
    return None


def vm_display_name(instance_name, inventory_name):
    """Format both names within the Observe display field's UTF-8 limit."""
    label = f"{instance_name} ({inventory_name})"
    if len(label.encode()) <= 100:
        return label
    alias_bytes = 100 - len(f"{instance_name} (…)".encode())
    shortened_alias = inventory_name.encode()[:alias_bytes].decode(errors="ignore")
    return f"{instance_name} ({shortened_alias}…)"


def attach_terraform(observe, host, name, address, resources, matched_interface):
    """Connect a server to the subnet, address, and rules on its matched interface."""
    _, interface = matched_interface
    for resource_name, node, _ in resources.get("google_compute_subnetwork", []):
        if resource_name == interface.get("subnetwork", "").rsplit("/", 1)[-1]:
            observe.related(host, node, resource_name, f"Server {name}")
    for resource_name, node, data in resources.get("google_compute_address", []):
        if data.get("address") == address:
            observe.related(host, node, resource_name, f"Server {name}")


def publish_networks(observe, topology):
    """Publish provider branches and return the parent URL and source label for each host."""
    providers = {}
    destinations = {}
    for network in topology:
        provider = network.provider
        if provider == "gcp":
            if provider not in providers:
                providers[provider] = observe.node("/providers/gcp")
            node = observe.node("/providers/gcp/networks", name=network.name, description="Terraform VPC")
        elif provider:
            if provider not in providers:
                name = {"aws": "AWS", "azure": "Azure", "incus": "Incus"}.get(provider, provider.replace("-", " ").title())
                providers[provider] = observe.node("/providers", provider=provider, name=name)
            node = observe.node(f"/provider-networks/{node_id(providers[provider])}", name=network.name)
        else:
            node = observe.node("/networks", name=network.name, description="Ansible inventory")
        destinations.update({alias: (node, label) for alias, label in network.hosts.items()})
    return destinations


def host_status(observe, host, source, state, detail, interval):
    """Report a metrics, logs, or independently scheduled service check for one host."""
    key = "host-" + hashlib.sha256(f"{host}/{source}".encode()).hexdigest()[:32]
    name = f"{host} {source}".encode()[:80].decode(errors="ignore")
    observe.status(key, name, state, detail, interval)


def component_alert(observe, host, component, label, health, detail):
    """Keep a component alert failure from interrupting normal telemetry publication."""
    try:
        component_check(observe, f"{host} / {component}".encode()[:160].decode(errors="ignore"),
                        f"{host} {label}".encode()[:90].decode(errors="ignore"), health, detail, check_time())
    except (OSError, ValueError, KeyError) as failure:
        report_failure("component alert", failure)


def host_alerts(observe, host, connected, readings=None):
    """Evaluate availability and resource saturation using the host polls already collected."""
    checked = check_time()
    readings = readings or {}
    try:
        report_check(observe, Rule(host, "host-availability", f"{host} SSH availability"), not connected,
                     "Host responded over SSH." if connected else "Could not collect over SSH.", checked)
        for signal, label, threshold in (("cpu_percent", "CPU", 90), ("memory_percent", "memory", 90),
                                         ("disk_percent", "root filesystem", 85)):
            value = readings.get(signal)
            report_check(observe, Rule(host, signal, f"{host} {label} usage", "gte", "percent", threshold, 3),
                         value, f"{label} usage was {value}%." if value is not None else f"No {label} sample was available.", checked)
    except (OSError, ValueError, KeyError) as failure:
        report_failure("host alerts", failure)


def synchronize(args, profile, seen, tracked_units, intervals=None, log_cursors=None):
    """Resolve source identity and publish one complete snapshot."""
    intervals = intervals or {}
    if log_cursors is None:
        log_cursors = {}
    interval = getattr(args, "interval", None)
    observe = Observe.connect(args)
    try:
        hosts = inventory_hosts(profile)
        if unselected := intervals.keys() - hosts.keys():
            raise ValueError("Polling overrides refer to unselected hosts: " + ", ".join(sorted(unselected)))
        topology, state, outputs = configured_sources(profile, hosts)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        observe.status("inventory", "Inventory", "Needs attention", "Check the profile, then run collector preflight for details.", interval)
        observe.status("collector", "Collector", "Needs attention", "Could not load the selected inventory or topology.", interval)
        observe.post("/observe/accounts/logout/")
        raise
    observe.status("collector", "Collector", "Running", "Refreshing inventory and observations.", interval)
    network_hosts = publish_networks(observe, topology)
    network_roots = {node for node, _ in network_hosts.values()}
    gcp_network = next(iter(network_roots)) if state else None
    resources = terraform_topology(observe, state, gcp_network) if gcp_network else {}
    firewalls = publish_firewalls(observe, profile, topology, network_hosts, state, hosts, interval)
    key_nodes = {network: add_system(observe, network, "ssh-keys", group="zone",
                                     resource_kind="ssh_keys", description="SSH key inventory")
                 for network in sorted(network_roots)}
    remaining_key_hosts = Counter(network for network, _ in network_hosts.values())
    installed_keys = defaultdict(list)
    observe.status("inventory", "Inventory", "Ready", f"Loaded {len(hosts)} hosts in {len(network_roots)} networks.", interval)
    destinations = {}
    service_hosts = {}
    unhealthy_networks = set()
    sampled_hosts = 0
    for name, values in hosts.items():
        independent = intervals.get(name, {})
        units = profile.get("services", {}).get(name, [])
        containers = profile.get("containers", {}).get(name, {})
        reserved = container_names(containers)
        address = values.get("ansible_host", name)
        network, source_name = network_hosts[name]
        matched_interface = find_terraform_interface(state, address) if state else None
        instance_name = matched_interface[0]["name"] if matched_interface else source_name
        display_name = vm_display_name(instance_name, name) if instance_name else name
        host_fields = {"address": address, "group": "vpc", "display_name": display_name}
        host = add_system(observe, network, name, description="Ansible-managed server", **host_fields)
        service_hosts[name] = (host, values)
        destinations[address] = host
        if matched_interface:
            attach_terraform(observe, host, name, address, resources, matched_interface)
        if network in firewalls:
            observe.related(host, firewalls[network], "Firewall", f"Server {name}")
        try:
            sections = read_host(name, values, units, profile, tracked_units.get(name, ()), independent=independent)
        except (ValueError, OSError, subprocess.SubprocessError):
            unhealthy_networks.add(network)
            host_alerts(observe, name, False)
            host_status(observe, name, "metrics", "Needs attention", "Could not read host metrics. Run collector preflight to check SSH access.", interval)
            host_status(observe, name, "logs", "Needs attention", "Log collection requires a working SSH connection.", interval)
            observe.post(host + "/health", health="unknown")
            note(observe, host, "Ops SSH", "The latest poll could not read host vitals.", "warning")
            monitored = sorted(set((*units, *tracked_units.get(name, ()))) - independent.keys())
            for unit in monitored:
                missing = unit_node(observe, host, unit, "Ops systemd service", reserved)
                profile_fields = {"metrics_profile": "nginx"} if unit == "nginx.service" else {}
                service_observation(observe, missing, "unknown", "Host collection unavailable", now(), **profile_fields)
                if unit in units:
                    component_alert(observe, name, unit, service_name(unit.removesuffix(".service")), "unknown", "Host collection unavailable")
            for container, settings in containers.items():
                if "container:" + container not in independent:
                    missing = add_service(observe, host, settings.get("name", service_name(container)),
                                          f"Docker · {container}", group="docker")
                    service_observation(observe, missing, "unknown", "Host collection unavailable", now())
                    component_alert(observe, name, f"container:{container}", settings.get("name", service_name(container)),
                                    "unknown", "Host collection unavailable")
            continue
        host = add_system(observe, network, name, description=sections["host"][0], **host_fields)
        keys = read_installed_keys(name, values, profile)
        if keys is not None:
            region = installed_region(profile, values, name, matched_interface[0] if matched_interface else None)
            installed_keys[network].extend(installed_ssh_keys(keys, ssh_user(values, profile), name, region))
            remaining_key_hosts[network] -= 1
            if remaining_key_hosts[network] == 0:
                sync_ssh_inventory(observe, key_nodes[network], "installed", installed_keys[network])
        observe.post(host + "/health", health="healthy")
        try:
            sample = metrics(sections)
        except (KeyError, ValueError, StopIteration):
            host_alerts(observe, name, True)
            host_status(observe, name, "metrics", "Needs attention", "SSH connected, but the host counters could not be read.", interval)
            note(observe, host, "Ops SSH", "Host counters were unavailable on the latest poll.", "warning")
        else:
            observe.post(host + "/samples", **sample)
            host_alerts(observe, name, True, sample)
            sampled_hosts += 1
            host_status(observe, name, "metrics", "Ready", "Published host vitals.", interval)
            print(f"{name}: new host vitals at {sample['sampled_at']} ({host})", flush=True)
        unit_names = [key.removeprefix("service:") for key in sections if key.startswith("service:")]
        tracked_units[name] = tuple(unit for unit in unit_names if re.fullmatch(r"[a-zA-Z0-9_.@-]{1,80}\.service", unit))
        probes = profile.get("web_probes", {}).get(name, {})
        log_units = {unit: publish_service(observe, host, unit, sections, seen, probes,
                                           record=unit not in independent, reserved=reserved,
                                           alert_host=name if unit in units else None)
                     for unit in unit_names}
        log_containers = publish_containers(observe, host, sections, containers, independent=independent, alert_host=name)
        try:
            log_cursors[name], issues = publish_host_logs(observe, name, values, profile, host, log_units,
                                                          log_containers, log_cursors.get(name, {}))
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as failure:
            host_status(observe, name, "logs", "Needs attention", "Check Python and log read permissions on the selected host.", interval)
            report_failure(f"{name} logs", failure)
        else:
            if containers and "containers" not in sections:
                issues["Docker inventories"] = 1
            if issues:
                unavailable = ", ".join(f"{count} {source}" for source, count in sorted(issues.items()))
                host_status(observe, name, "logs", "Needs attention", f"Some log sources were unreadable: {unavailable}.", interval)
            else:
                host_status(observe, name, "logs", "Ready", "Checked readable host and service logs.", interval)
        print(f"{name}: {len(unit_names)} systemd service(s) checked ({host})", flush=True)
    dns, dns_hosts = publish_dns(observe, profile, outputs, interval)
    for network in sorted(network_roots):
        observe.post(network + "/health", health="unknown" if network in unhealthy_networks else "healthy")
        if dns:
            observe.related(network, dns, "DNS zone", "Network")
    for dns_name, (node, _) in dns_hosts.items():
        for address in addresses_for_name(dns_name, dns_hosts):
            target = destinations.get(address)
            if target is not None:
                observe.related(target, node, f"DNS · {dns_name}", "Server for this address")
    if sampled_hosts:
        observe.status("collector", "Collector", "Ready", f"Received metrics for {sampled_hosts} of {len(hosts)} hosts.", interval)
    else:
        observe.status("collector", "Collector", "Needs attention", "Inventory synced. Waiting for the first host metrics.", interval)
    observe.post("/observe/accounts/logout/")
    print(f"Refreshed {len(hosts)} inventory host(s) across {len(network_roots)} networks", flush=True)
    return service_hosts


def poll_intervals(profile):
    """Validate recurring polling overrides and bound the number of independent jobs."""
    intervals = profile.get("service_intervals_seconds", {})
    if not isinstance(intervals, dict) or any(not isinstance(targets, dict) for targets in intervals.values()):
        raise ValueError("service_intervals_seconds must map each inventory host to service intervals")
    if sum(map(len, intervals.values())) > 16:
        raise ValueError("Configure at most 16 independent service intervals")
    for host, targets in intervals.items():
        containers = profile.get("containers", {}).get(host, {})
        for target, seconds in targets.items():
            if not (re.fullmatch(r"[a-zA-Z0-9_.@-]{1,80}\.service", target)
                    or target.startswith("container:") and target.removeprefix("container:") in containers):
                raise ValueError(f"Use a systemd unit name or a configured container for {host}: {target}")
            if type(seconds) is not int or not 15 <= seconds <= 86_400:
                raise ValueError(f"Set {host}/{target} to an interval between 15 and 86400 seconds")
    return intervals


@dataclass
class ServicePoll:
    """Keep a separate schedule and reusable app session for one monitored service."""

    host: str
    target: str
    interval: int
    next_due: float = 0
    pending: Optional[Future[None]] = None
    observe: Optional[Observe] = None

    def collect(self, args, profile, destination):
        """Publish one service sample without refreshing topology or unrelated services."""
        node, variables = destination
        if self.observe is None:
            self.observe = Observe.connect(args)
        container = self.target.removeprefix("container:") if self.target.startswith("container:") else None
        reserved = container_names(profile.get("containers", {}).get(self.host, {}))
        try:
            sections = read_host(self.host, variables, (), profile, target=self.target)
        except (ValueError, OSError, subprocess.SubprocessError):
            settings = profile.get("containers", {}).get(self.host, {}).get(container, {})
            name = settings.get("name", service_name(container or self.target.removesuffix(".service")))
            if container:
                service = add_service(self.observe, node, name, f"Docker · {container}", group="docker")
            else:
                service = unit_node(self.observe, node, self.target, "Ops systemd service", reserved)
            profile_fields = {"metrics_profile": "nginx"} if self.target == "nginx.service" else {}
            service_observation(self.observe, service, "unknown", "Host collection unavailable", now(), **profile_fields)
            component_alert(self.observe, self.host, self.target, name, "unknown", "Host collection unavailable")
            host_status(self.observe, self.host, self.target, "Needs attention", "The service could not be sampled.", self.interval)
        else:
            if container:
                settings = profile["containers"][self.host][container]
                publish_containers(self.observe, node, sections, {container: settings}, alert_host=self.host)
            else:
                probes = profile.get("web_probes", {}).get(self.host, {})
                publish_service(self.observe, node, self.target, sections, set(), probes,
                                reserved=reserved, alert_host=self.host)
            host_status(self.observe, self.host, self.target, "Ready", "Published a service sample.", self.interval)
            print(f"{self.host}: {self.target} sample at {sections['time'][0]}", flush=True)


def next_poll(due, interval, current):
    """Advance a monotonic schedule across missed ticks without replaying them."""
    return due + (int((current - due) // interval) + 1) * interval


def report_failure(label, failure):
    """Log a collector failure without printing transport arguments or credentials."""
    detail = str(failure) if isinstance(failure, ValueError) else type(failure).__name__
    print(f"Observe {label} failed: {detail}", file=sys.stderr, flush=True)


def run_periodic(args, profile, intervals):
    """Run independent service clocks alongside the host, Terraform, and DNS refresh."""
    jobs = [ServicePoll(host, target, interval) for host, targets in intervals.items()
            for target, interval in targets.items()]
    seen = set()
    tracked = {}
    log_cursors = {}
    destinations = {}
    snapshot = None
    snapshot_due = time.monotonic()
    sites = sites_from_profile(profile)
    sites_due = {site: snapshot_due for site in sites}
    site_batch = None
    site_observer = None
    with ThreadPoolExecutor(max_workers=1 + len(jobs) + bool(sites)) as workers:
        while True:
            current = time.monotonic()
            if snapshot is not None and snapshot.done():
                try:
                    destinations = snapshot.result()
                except (OSError, ValueError, KeyError, subprocess.SubprocessError) as failure:
                    report_failure("snapshot", failure)
                snapshot = None
            if not profile.get("https_only") and snapshot is None and current >= snapshot_due:
                snapshot = workers.submit(synchronize, args, profile, seen, tracked, intervals, log_cursors)
                snapshot_due = next_poll(snapshot_due, args.interval, current)
            if site_batch is not None and site_batch.done():
                try:
                    site_observer = site_batch.result()
                except (OSError, ValueError, KeyError) as failure:
                    report_failure("HTTPS alerts", failure)
                    site_observer = None
                site_batch = None
            if site_batch is None:
                due = [site for site, deadline in sites_due.items() if current >= deadline]
                if due:
                    site_batch = workers.submit(poll_sites, args, due, site_observer)
                    for site in due:
                        sites_due[site] = next_poll(sites_due[site], site.interval, current)
            for job in jobs:
                if job.pending is not None and job.pending.done():
                    try:
                        job.pending.result()
                    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as failure:
                        report_failure(f"{job.host}/{job.target} poll", failure)
                        job.observe = None
                    job.pending = None
                if job.host in destinations and job.pending is None and current >= job.next_due:
                    job.pending = workers.submit(job.collect, args, profile, destinations[job.host])
                    job.next_due = next_poll(job.next_due or current, job.interval, current)
            time.sleep(.25)


def poll_sites(args, sites, observe=None):
    """Publish website checks from one reusable collector session."""
    if observe is None:
        observe = Observe.connect(args)
    publish_sites(observe, sites)
    return observe


def check_ssh(name, variables, profile):
    """Use the configured SSH trust and return a diagnosis without echoing remote output."""
    try:
        result = subprocess.run([*ssh_command(name, variables, profile), "true"], text=True,
                                capture_output=True, timeout=12)
    except FileNotFoundError:
        return "Install an SSH client on the collector host."
    except subprocess.TimeoutExpired:
        return "SSH timed out. Check network reachability and the port."
    except ValueError:
        return "Check the SSH user, host address, and port in inventory."
    if result.returncode == 0:
        return None
    if "Host key verification failed" in result.stderr or "REMOTE HOST IDENTIFICATION HAS CHANGED" in result.stderr:
        return "Verify the host key through a trusted source and update known_hosts."
    if "Permission denied" in result.stderr or "Identity file" in result.stderr:
        return "Check the SSH account and key reference."
    return "Check network reachability and the SSH port."


def preflight(args, profile, *, interactive=False):
    """Preview the topology and test app, SSH, and optional DNS access without importing data."""
    sites = sites_from_profile(profile)
    for site, (_, _, detail) in zip(sites, probe_sites(sites)):
        print(f"HTTPS target: {site.url} every {site.interval}s · {detail}", flush=True)
    if profile.get("https_only"):
        if not sites:
            raise ValueError("Select at least one URL with --https-site")
        observe = Observe.connect(args)
        observe.post("/observe/accounts/logout/")
        print("Observe sign-in verified.", flush=True)
        return {}
    if interactive and not profile.get("inventory"):
        profile["inventory"] = input("Ansible inventory path: ").strip()
    inventory = inventory_document(profile)
    if interactive and not profile.get("host_group"):
        choices = inventory_groups(inventory)
        if len(choices) > 1:
            profile["host_group"] = input(f"Select an inventory group ({', '.join(choices)}): ").strip()
    hosts = inventory_hosts(profile, inventory)
    if unselected := poll_intervals(profile).keys() - hosts.keys():
        raise ValueError("Polling overrides refer to unselected hosts: " + ", ".join(sorted(unselected)))
    topology, state, outputs = configured_sources(profile, hosts)
    print("Selected hosts", flush=True)
    for network in topology:
        path = f"{network.provider} / {network.name}" if network.provider else network.name
        for alias, instance in sorted(network.hosts.items()):
            address = hosts[alias].get("ansible_host", alias)
            match = find_terraform_interface(state, address) if state else None
            instance = match[0]["name"] if match else instance
            mismatch = " · no matching GCP interface" if state and not match else ""
            print(f"  {path} · {vm_display_name(instance, alias) if instance else alias} ({address}){mismatch}", flush=True)
    observe = Observe.connect(args)
    observe.post("/observe/accounts/logout/")
    print("Observe sign-in verified.", flush=True)
    with ThreadPoolExecutor(max_workers=min(8, len(hosts))) as workers:
        ssh_checks = {name: workers.submit(check_ssh, name, values, profile) for name, values in hosts.items()}
        ssh_results = {name: result.result() for name, result in ssh_checks.items()}
    for name, issue in ssh_results.items():
        print(f"{name}: {issue or 'SSH ready.'}", flush=True)
    domain = profile.get("dns_domain") or outputs.get("domain")
    credentials = profile.get("spaceship_credentials")
    if domain and credentials:
        try:
            provider_records(domain, source_path(profile, credentials))
        except (OSError, ValueError, KeyError):
            print("DNS: check the zone and Spaceship read credential. Host monitoring can continue.", flush=True)
        else:
            print("DNS: zone is readable.", flush=True)
    else:
        print("DNS: optional. Configure a domain and credential to enable.", flush=True)
    return ssh_results


def save_profile(destination, profile):
    """Persist the operator's chosen local source references without copying secret values."""
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=destination.parent, delete=False) as output:
        file = Path(output.name)
        try:
            json.dump(profile, output, indent=2)
            output.write("\n")
            output.flush()
            os.replace(file, destination)
        finally:
            file.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, help="Use an existing source profile")
    parser.add_argument("--ops-dir", type=Path, help="Checkout containing inventory and Terraform sources")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preflight", action="store_true", help="Preview and check sources without collecting")
    mode.add_argument("--configure", type=Path, metavar="PROFILE", help="Guide setup, save the profile, and start recurring collection")
    parser.add_argument("--yes", action="store_true", help="Confirm the targets selected for --configure")
    parser.add_argument("--inventory", help="Ansible inventory path when discovery is ambiguous")
    parser.add_argument("--host-group", help="Ansible group to monitor")
    parser.add_argument("--terraform-state", help="Saved Terraform state with optional observe_networks output")
    parser.add_argument("--gcp-project", help="GCP project for live firewall discovery without Terraform state")
    parser.add_argument("--gcp-credentials", help="Private GCP service account JSON for read-only firewall discovery")
    parser.add_argument("--topology", help="Provider-neutral JSON network and host map")
    parser.add_argument("--network-name", help="Network name for inventory-only collection")
    parser.add_argument("--ssh-user", help="Override the selected hosts’ SSH account")
    parser.add_argument("--ssh-identity", help="Override the selected hosts’ SSH key reference")
    parser.add_argument("--dns-domain", help="Optional DNS zone")
    parser.add_argument("--spaceship-credentials", help="Optional path to a private Spaceship read credential")
    parser.add_argument("--https-site", action="append", metavar="URL", help="Add an HTTPS site to monitor")
    parser.add_argument("--https-ca-file", help="Optional locally trusted CA certificate for monitored HTTPS sites")
    parser.add_argument("--https-only", action="store_true", default=None, help="Collect only HTTPS site checks")
    parser.add_argument("--url", default="http://localhost:8789/observe/", help="Observe instance URL")
    parser.add_argument("--trusted-https-origin", help="Exact certificate-verified HTTPS origin for a remote Observe instance")
    parser.add_argument("--credentials-file", type=Path, required=True)
    parser.add_argument("--interval", type=int, help="Repeat every N seconds (minimum 60)")
    args = parser.parse_args()
    if args.interval is not None and args.interval < 60:
        parser.error("--interval must be at least 60 seconds")
    try:
        root = args.ops_dir.resolve(strict=True) if args.ops_dir else ROOT
        existing = args.profile or (args.configure if args.configure and args.configure.exists() else None)
        default_profile = root / "config/observe.json"
        overrides = {key: getattr(args, key) for key in ("inventory", "host_group", "terraform_state", "topology",
                                                        "network_name", "dns_domain", "gcp_project", "gcp_credentials",
                                                        "spaceship_credentials")}
        overrides.update(ssh_user_override=args.ssh_user, ssh_identity_override=args.ssh_identity)
        overrides["https_only"] = args.https_only
        overrides["https_ca_file"] = args.https_ca_file
        if args.https_site:
            overrides["https_sites"] = [{"url": url} for url in args.https_site]
        if args.ops_dir:
            overrides["checkout"] = str(root)
        profile = read_profile(existing or (default_profile if default_profile.is_file() else None), root, overrides)
        interactive = bool(args.configure and sys.stdin.isatty() and not args.yes)
        if args.configure or args.preflight:
            results = preflight(args, profile, interactive=interactive)
            if args.preflight:
                return int(any(results.values()))
            if interactive and any(results.values()):
                if input("Retry with another SSH account or key? [y/N] ").strip().lower() == "y":
                    for key, label in (("ssh_user_override", "SSH account"), ("ssh_identity_override", "SSH key file")):
                        value = input(f"{label} (Enter to keep the current choice): ").strip()
                        if value:
                            profile[key] = value
                    results = preflight(args, profile, interactive=True)
            if results and all(results.values()) and not sites_from_profile(profile):
                raise ValueError("Fix SSH access for at least one host before starting collection")
            if not args.yes and (not interactive or input("Start collection for these targets? [y/N] ").strip().lower() != "y"):
                print("Setup stopped before saving or starting collection. Use --yes to confirm in a script.")
                return 1
            save_profile(args.configure, profile)
            args.interval = args.interval or 300
            print(f"Profile saved. Watch {args.url.rstrip('/')}/data-sources for the first samples.", flush=True)
        sites = sites_from_profile(profile)
        if profile.get("https_only") and not sites:
            raise ValueError("Select at least one URL with --https-site")
        intervals = {} if profile.get("https_only") else poll_intervals(profile)
        if args.interval is not None:
            run_periodic(args, profile, intervals)
        else:
            if sites:
                observer = poll_sites(args, sites)
                observer.post("/observe/accounts/logout/")
            if not profile.get("https_only"):
                synchronize(args, profile, set(), {})
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as failure:
        report_failure("sync", failure)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
