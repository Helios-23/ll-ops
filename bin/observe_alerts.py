"""Evaluate durable Observe rules and probe trusted, locally configured HTTPS sites."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from html.parser import HTMLParser
from pathlib import Path
import ssl
from time import monotonic, sleep
from typing import Optional
from urllib import error, parse, request

from observe_spaceship import NoRedirect


def check_time():
    """Return a locally observed timestamp in the app's canonical UTC format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "000Z"


@dataclass(frozen=True)
class Rule:
    target: str
    signal: str
    label: str
    condition: str = "fault"
    unit: str = "status"
    threshold: int = 1
    trigger_count: int = 2
    recover_count: int = 2

    @property
    def key(self):
        """Keep an alert identity stable across collection and restarts."""
        return hashlib.sha256(f"{self.target}\0{self.signal}".encode()).hexdigest()


class RuleState(HTMLParser):
    """Read the typed alert state rendered by the authenticated collector route."""

    def __init__(self, markup, key):
        super().__init__()
        self.key = key
        self.state = None
        self.feed(markup)

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "div" and attributes.get("data-alert-rule") == self.key:
            self.state = {name.removeprefix("data-"): value for name, value in attrs if name.startswith("data-")}


def evaluate(rule, state, value, detail, sampled_at):
    """Evaluate one sample using the persisted counters and the current operator settings."""
    if state["enabled"] != "on" or sampled_at <= state["checked"]:
        return None
    threshold = int(state["threshold"])
    if value is None:
        bad = None
    elif rule.condition == "fault":
        bad = bool(value)
    elif rule.condition == "gt":
        bad = value > threshold
    else:
        bad = value >= threshold
    status = state["state"]
    opened, recovered = state["opened"], state["recovered"]
    bad_streak = min(30, int(state["bad"]) + 1) if bad is True else 0
    good_streak = min(30, int(state["good"]) + 1) if bad is False else 0
    if status != "Firing" and bad_streak >= int(state["trigger"]):
        status, opened = "Firing", sampled_at
    elif status == "Firing" and good_streak >= int(state["recover"]):
        status, recovered = "Healthy", sampled_at
    elif status == "Waiting" and good_streak:
        status = "Healthy"
    return {"revision": state["revision"], "after": state["checked"], "checked_at": sampled_at,
            "state": status, "bad_streak": bad_streak, "good_streak": good_streak,
            "opened_at": opened, "recovered_at": recovered, "detail": detail}


def report_check(observe, rule, value, detail, sampled_at):
    """Seed defaults once and publish a sample against the exact rule state used to evaluate it."""
    route = f"/observe/sources/alerts/{rule.key}"
    revision = None
    for backoff in (0, .15, .4):
        if backoff:
            sleep(backoff)
        code, html = observe.fetch(route, fragment=True)
        if code != 200:
            raise ValueError(f"Observe alert settings returned HTTP {code}")
        state = RuleState(html, rule.key).state
        if state is None:
            observe.post("/observe/sources/alerts", rule_key=rule.key, target=rule.target,
                         label=rule.label, condition=rule.condition, unit=rule.unit,
                         label_hint={"gt": "Above", "gte": "At or above", "fault": "Failed check"}[rule.condition],
                         threshold=rule.threshold, trigger_count=rule.trigger_count, recover_count=rule.recover_count)
            continue
        if revision is not None and state["revision"] != revision:
            return
        revision = state["revision"]
        fields = evaluate(rule, state, value, detail, sampled_at)
        if fields is None:
            return
        code, _ = observe.fetch(route + "/check", fields)
        if code in (302, 303):
            return
        if code not in (404, 409):
            raise ValueError(f"Observe alert check returned HTTP {code}")
    raise ValueError("Observe alert rule changed during sampling")


def component_check(observe, target, label, health, detail, sampled_at):
    """Alert on degraded or down components while keeping unknown checks neutral."""
    failed = None if health == "unknown" else health in ("down", "degraded")
    report_check(observe, Rule(target, "component", f"{label} health"), failed, detail, sampled_at)


@dataclass(frozen=True)
class Site:
    url: str
    interval: int = 30
    timeout: int = 10
    ca_file: Optional[Path] = None


def https_origin(url):
    """Validate a local HTTPS target or redirect without accepting userinfo or secrets."""
    parsed = parse.urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment
            or any(character.isspace() or ord(character) < 32 for character in url)):
        raise ValueError("Use an HTTPS URL without credentials, query parameters, or a fragment")
    return parsed.hostname.lower(), parsed.port or 443


