"""Verify alert transitions and HTTPS probe boundaries with deterministic responses."""

from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
from observe_alerts import Rule, Site, evaluate, probe_site, sites_from_profile


class ObserveAlertsTest(unittest.TestCase):
    def test_consecutive_outages_missing_data_and_recovery(self):
        rule = Rule("https://example.invalid/", "https-connectivity", "Website connectivity")
        state = {"enabled": "on", "checked": "", "threshold": "1", "state": "Waiting", "opened": "",
                 "recovered": "", "bad": "0", "good": "0", "trigger": "2", "recover": "2", "revision": "version"}

        def sample(second, value):
            at = f"2026-12-07T00:00:{second:02}Z"
            update = evaluate(rule, state, value, "Sample", at)
            state.update(state=update["state"], opened=update["opened_at"], recovered=update["recovered_at"],
                         bad=update["bad_streak"], good=update["good_streak"], checked=at)
            return update

        self.assertEqual(sample(1, True)["state"], "Waiting")
        opened = sample(2, True)
        self.assertEqual(opened["state"], "Firing")
        self.assertEqual(opened["opened_at"], "2026-12-07T00:00:02Z")
        self.assertIsNone(evaluate(rule, state, True, "Replay", state["checked"]))
        self.assertEqual(sample(3, False)["state"], "Firing")
        self.assertEqual(sample(4, None)["good_streak"], 0)
        self.assertEqual(sample(5, False)["state"], "Firing")
        recovered = sample(6, False)
        self.assertEqual(recovered["state"], "Healthy")
        self.assertEqual(recovered["recovered_at"], "2026-12-07T00:00:06Z")

    def test_default_https_fast_threshold_and_resource_threshold_boundaries(self):
        profile = {"web_probes": {"web0": {"nginx_host": "example.invalid", "nginx_tls_redirect": "/ready"}}}
        self.assertEqual(sites_from_profile(profile), [Site("https://example.invalid/ready")])
        self.assertEqual(sites_from_profile({**profile, "https_sites": []}), [])
        state = {"enabled": "on", "checked": "", "threshold": "1000", "state": "Healthy", "opened": "",
                 "recovered": "", "bad": "2", "good": "0", "trigger": "3", "recover": "2", "revision": "version"}
        latency = Rule("example.invalid", "https-latency", "Website response time", "gt", "ms", 1000, 3)
        self.assertEqual(evaluate(latency, state, 1000, "Within budget", "a")["bad_streak"], 0)
        self.assertEqual(evaluate(latency, state, 1001, "Slow", "a")["state"], "Firing")
        self.assertEqual(evaluate(latency, state, None, "Unavailable", "a")["bad_streak"], 0)
        cpu = Rule("host", "cpu", "CPU usage", "gte", "percent", 90, 3)
        self.assertEqual(evaluate(cpu, {**state, "threshold": "90"}, 90, "CPU high", "a")["state"], "Firing")

    def test_https_requires_final_success_on_the_configured_origin(self):
        first = MagicMock(code=302, headers={"Location": "/ready"})
        final = MagicMock(code=204)
        site = Site("https://example.invalid/")
        with patch("observe_alerts.request.build_opener") as build:
            opener = build.return_value
            opener.open.side_effect = [first, final]
            verified, latency, _ = probe_site(site)
            self.assertTrue(verified)
            self.assertIsInstance(latency, int)
            self.assertEqual(opener.open.call_args.args[0].full_url, "https://example.invalid/ready")
        first.headers = {"Location": "https://elsewhere.invalid/"}
        with patch("observe_alerts.request.build_opener") as build:
            build.return_value.open.return_value = first
            self.assertFalse(probe_site(site)[0])
            build.return_value.open.assert_called_once()
        with self.assertRaises(ValueError):
            sites_from_profile({"https_sites": [{"url": "http://example.invalid/"}]})


if __name__ == "__main__":
    unittest.main()
