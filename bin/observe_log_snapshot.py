"""Read a bounded log snapshot on a monitored host with its existing collector identity."""

from collections import defaultdict, deque
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import PurePosixPath
import re
import select
import stat
import subprocess
import sys
from time import monotonic


MAX_BYTES = 128 * 1024
MAX_FILES = 60
MAX_LINES = 120
SAFE_PART = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.@+ -]{0,100}")
CONTAINER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
SYSTEMD_UNIT = re.compile(r"[a-zA-Z0-9_.@-]{1,80}\.service")
TIMESTAMP = re.compile(r"^\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d{1,9})?(?:Z|[+-]\d\d:\d\d)?")
NGINX_TIME = re.compile(rb'\[(\d\d/[A-Za-z]{3}/\d{4}:\d\d:\d\d:\d\d [+-]\d{4})\]\s+"')
SECRETS = re.compile(
    r"(?i)(authorization\s*[:=]\s*|\bbearer\s+|\b(?:password|passwd|token|access_token|refresh_token|secret|api[_-]?key)\b[\"']?\s*[:=]\s*)"
    r"(?:bearer\s+)?(?:\"[^\"]*\"|'[^']*'|[^\s,;&]+)"
)


def digest(*parts):
    """Identify files and records independently of the collection time."""
    return hashlib.sha256("\0".join(map(str, parts)).encode()).hexdigest()


@contextmanager
def open_path(path, flags):
    """Open through directory descriptors and reject symlinks in every path component."""
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parts = PurePosixPath(path).parts
    if not parts or parts[0] != "/" or any(not SAFE_PART.fullmatch(part) for part in parts[1:]):
        raise ValueError("Invalid log path")
    fd = os.open("/", directory_flags)
    try:
        for index, part in enumerate(parts[1:], 1):
            next_fd = os.open(part, flags if index == len(parts) - 1 else directory_flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        yield fd
    finally:
        os.close(fd)


def scan(roots, apps):
    """Inventory regular readable log files in approved directories without following links."""
    pending = deque((root, 0) for root in roots)
    result = {}
    visited = 0
    while pending and visited < 1800:
        folder, depth = pending.popleft()
        try:
            with open_path(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW) as fd, os.scandir(fd) as entries:
                for entry in entries:
                    visited += 1
                    if visited > 1800:
                        break
                    if not SAFE_PART.fullmatch(entry.name):
                        continue
                    path = folder + "/" + entry.name
                    if depth < 4 and entry.is_dir(follow_symlinks=False):
                        pending.append((path, depth + 1))
                    elif len(path.encode()) <= 320 and entry.is_file(follow_symlinks=False):
                        name = entry.name.lower()
                        if name.endswith(".log") or name in {"log", "syslog", "messages", "stdout", "stderr"} or entry.name in apps:
                            try:
                                with open_path(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK) as log:
                                    if stat.S_ISREG(os.fstat(log).st_mode):
                                        result[digest(path)] = path
                            except (OSError, ValueError):
                                continue
        except (OSError, ValueError):
            continue
    return result


def default_match(path, app):
    """Associate exact default files and directories with the systemd app name."""
    root = PurePosixPath("/var/log")
    candidate = PurePosixPath(path)
    return root / app in candidate.parents or candidate in {root / (app + ".log"), root / app}


def normalize_date(value):
    """Parse an ISO-like log timestamp and normalize host-local dates to UTC."""
    if not isinstance(value, str) or not TIMESTAMP.fullmatch(value):
        return None
    try:
        timestamp = re.sub(r"(\.\d{6})\d+", r"\1", value).replace("Z", "+00:00")
        return datetime.fromisoformat(timestamp).astimezone(timezone.utc)
    except ValueError:
        return None


def nginx_requests(sampled_at, paths=None):
    """Count timestamped Nginx requests in the trailing minute from bounded file tails."""
    end = normalize_date(sampled_at)
    if end is None:
        return None
    start = end - timedelta(minutes=1)
    if paths is None:
        paths = sorted(path for path in scan(["/var/log/nginx"], []).values()
                       if "access" in PurePosixPath(path).name)
    count = 0
    supported = False
    for path in list(paths)[:20]:
        try:
            with open_path(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK) as fd:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    continue
                offset = max(0, info.st_size - 1024 * 1024)
                content = os.pread(fd, 1024 * 1024, offset)
        except (OSError, ValueError):
            continue
        complete_lines = content.split(b"\n")[:-1]
        if offset:
            complete_lines = complete_lines[1:]
        oldest = None
        for line in complete_lines:
            match = NGINX_TIME.search(line)
            if not match:
                continue
            try:
                stamp = datetime.strptime(match[1].decode("ascii"), "%d/%b/%Y:%H:%M:%S %z")
            except ValueError:
                continue
            oldest = stamp if oldest is None else min(oldest, stamp)
            count += start < stamp <= end
        if offset and oldest is not None and oldest > start:
            return None
        supported |= oldest is not None or info.st_size == 0
    return count if supported else None


def correlation_identity(data, line):
    """Retain one bounded producer identity, never substitute a generated ID for missing correlation."""
    names = ("request_id", "correlation_id", "trace_id")
    values = ([data[name] for name in names if name in data] if data else
              [match[1] for match in re.finditer(r"\b(?:request_id|correlation_id|trace_id)=([^\s]+)", line)])
    if not values or any(not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}", value)
                         for value in values):
        return None
    return values[0] if len(set(values)) == 1 else None


