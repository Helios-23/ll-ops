"""Unit coverage for the ops DNS and telemetry projections."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

BIN = Path(__file__).resolve().parents[1] / "bin"
sys.path.insert(0, str(BIN))
import observe_sync
from observe_discovery import configured_sources, read_profile
from observe_resources import (classic_firewall, effective_firewall_entries, installed_region,
                               installed_ssh_keys, ssh_key_rows, terraform_resource)
from observe_spaceship import summarize_dns
from observe_ssh_snapshot import creation_dates, recent_usage, snapshot


class ObserveProjectionTest(unittest.TestCase):

    def test_remote_observe_requires_an_exact_trusted_https_origin(self):
        with tempfile.TemporaryDirectory() as directory:
            missing_credentials = Path(directory) / "operator-access.txt"
            with self.assertRaisesRegex(ValueError, "private operator-access.txt"):
                observe_sync.Observe("https://qa.example/observe/", missing_credentials, "https://qa.example")
            with self.assertRaisesRegex(ValueError, "private operator-access.txt"):
                observe_sync.Observe("http://127.0.0.1:8789/observe/", missing_credentials)
            for url, trust in (("https://qa.example/observe/", None),
                               ("https://other.example/observe/", "https://qa.example"),
                               ("http://qa.example/observe/", "http://qa.example"),
                               ("https://qa.example:8443/observe/", "https://qa.example")):
                with self.assertRaisesRegex(ValueError, "matching HTTPS origin"):
                    observe_sync.Observe(url, missing_credentials, trust)

    def test_inventory_only_and_mixed_provider_topology(self):
        hosts = {f"host{index}": {} for index in range(4)}
        providers = ["aws", "azure", "incus", "private-cloud"]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile = read_profile(None, root, {})
            topology, state, outputs = configured_sources(profile, hosts)
            self.assertEqual(topology[0].hosts, dict.fromkeys(hosts, ""))
            self.assertEqual((state, outputs), ({}, {}))
            tfstate = root / "terraform.tfstate"
            declarations = [{"provider": provider, "name": "Production",
                             "hosts": {f"host{index}": f"instance{index}"}}
                            for index, provider in enumerate(providers)]
            tfstate.write_text(json.dumps({"outputs": {"observe_networks": {"value": declarations}}}))
            profile["terraform_state"] = str(tfstate)
            topology, state, _ = configured_sources(profile, hosts)
            self.assertFalse(state)
            self.assertEqual([network.provider for network in topology], providers)
            observe = Mock()
            observe.node.side_effect = [f"/observe/nodes/{index}" for index in range(1, 9)]
            destinations = observe_sync.publish_networks(observe, topology)
            self.assertEqual(destinations["host2"], ("/observe/nodes/6", "instance2"))
            self.assertEqual(observe.node.call_args_list[0].kwargs["name"], "AWS")
            declarations[1]["hosts"]["host0"] = "duplicate"
            tfstate.write_text(json.dumps({"outputs": {"observe_networks": {"value": declarations}}}))
            with self.assertRaisesRegex(ValueError, "Choose one primary topology network for host0"):
                configured_sources(profile, hosts)

    def test_ssh_preflight_classifies_host_trust_and_auth_separately(self):
        profile = {"ssh_user": "devops"}
        for stderr, hint in (("Host key verification failed.", "known_hosts"),
                             ("Permission denied (publickey).", "account and key")):
            result = subprocess.CompletedProcess([], 255, "", stderr)
            with patch.object(observe_sync.subprocess, "run", return_value=result) as run:
                self.assertIn(hint, observe_sync.check_ssh("web0", {}, profile))
                self.assertIn("StrictHostKeyChecking=yes", run.call_args.args[0])
                self.assertEqual(run.call_args.args[0][-1], "true")

    def test_switching_inventory_releases_host_specific_defaults(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            saved = root / "observe.json"
            saved.write_text(json.dumps({"inventory": "inventory/first", "host_group": "first",
                                         "service_intervals_seconds": {"host0": {"nginx.service": 15}}}))
            retained = read_profile(saved, root, {"inventory": "inventory/first"})
            self.assertEqual(retained["host_group"], "first")
            switched = read_profile(saved, root, {"inventory": "inventory/other"})
            self.assertEqual(switched["inventory"], "inventory/other")
            self.assertNotIn("host_group", switched)
            self.assertNotIn("service_intervals_seconds", switched)

    def test_source_success_retries_a_conflicting_write(self):
        collector = object.__new__(observe_sync.Observe)
        collector.fetch = Mock(side_effect=[(409, ""), (303, "")])
        with patch.object(observe_sync.time, "sleep") as delay:
            collector.status("host-metrics", "Host metrics", "Ready", "Sample received.", 15)
        self.assertEqual(collector.fetch.call_count, 2)
        self.assertEqual(collector.fetch.call_args.args[0], "/observe/sources/status/success")
        self.assertIn("next_poll", collector.fetch.call_args.args[1])
        delay.assert_called_once()

    def test_compute_vm_label_uses_the_instance_at_the_inventory_address(self):
        interface = {"access_config": [{"nat_ip": "192.0.2.7"}]}
        instance = {"name": "compute-instance", "network_interface": [interface]}
        state = {"resources": [{
            "mode": "managed", "type": "google_compute_instance", "instances": [{"attributes": instance}],
        }]}
        self.assertIsNone(observe_sync.find_terraform_interface(state, "192.0.2.8"))
        self.assertEqual(observe_sync.find_terraform_interface(state, "192.0.2.7"), (instance, interface))
        self.assertEqual(observe_sync.vm_display_name(instance["name"], "web0"), "compute-instance (web0)")
        long_name = "instance-" + "a" * 54
        label = observe_sync.vm_display_name(long_name, "界" * 13)
        self.assertEqual(label, f"{long_name} ({'界' * 10}…)")
        self.assertLessEqual(len(label.encode()), 100)

    def test_terraform_firewall_displays_effective_rule_fields(self):
        rule = classic_firewall({
            "name": "allow-ssh-http", "direction": "INGRESS", "priority": 1000, "disabled": False,
            "allow": [{"protocol": "tcp", "ports": ["22", "80", "443"]}, {"protocol": "udp", "ports": ["53-54"]}],
            "source_ranges": ["192.0.2.0/24"], "target_tags": ["web"],
            "unrelated": "ignore me",
        })
        self.assertEqual(rule["name"], "allow-ssh-http")
        self.assertIn("Allow:\nPort  tcp 22 80 443   Source ranges: 192.0.2.0/24", rule["details"])
        self.assertIn("\nPort  udp 53-54   Source ranges: 192.0.2.0/24", rule["details"])
        self.assertIn("Target tags: web", rule["details"])
        self.assertNotIn("ignore me", rule["details"])

    def test_gcp_firewall_union_keeps_policy_entries_and_distinct_named_siblings(self):
        shared = {"name": "allow-web", "allowed": [{"IPProtocol": "tcp", "ports": ["443"]}],
                  "sourceRanges": ["0.0.0.0/0"]}
        network = {"firewalls": [shared, {"name": "deny-egress", "denied": [{"IPProtocol": "all"}],
                                         "destinationRanges": ["192.0.2.0/24"]}]}
        interface = {"firewalls": [shared], "firewallPolicys": [
            {"name": "12345", "shortName": "regional-edge", "type": "REGIONAL_NETWORK_FIREWALL_POLICY", "rules": [
                {"priority": 100, "ruleName": "allow-health", "action": "allow",
                 "match": {"srcIpRanges": ["198.51.100.0/24"], "layer4Configs": [{"ipProtocol": "tcp", "ports": ["8080"]}]}},
            ]},
        ]}
        entries = effective_firewall_entries([network, interface])
        self.assertEqual([rule["name"] for rule in entries], ["allow-web", "deny-egress", "allow-health"])
        self.assertIn("Deny:\nPort  all   Destination ranges: 192.0.2.0/24", entries[1]["details"])
        self.assertIn("Allow:\nPort  tcp 8080   Source ranges: 198.51.100.0/24", entries[2]["details"])

    def test_ssh_inventory_correlates_only_successful_logins_for_installed_keys(self):
        first = "SHA256:" + "a" * 43
        second = "SHA256:" + "b" * 43

        def event(action, username, fingerprint, timestamp):
            return json.dumps({"MESSAGE": f"{action} publickey for {username} from 192.0.2.1 port 123 ssh2: ED25519 {fingerprint}",
                               "__REALTIME_TIMESTAMP": str(timestamp * 1_000_000)})

        journal = "\n".join((event("Accepted", "devops", first, 1767312000),
                             event("Accepted", "devops", first, 1767225600),
                             event("Accepted", "other", second, 1767312000),
                             event("Failed", "devops", second, 1767312000)))
        keyed_line = 'from="192.0.2.0/24",command="echo test" ssh-ed25519 aaaaaaaaaaaaaaaa comment'
        keys = f"{keyed_line}\n{keyed_line}\nssh-ed25519 bbbbbbbbbbbbbbbb"
        with patch("observe_ssh_snapshot.key_fingerprint", side_effect=[first, first, second]) as fingerprint:
            projection = snapshot(keys, {first: "2025-01-01", second: "2025-02-31"}, recent_usage(journal, "devops"))
        self.assertEqual(fingerprint.call_args_list[0].args, ("ssh-ed25519", "aaaaaaaaaaaaaaaa"))
        projection[0]["fingerprint"] = first
        rows = ssh_key_rows(installed_ssh_keys(projection, "devops", "web0", "us-west1"))
        self.assertEqual(rows, [
            {"entry": "1", "username": "devops", "key_type": "ssh-ed25519", "origin": "web0",
             "created_on": "2025-01-01", "last_used_on": "2026-01-02", "installed_region": "us-west1"},
            {"entry": "2", "username": "devops", "key_type": "ssh-ed25519", "origin": "web0",
             "created_on": "", "last_used_on": "", "installed_region": "us-west1"},
        ])

    def test_ssh_inventory_reads_only_private_creation_records_and_resolves_region(self):
        with tempfile.TemporaryDirectory() as directory:
            records = Path(directory) / "observe_key_creation_dates.json"
            records.write_text('{"SHA256:example":"2025-01-01"}')
            records.chmod(0o644)
            self.assertEqual(creation_dates(records, os.getuid()), {})
            records.chmod(0o600)
            self.assertEqual(creation_dates(records, os.getuid()), {"SHA256:example": "2025-01-01"})
        instance = {"zone": "projects/cloud/zones/us-west1-a"}
        self.assertEqual(installed_region({}, {}, "web0", instance), "us-west1")
        self.assertEqual(installed_region({"host_regions": {"web0": "eu-west-1"}}, {}, "web0"), "eu-west-1")
        self.assertEqual(installed_region({}, {"observe_region": "rack-3"}, "web0", instance), "rack-3")
        self.assertEqual(installed_region({}, {}, "web0"), "")

    def test_service_intervals_allow_independent_units_and_configured_containers(self):
        profile = {
            "service_intervals_seconds": {
                "web0": {"nginx.service": 15, "pharos.service": 30, "container:db": 45},
            },
            "containers": {"web0": {"db": {}}},
        }
        self.assertEqual(observe_sync.poll_intervals(profile), profile["service_intervals_seconds"])
        for invalid in (True, 14, 86_401):
            profile["service_intervals_seconds"]["web0"]["nginx.service"] = invalid
            with self.assertRaises(ValueError):
                observe_sync.poll_intervals(profile)
        self.assertEqual(observe_sync.next_poll(100, 15, 100), 115)
        self.assertEqual(observe_sync.next_poll(100, 15, 134), 145)
        self.assertEqual(observe_sync.next_poll(100, 30, 134), 160)

    def test_targeted_probe_reads_only_selected_unit(self):
        profile = {
            "ssh_user": "test", "ssh_identity": "/dev/null",
            "web_probes": {"web0": {"nginx_host": "example.invalid", "nginx_tls_redirect": "/docs/",
                                     "pharos_socket": "/run/pharos/pharos.sock", "pharos_user": "pharos"}},
        }
        result = subprocess.CompletedProcess([], 0, "#time\n2026-12-04T04:00:00Z\n", "")
        with patch.object(observe_sync.subprocess, "run", return_value=result) as run, \
             patch.object(observe_sync, "read_nginx_requests", return_value=17):
            sample = observe_sync.read_host("web0", {}, [], profile, target="nginx.service")
            self.assertEqual(sample["nginx-requests"], ["17"])
            remote = shlex.split(run.call_args.args[0][-1])
            self.assertEqual(remote[3:], ["targeted", "", "", "example.invalid", "", "pharos", "nginx.service"])
            observe_sync.read_host("web0", {}, ["nginx.service"], profile, independent=["nginx.service"])
            remote = shlex.split(run.call_args.args[0][-1])
            self.assertEqual(remote[3:8], ["full", "", "nginx.service", "", "/run/pharos/pharos.sock"])

    def test_follow_alias_chain_without_following_cycles(self):
        records = {
            "one.invalid": ("/nodes/1", {("CNAME", "two.invalid")}),
            "two.invalid": ("/nodes/2", {("A", "192.0.2.1"), ("CNAME", "one.invalid")}),
        }
        self.assertEqual(observe_sync.addresses_for_name("one.invalid", records), {"192.0.2.1"})
        self.assertEqual(observe_sync.addresses_for_name("else.invalid", records), set())

    def test_mail_and_address_drift_are_independent(self):
        expected = [
            {"type": "A", "name": "web", "address": "192.0.2.7"},
            {"type": "MX", "name": "@", "exchange": "mail.invalid", "preference": 10},
        ]
        actual = [
            {**expected[0], "address": "192.0.2.8"},
            expected[1],
            {"type": "TXT", "name": "@", "value": "v=spf1 -all"},
            {"type": "TXT", "name": "_dmarc", "value": "v=DMARC1; p=reject"},
            {"type": "CNAME", "name": "mail._domainkey", "cname": "dkim.invalid"},
        ]
        summary = summarize_dns(actual, expected)
        self.assertEqual(summary["dns_status"], "degraded")
        self.assertEqual(summary["mail_status"], "healthy")
        self.assertIn("mail.invalid (priority 10)", summary["mail_summary"])
        self.assertNotIn("v=spf1", summary["mail_summary"])

    def test_vitals_use_elapsed_counter_time(self):
        sections = {
            "cpu0": ["cpu 10 0 10 80 0 0 0 0"], "cpu1": ["cpu 20 0 20 160 0 0 0 0"],
            "uptime0": ["200.0 0"], "uptime1": ["202.0 0"],
            "memory": ["MemTotal: 1000 kB", "MemAvailable: 250 kB"],
            "disk": ["/dev/root 100 36 64 36% /"],
            "routes": ["Iface Destination Gateway Flags", "eth0 00000000 00000000 0003"],
            "net0": ["eth0: 100 0 0 0 0 0 0 0 50 0"],
            "net1": ["eth0: 140 0 0 0 0 0 0 0 70 0"],
            "time": ["2026-01-01T00:00:00Z"],
        }
        self.assertEqual(observe_sync.metrics(sections), {
            "sampled_at": sections["time"][0], "cpu_percent": 20, "memory_percent": 75,
            "disk_percent": 36, "uptime_seconds": 202, "rx_bytes_second": 20, "tx_bytes_second": 10,
        })

    def test_container_readiness_and_stats_remain_independent(self):
        timestamp = "2026-12-04T12:00:00Z"
        started = "2026-12-03T10:00:00.123456789Z"
        stats = ["2.5%", "80.1MiB / 512MiB", "8"]
        result = observe_sync.container_observation(
            ["running", "unhealthy", "3", started], stats, timestamp, "PostgreSQL connection readiness")
        self.assertEqual(result["health"], "degraded")
        self.assertEqual(result["memory"], "80.1MiB")
        self.assertEqual(result["restarts"], "3")
        self.assertEqual(result["uptime"], "1d 1h 59m")
        self.assertIn("PostgreSQL connection readiness", result["probe"])
        down = observe_sync.container_observation(
            ["exited", "healthy", "3", started], stats, timestamp, "Keycloak application readiness")
        self.assertEqual(down["health"], "down")
        self.assertEqual(down["cpu"], "")
        self.assertEqual(down["tasks"], "")

    def test_nginx_listener_is_independent_of_pharos_readiness(self):
        probes = {
            "nginx_host": "example.invalid",
            "nginx_tls_redirect": "/docs/",
            "pharos_socket": "/run/pharos/test.sock",
        }
        edge = ["redirect|301|0.0023|https://example.invalid/",
                "tls|301|0.0192|https://example.invalid/docs/"]
        backend = ["health|200|0.0081|", "ready|503|0.0117|"]
        parsed_edge = observe_sync.web_service_observation("nginx.service", edge, probes)
        parsed_backend = observe_sync.web_service_observation("pharos.service", backend, probes)
        self.assertEqual(parsed_edge, ("healthy", "Nginx listener · HTTP 301 · HTTPS 301",
                                       {"response_time": "19.20 ms", "redirect_time": "2.30 ms"}))
        self.assertEqual(parsed_backend, ("degraded", "Pharos Unix socket · /health 200 · /ready 503",
                                          {"response_time": "8.10 ms", "readiness_time": "11.70 ms"}))
        self.assertEqual(observe_sync.web_service_observation("pharos.service", [], probes)[0], "unknown")
        self.assertEqual(observe_sync.web_service_observation("nginx.service", ["tls|000||"], probes)[0], "down")

    def test_cgroup_cpu_omits_a_service_restart(self):
        sections = {
            "uptime0": ["2.0 0"], "uptime1": ["3.0 0"],
            "unit-cpu0:nginx.service": ["InvocationID=first", "CPUUsageNSec=1000000000"],
            "unit-cpu1:nginx.service": ["InvocationID=first", "CPUUsageNSec=1250000000"],
            "unit-cpu0:pharos.service": ["InvocationID=old", "CPUUsageNSec=1000"],
            "unit-cpu1:pharos.service": ["InvocationID=new", "CPUUsageNSec=2000"],
        }
        self.assertEqual(observe_sync.service_cpu("nginx.service", sections), "25.00%")
        self.assertEqual(observe_sync.service_cpu("pharos.service", sections), "")


if __name__ == "__main__":
    unittest.main()