def sites_from_profile(profile):
    """Use explicit sites or derive a default from the existing Nginx HTTPS probes."""
    configured = profile.get("https_sites")
    if configured is None:
        configured = [{"url": f"https://{item['nginx_host']}{item.get('nginx_tls_redirect') or '/'}"}
                      for item in profile.get("web_probes", {}).values() if item.get("nginx_host")]
    if not isinstance(configured, list) or len(configured) > 12:
        raise ValueError("Configure at most 12 HTTPS sites")
    sites = {}
    for item in configured:
        if not isinstance(item, dict) or not isinstance(item.get("url"), str) or len(item["url"].encode()) > 160:
            raise ValueError("Each HTTPS site needs a URL up to 160 bytes")
        url = item["url"]
        https_origin(url)
        interval, timeout = item.get("interval", 30), item.get("timeout", 10)
        if type(interval) is not int or type(timeout) is not int or not 15 <= interval <= 3600 or not 1 <= timeout < min(interval, 30):
            raise ValueError("Use a site interval from 15 to 3600 seconds and a shorter timeout from 1 to 29 seconds")
        ca_file = item.get("ca_file") or profile.get("https_ca_file")
        if ca_file and not isinstance(ca_file, str):
            raise ValueError("Use a local HTTPS CA certificate file path")
        trust = Path(profile.get("checkout", ".")) / Path(ca_file).expanduser() if ca_file else None
        sites[url] = Site(url, interval, timeout, trust)
    return list(sites.values())


def probe_site(site):
    """Measure time to final HTTPS headers with TLS verification and a same-origin redirect budget."""
    origin = https_origin(site.url)
    context = ssl.create_default_context()
    if site.ca_file:
        try:
            context.load_verify_locations(cafile=str(site.ca_file))
        except (OSError, ValueError):
            return False, None, "The configured TLS CA certificate could not be loaded."
    opener = request.build_opener(request.ProxyHandler({}), NoRedirect(), request.HTTPSHandler(context=context))
    start = monotonic()
    url = site.url
    for count in range(4):
        remaining = site.timeout - (monotonic() - start)
        if remaining <= 0:
            return False, None, "The HTTPS request timed out."
        try:
            result = opener.open(request.Request(url, headers={"User-Agent": "Pharos Observe"}), timeout=remaining)
        except error.HTTPError as response:
            result = response
        except (TimeoutError, OSError) as failure:
            reason = getattr(failure, "reason", failure)
            if isinstance(reason, ssl.SSLError):
                return False, None, "TLS verification or negotiation failed."
            if isinstance(reason, TimeoutError):
                return False, None, "The HTTPS request timed out."
            return False, None, "DNS or the HTTPS connection failed."
        with result:
            code = result.code
            if 200 <= code < 300:
                elapsed = round((monotonic() - start) * 1000)
                return True, elapsed, f"HTTP {code} in {elapsed} ms."
            location = result.headers.get("Location")
            if code not in (301, 302, 303, 307, 308) or not location:
                return False, None, f"HTTPS returned HTTP {code}."
            if count == 3:
                return False, None, "The HTTPS redirect limit was reached."
            url = parse.urljoin(url, location)
            try:
                same_origin = https_origin(url) == origin
            except ValueError:
                same_origin = False
            if not same_origin:
                return False, None, "The site did not stay on its configured HTTPS origin."
    raise AssertionError("An HTTPS check must finish within the redirect limit")


def probe_sites(sites):
    """Check a group of sites with a bounded number of simultaneous connections."""
    if not sites:
        return []
    with ThreadPoolExecutor(max_workers=min(len(sites), 4)) as workers:
        return list(workers.map(probe_site, sites))


def publish_sites(observe, sites):
    """Publish availability and latency through one app session after probing the sites."""
    for site, (connected, elapsed, detail) in zip(sites, probe_sites(sites)):
        sampled_at = check_time()
        label = https_origin(site.url)[0]
        name = label.encode()[:60].decode(errors="ignore")
        connectivity = Rule(site.url, "https-connectivity", f"{name} HTTPS connectivity")
        report_check(observe, connectivity, not connected, detail, sampled_at)
        report_check(observe, Rule(site.url, "https-latency", f"{name} HTTPS response time", "gt", "ms", 1000, 3),
                     elapsed, detail if connected else "Response time unavailable until HTTPS is reachable.", sampled_at)
        observe.status(connectivity.key, connectivity.label, "Ready" if connected else "Needs attention", detail, site.interval)
