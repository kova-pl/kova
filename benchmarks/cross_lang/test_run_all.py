"""Exercise paired report publication without running or overwriting benchmarks."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import run_all as runner


def fixture():
    metrics = {
        runner.B1: dict(ops_per_second=100, elapsed_ns=10, peak_rss_bytes=1024),
        runner.B2: dict(p50_ns=1, p99_ns=2, p999_ns=3, max_ns=4, peak_rss_bytes=1024, go_gc_cycles=2),
        runner.B3: dict(qps=100, p50_ns=1, p99_ns=2, p999_ns=3, errors=0, server_peak_rss_bytes=1024),
        runner.B4: dict(elapsed_ns=10, peak_rss_bytes=1024),
        runner.B5: dict(phase_ns=dict.fromkeys(runner.PHASES, 10), peak_rss_bytes=1024),
        runner.B6: dict(compile_ns=10, stripped_bytes=1024, sloc=10),
    }
    results = {}
    for workload, values in metrics.items():
        profiles = {runner.B5: runner.DISPATCH_LANGUAGES, runner.B6: runner.BUILD_PROFILES}.get(
            workload, runner.LANGUAGES
        )
        widths = (32, 64, 128) if workload == runner.B3 else (None,)
        results[workload] = [
            dict(values, profile=profile, round=index, **({"workers": width} if width else {}))
            for width in widths for profile in profiles for index in (1, 2)
        ]
    results[runner.B1][1]["elapsed_ns"] = 30
    return {
        "provenance": {"git_head_sha": "a" * 40, "keelc_sha256": "b" * 64},
        "toolchain": {
            "keel": {"stdlib_revision": "revision", "http_adapter": "native"},
            "host": {"cpu": "cpu", "logical_cpus": 1, "memory_bytes": 1024**3, "macos": "test", "os_build": "test"},
            "go": "go", "rustc": "rustc", "clang": "clang",
        },
        "warmup_rounds": 1,
        "measured_rounds": 2,
        "b3_conns": (32, 64, 128),
        "benchmarks": results,
        "summary": runner.summarize_rounds(results),
    }


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(runner, "SUITE", self.directory))
        self.json = self.directory / "results.json"
        self.md = self.directory / "results.md"
        self.report = fixture()

    def verify(self, status, message):
        log = io.StringIO()
        with redirect_stdout(log), redirect_stderr(log):
            self.assertEqual(runner.main(["--verify-sync"]), status)
        self.assertIn(message, log.getvalue())

    def test_sync_and_round_statistics(self):
        runner.publish_reports(self.report, self.directory)
        self.verify(0, "in sync")
        stats = json.loads(self.json.read_bytes())["summary"][runner.B1][0]["metrics"]["elapsed_ns"]
        self.assertEqual(stats, {"median": 20, "min": 10, "max": 30})
        self.assertIn("| elapsed_ns | 20.0 | 10 | 30 | 10 | 30 |", self.md.read_text())
        self.assertIn("128 connections", self.md.read_text())

        other = self.report["provenance"] | {"timestamp_utc": "new run"}
        mismatched = self.report | {"provenance": other}
        self.json.write_text(json.dumps(mismatched))
        self.verify(1, "different measurement runs")

        for key in ("git_head_sha", "keelc_sha256"):
            mismatched = self.report | {"provenance": self.report["provenance"] | {key: "other"}}
            self.json.write_text(json.dumps(mismatched))
            self.verify(1, f"disagree on {key}")

    def test_failed_second_rename_restores_previous_report(self):
        runner.publish_reports(self.report, self.directory)
        original = self.json.read_bytes(), self.md.read_bytes()
        replace = Path.replace

        def fail_markdown(path, dest):
            if dest == self.md:
                self.assertTrue(path.is_file())
                self.assertEqual(path.stat().st_dev, self.directory.stat().st_dev)
                raise OSError("injected Markdown rename failure")
            return replace(path, dest)

        changed = self.report | {"measured_rounds": 3}
        with patch.object(Path, "replace", fail_markdown), self.assertRaisesRegex(OSError, "injected"):
            runner.publish_reports(changed, self.directory)
        self.assertEqual((self.json.read_bytes(), self.md.read_bytes()), original)
        self.assertEqual(set(self.directory.iterdir()), {self.json, self.md})
        self.verify(0, "in sync")


if __name__ == "__main__":
    unittest.main()
