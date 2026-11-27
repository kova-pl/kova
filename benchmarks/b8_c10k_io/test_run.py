import contextlib
from copy import deepcopy
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from . import run


class CliTest(unittest.TestCase):
    def test_defaults_and_smoke_override(self):
        defaults = run.parse_args([])
        self.assertEqual(defaults.rounds, 3)
        self.assertEqual(defaults.out_dir, run.SUITE)
        self.assertIsNone(defaults.keelc)
        self.assertFalse(defaults.smoke)
        self.assertFalse(defaults.verify_sync)
        args = run.parse_args([
            "--keelc", "/tmp/keelc", "--rounds", "9", "--smoke",
            "--verify-sync", "--out-dir", "/tmp/b8",
        ])
        self.assertEqual(args.keelc, Path("/tmp/keelc"))
        self.assertEqual(args.out_dir, Path("/tmp/b8"))
        self.assertEqual(args.rounds, 1)
        self.assertTrue(args.smoke)
        self.assertTrue(args.verify_sync)

    def test_invalid_round_count(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            run.parse_args(["--rounds", "0"])
        self.assertEqual(raised.exception.code, 2)

    def test_lower_kernel_fd_cap(self):
        with (
            patch.object(run, "value", return_value="2048"),
            patch.object(run.resource, "getrlimit", side_effect=[(256, 50000), (2048, 50000)]),
            patch.object(run.resource, "setrlimit") as set_limit,
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            budget = run.descriptor_budget()
        set_limit.assert_called_once_with(run.resource.RLIMIT_NOFILE, (2048, 50000))
        self.assertEqual(budget["max_supported_connections"], 2048 - run.FD_RESERVE)
        self.assertIn("2048", stderr.getvalue())


class ReportTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        http_row = {
            "server_peak_rss_bytes": 4096, "rss_kib_per_connection": 0.03125,
            "qps": 60, "active_qps": 55, "heartbeats": 180, "missed_heartbeat_ticks": 0,
            "p50_us": 5050, "p99_us": 5100, "p999_us": 5150, "max_us": 5200,
            "errors": 0, "response_checksum": run.http_checksum(26),
        }
        spawn_row = {"wall_ms": 10, "peak_rss_bytes": 4096, "tasks": 1000, "checksum": 454645343}
        self.report = {
            "schema_version": "1.0",
            "suite": run.SUITE.name,
            "provenance": {"git_head_sha": "abc", "keelc_sha256": "123", "rounds": 1, "warmup": 1},
            "configuration": {
                "measured_connection_counts": [128], "skipped_connection_counts": [512],
                "nofile": {"max_supported_connections": 256},
            },
            "metrics": {
                "connections": {"keel-o3": {"128": run.summarize([http_row], run.HTTP_MEASURES)}},
                "spawn": {"keel-o3": run.summarize([spawn_row], run.SPAWN_MEASURES)},
            },
        }

    def cli_verify(self):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as stderr:
            status = run.main(["--verify-sync", "--out-dir", str(self.directory)])
        return status, stderr.getvalue()

    def test_publish_and_verify_sync(self):
        run.publish_reports(self.report, self.directory)
        json_data = (self.directory / "results.json").read_bytes()
        md = (self.directory / "results.md").read_text()
        self.assertEqual(json.loads(json_data), self.report)
        self.assertIn(f"Report JSON SHA-256 `{hashlib.sha256(json_data).hexdigest()}`", md)
        self.assertIn(f"```json\n{json.dumps(self.report['provenance'], indent=2)}\n```", md)
        self.assertIn("Skipped widths 512", md)
        self.assertIn("454645343", md)
        self.assertEqual(self.cli_verify(), (0, ""))

    def test_verify_sync_detects_missing_and_tampered_reports(self):
        self.assertEqual(self.cli_verify()[0], 1)
        run.publish_reports(self.report, self.directory)
        json_path = self.directory / "results.json"
        with json_path.open("ab") as file:
            file.write(b"\n")
        status, error = self.cli_verify()
        self.assertEqual(status, 1)
        self.assertIn("SHA-256 does not match", error)
        run.publish_reports(self.report, self.directory)
        md_path = self.directory / "results.md"
        md_path.write_text(md_path.read_text().replace("454645343", "0"))
        status, error = self.cli_verify()
        self.assertEqual(status, 1)
        self.assertIn("differs from the rendered JSON", error)

    def test_failed_second_replace_restores_previous_report(self):
        run.publish_reports(self.report, self.directory)
        updated = deepcopy(self.report)
        updated["provenance"]["git_head_sha"] = "updated"
        replace = run.os.replace

        def fail_markdown(source, destination):
            if destination.name == "results.md":
                raise OSError("Markdown rename failed")
            replace(source, destination)

        with patch.object(run.os, "replace", side_effect=fail_markdown), self.assertRaises(OSError):
            run.publish_reports(updated, self.directory)
        self.assertEqual(self.cli_verify(), (0, ""))
        self.assertEqual(json.loads((self.directory / "results.json").read_bytes()), self.report)


if __name__ == "__main__":
    unittest.main()