def log_entry(origin, identity, line, collected):
    """Normalize timestamp, severity and message while stripping common inline credentials."""
    if not line.strip() or "PRIVATE KEY-----" in line or "\x00" in line:
        return None
    data = {}
    if line.startswith("{"):
        try:
            parsed = json.loads(line)
            if isinstance(parsed, dict):
                data = parsed
        except (ValueError, RecursionError):
            pass
    stamp = next((date for key in ("timestamp", "time", "ts", "@timestamp")
                  if (date := normalize_date(data.get(key))) is not None), None)
    if stamp is None:
        found = TIMESTAMP.match(line)
        if found:
            stamp = normalize_date(found.group())
        else:
            found = re.search(r"\[(\d\d/[A-Za-z]{3}/\d{4}:\d\d:\d\d:\d\d [+-]\d{4})\]", line)
            if found:
                try:
                    stamp = datetime.strptime(found[1], "%d/%b/%Y:%H:%M:%S %z").astimezone(timezone.utc)
                except ValueError:
                    pass
    message = SECRETS.sub(lambda match: match[1] + "[redacted]", line)
    message = "".join(character if character.isprintable() else " " for character in message).strip()
    message = message.encode()[:1500].decode(errors="ignore").strip()
    if not message:
        return None
    level = str(data.get("level", data.get("severity", ""))).lower()
    if not level:
        found = re.search(r"(?i)\b(debug|warning|warn|error|critical|fatal|emerg|alert)\b", line[:160])
        level = found[0].lower() if found else "info"
    level = {"warn": "warning", "fatal": "critical", "emerg": "critical", "alert": "critical"}.get(level, level)
    correlation = correlation_identity(data, line)
    return {
        "collector_key": digest(origin, identity, line),
        "observed_at": (stamp or collected).isoformat(),
        "severity": level if level in {"debug", "info", "warning", "error", "critical"} else "info",
        "source": origin.encode()[-100:].decode(errors="ignore"),
        "message": message,
        **({"correlation_id": correlation} if correlation is not None else {}),
    }


def read_file(path, cursor, collected):
    """Read fresh complete lines by inode and offset, with a bounded first observation."""
    with open_path(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK) as fd:
        current = os.fstat(fd)
        if not stat.S_ISREG(current.st_mode):
            return [], None
        inode = [current.st_dev, current.st_ino]
        advance = cursor and cursor[:2] == inode and max(0, current.st_size - MAX_BYTES) <= cursor[2] <= current.st_size
        start = cursor[2] if advance else max(0, current.st_size - MAX_BYTES)
        content = os.pread(fd, MAX_BYTES + 1, start)
        offset = start
        if not advance and start:
            newline = content.find(b"\n")
            if newline == -1:
                return [], [*inode, current.st_size]
            offset += newline + 1
            content = content[newline + 1:]
        lines = content.split(b"\n")
        lines.pop()
        if not lines and len(content) > MAX_BYTES:
            return [], [*inode, start + MAX_BYTES]
        lines = lines[:MAX_LINES] if advance else lines
        entries = []
        private_block = False
        for raw in lines:
            if b"-----BEGIN " in raw and b"PRIVATE KEY-----" in raw:
                private_block = True
            entry = None if private_block else log_entry(path, (*inode, offset), raw.decode(errors="replace"), collected)
            if b"-----END " in raw and b"PRIVATE KEY-----" in raw:
                private_block = False
            if entry:
                entries.append(entry)
            offset += len(raw) + 1
        return entries[-MAX_LINES:], [*inode, offset]


def read_command(command):
    """Read a bounded stream and distinguish command or permission failures from empty output."""
    deadline = monotonic() + 3
    with subprocess.Popen(
        command,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    ) as process:
        output = bytearray()
        try:
            while len(output) < MAX_BYTES:
                ready, _, _ = select.select([process.stdout], [], [], max(0, deadline - monotonic()))
                if not ready:
                    return None
                chunk = os.read(process.stdout.fileno(), min(16384, MAX_BYTES - len(output)))
                if not chunk:
                    return bytes(output) if process.wait(timeout=1) == 0 else None
                output.extend(chunk)
            return bytes(output).rsplit(b"\n", 1)[0]
        finally:
            if process.poll() is None:
                process.kill()


