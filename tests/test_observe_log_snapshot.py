"""Test source routing and safe reads without an SSH host or Docker."""

from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import observe_log_snapshot as logs
from observe_sync import publish_log_batches


class ObserveLogsTest(unittest.TestCase):
    def test_correlation_ids_survive_json_and_text_without_fabricating_or_ambiguously_matching(self):
        import json
        stamp = datetime(2026, 12, 6, tzinfo=timezone.utc)
        for value in ("a" * 32, "b" * 64):
            for line in (f"event=request_admitted request_id={value}", json.dumps({"trace_id": value, "message": "ready"})):
                with self.subTest(value=value, line=line):
                    entry = logs.log_entry("runtime", 1, line, stamp)
                    self.assertEqual(entry["correlation_id"], value)
        for line in ("ready", "request_id=" + "x" * 65, "request_id=private/token",
                     "request_id=first trace_id=second", '{"request_id":42}'):
            with self.subTest(invalid=line):
                self.assertNotIn("correlation_id", logs.log_entry("runtime", 1, line, stamp))

    def test_nginx_requests_have_a_rolling_minute_and_real_zero(self):
        with tempfile.TemporaryDirectory(prefix="observe-nginx-test-") as folder:
            path = Path(folder).resolve() / "access.log"
            path.write_text('127.0.0.1 - - [05/Dec/2026:15:12:00 +0000] "GET / HTTP/1.1" 200 12\n'
                            '127.0.0.1 - - [05/Dec/2026:15:12:01 +0000] "GET / HTTP/1.1" 200 12\n'
                            '127.0.0.1 - - [05/Dec/2026:15:13:00 +0000] "GET / HTTP/1.1" 404 0\n'
                            '127.0.0.1 - - [05/Dec/2026:15:13:01 +0000] "GET / HTTP/1.1" 200 12\n')
            self.assertEqual(logs.nginx_requests("2026-12-05T15:13:00Z", [str(path)]), 2)
            self.assertEqual(logs.nginx_requests("2026-12-05T15:20:00Z", [str(path)]), 0)
            self.assertIsNone(logs.nginx_requests("2026-12-05T15:13:00Z", [str(path) + ".missing"]))

    def test_freshclam_signature_log_has_its_own_source_and_event_time(self):
        line = b"Sat Dec  5 14:40:24 2026 -> daily.cvd database is up-to-date\n"
        with patch.object(logs, "read_command", return_value=line) as read:
            entry, = logs.freshclam_entries("pharos-clamav-clamav-1")
        self.assertEqual(read.call_args.args[0][-4:], ["tail", "-n", "120", "/var/log/clamav/freshclam.log"])
        self.assertEqual(entry["source"], "FreshClam")
        self.assertEqual(entry["observed_at"], "2026-12-05T14:40:24+00:00")
        self.assertIn("up-to-date", entry["message"])

    def test_upload_retries_throttling_and_services_take_turns(self):
        observe = Mock()
        observe.fetch.side_effect = [(429, ""), (303, ""), (303, ""), (303, "")]
        records = {"1": [{"collector_key": str(key)} for key in range(13)],
                   "2": [{"collector_key": "a"}], "3": [{"collector_key": "unscoped"}]}
        with patch("observe_sync.time.sleep") as sleep, patch("observe_sync.time.monotonic", return_value=100):
            self.assertEqual(publish_log_batches(observe, records, {"1", "2"}), 14)
        self.assertEqual([call.args[0].split("/")[-2] for call in observe.fetch.call_args_list],
                         ["1", "1", "2", "1"])
        self.assertEqual(observe.fetch.call_args_list[0], observe.fetch.call_args_list[1])
        self.assertIn(5, [call.args[0] for call in sleep.call_args_list])

    def test_catalog_skips_symlinks_and_reads_only_new_complete_lines(self):
        with tempfile.TemporaryDirectory(prefix="observe-log-test-") as folder:
            root = Path(folder).resolve()
            log = root / "service.log"
            log.write_text("First error password=private\nPartial")
            (root / "redirect.log").symlink_to(log)
            (root / "credentials.json").write_text("private")
            self.assertEqual(list(logs.scan([str(root)], []).values()), [str(log)])
            stamp = datetime(2026, 12, 6, tzinfo=timezone.utc)
            initial, offset = logs.read_file(str(log), None, stamp)
            self.assertEqual([entry["message"] for entry in initial], ["First error password=[redacted]"])
            self.assertEqual(initial[0]["severity"], "error")
            with log.open("a") as stream:
                stream.write(" line\n")
            next_entries, _ = logs.read_file(str(log), offset, stamp)
            self.assertEqual([entry["message"] for entry in next_entries], ["Partial line"])
            with self.assertRaises(OSError):
                logs.read_file(str(root / "redirect.log"), None, stamp)

    def test_defaults_attachments_and_docker_have_distinct_service_routes(self):
        nginx = "/var/log/nginx/access.log"
        custom = "/opt/service/logs/custom.log"
        files = {logs.digest(nginx): nginx, logs.digest(custom): custom}
        def file_read(path, _, stamp):
            return [logs.log_entry(path, 0, f"Log from {path}", stamp)], [1, 2, 3]

        with patch.object(logs, "scan", return_value=files), patch.object(logs, "read_file", side_effect=file_read), \
             patch.object(logs, "docker_output", side_effect=lambda container: f"2026-12-06T02:00:00.123456789Z {container} ready\n".encode()):
            result = logs.snapshot({"units": {"nginx": "1"}, "containers": {"postgres": "2", "keycloak": "3"},
                                    "attachments": [("3", logs.digest(custom)), ("2", "unlisted")], "cursors": {}})
        self.assertEqual([entry["source"] for entry in result["records"]["1"]], [nginx])
        self.assertEqual([entry["source"] for entry in result["records"]["2"]], ["Docker · postgres"])
        self.assertEqual([entry["source"] for entry in result["records"]["3"]], [custom, "Docker · keycloak"])
        self.assertEqual(result["records"]["2"][0]["observed_at"], "2026-12-06T02:00:00.123456+00:00")

    def test_journal_fallback_uses_unit_priority_and_reports_unavailable_docker(self):
        data = b'{"__CURSOR":"record-1","__REALTIME_TIMESTAMP":"1796522400000000","MESSAGE":"Stopped password=private","PRIORITY":"3"}\n'
        with patch.object(logs, "read_command", return_value=data) as read, \
             patch.object(logs, "scan", return_value={}), patch.object(logs, "docker_output", return_value=None):
            result = logs.snapshot({"units": {"daemon": "1"}, "containers": {"db": "2"},
                                    "attachments": [], "cursors": {}})
        self.assertEqual(read.call_args.args[0][-1], "_SYSTEMD_UNIT=daemon.service")
        entry, = result["records"]["1"]
        self.assertEqual((entry["source"], entry["severity"], entry["message"]),
                         ("Journal · daemon.service", "error", "Stopped password=[redacted]"))
        self.assertEqual(result["issues"], {"Docker streams": 1})


if __name__ == "__main__":
    unittest.main()