def docker_output(container):
    """Read only the named container's standard output and error streams."""
    if not CONTAINER.fullmatch(container):
        return None
    return read_command(["sudo", "-n", "docker", "logs", "--timestamps", "--tail", str(MAX_LINES), "--", container])


def journal_entries(unit):
    """Read application records from the exact unit with their original priorities and cursors."""
    if not SYSTEMD_UNIT.fullmatch(unit):
        raise ValueError("Invalid systemd unit name")
    output = read_command(["journalctl", "--no-pager", "--lines=40", "--output=json",
                           "--output-fields=MESSAGE,PRIORITY", f"_SYSTEMD_UNIT={unit}"])
    if output is None or b"You are currently not seeing messages" in output:
        raise OSError("Journal access unavailable")
    levels = {"0": "critical", "1": "critical", "2": "critical", "3": "error", "4": "warning", "7": "debug"}
    for line in output.decode(errors="replace").splitlines():
        try:
            row = json.loads(line)
            text = row["MESSAGE"]
            if not isinstance(text, str):
                continue
            stamp = datetime.fromtimestamp(int(row["__REALTIME_TIMESTAMP"]) / 1_000_000, timezone.utc)
            entry = log_entry(f"Journal · {unit}", row["__CURSOR"], text, stamp)
        except (ValueError, KeyError, TypeError, OverflowError):
            continue
        if entry:
            entry["severity"] = levels.get(str(row.get("PRIORITY")), "info")
            yield entry


def freshclam_entries(container):
    """Read periodic updater output from the configured ClamAV container's audit log."""
    if not CONTAINER.fullmatch(container):
        return
    output = read_command(["sudo", "-n", "docker", "exec", "--user", "100:101", container,
                           "tail", "-n", str(MAX_LINES), "/var/log/clamav/freshclam.log"])
    if output is None:
        raise OSError("FreshClam audit log unavailable")
    for line in output.decode(errors="replace").splitlines():
        timestamp, separator, message = line.partition(" -> ")
        if not separator:
            continue
        try:
            stamp = datetime.strptime(timestamp, "%a %b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        entry = log_entry("FreshClam", timestamp, message, stamp)
        if entry:
            yield entry


def snapshot(settings):
    """Collect only files found in the host's catalog and containers already discovered on that host."""
    roots = dict.fromkeys(["/var/log", *settings.get("roots", [])])
    found = scan(roots, settings["units"])
    jobs = defaultdict(set)
    file_units = set()
    issues = defaultdict(int)
    for app, node in settings["units"].items():
        if SAFE_PART.fullmatch(app):
            for key, path in found.items():
                if default_match(path, app):
                    jobs[key].add(node)
                    file_units.add(app)
    for node, key in settings["attachments"]:
        if key in found:
            jobs[key].add(node)
        else:
            issues["attached files"] += 1
    collected = datetime.now(timezone.utc)
    records = defaultdict(list)
    cursors = {}
    for key, nodes in list(jobs.items())[:MAX_FILES]:
        try:
            entries, cursor = read_file(found[key], settings["cursors"].get(key), collected)
        except (OSError, ValueError):
            issues["files"] += 1
            continue
        if cursor:
            cursors[key] = cursor
        for node in nodes:
            records[node].extend(entries)
    for app, node in settings["units"].items():
        if app not in file_units and SYSTEMD_UNIT.fullmatch(app + ".service"):
            try:
                records[node].extend(journal_entries(app + ".service"))
            except (OSError, subprocess.SubprocessError):
                issues["journals"] += 1
    for container, node in settings["containers"].items():
        try:
            output = docker_output(container)
        except (OSError, subprocess.SubprocessError):
            output = None
        if output is None:
            issues["Docker streams"] += 1
        for raw in (output or b"").decode(errors="replace").splitlines():
            timestamp, separator, message = raw.partition(" ")
            stamp = normalize_date(timestamp)
            if not separator or stamp is None:
                continue
            entry = log_entry(f"Docker · {container}", timestamp, message, stamp)
            if entry:
                records[node].append(entry)
        if container in settings.get("freshclam", []):
            try:
                records[node].extend(freshclam_entries(container))
            except (OSError, subprocess.SubprocessError):
                issues["FreshClam audit logs"] += 1
    return {
        "catalog": [{"source_key": key, "path": path} for key, path in
                    sorted(found.items(), key=lambda item: item[1])[:MAX_FILES]],
        "records": records,
        "cursors": cursors,
        "issues": issues,
    }


if __name__ == "__main__":
    if sys.argv[1] == "nginx-requests":
        print(json.dumps(nginx_requests(sys.argv[2])))
    else:
        print(json.dumps(snapshot(json.loads(sys.argv[1])), ensure_ascii=True))
