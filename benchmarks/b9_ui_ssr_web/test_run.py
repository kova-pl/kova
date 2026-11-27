"""Unit tests for the suite CLI and report synchronization."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location("b9_run", Path(__file__).with_name("run.py"))
run = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(run)

FR_SPEC = importlib.util.spec_from_file_location(
    "b9_fr_bench", Path(__file__).with_name("fast_refresh") / "fr_bench.py")
fr_bench = importlib.util.module_from_spec(FR_SPEC)
FR_SPEC.loader.exec_module(fr_bench)


def fixture():
    ssr = {
        "rows": 1000, "renders_per_round": 7,
        "profiles": {
            "keyed": {
                "html_sha256": "a" * 64, "html_bytes": 10000,
                "renderers": {"keel": run.summarize_rounds([{
                    "render_us": 8, "renders_per_second": 125000, "peak_rss_bytes": 4 * 2**20,
                    "heap_allocations_per_render": 0,
                }])},
            },
        },
    }
    cold = dict(fcp_ms=20, tti_ms=31, first_click_ms=1, html_to_first_handler_ms=19,
                resume_gzip_bytes=3463, resume_transfer_bytes=3763, wasm_transfer_bytes=1900,
                total_transfer_bytes=20000, preserved_rows=1000)
    dom = {op + suffix: 3 for op in run.OPERATIONS for suffix in ("_mutation_ms", "_ms")}
    browser = {"ssr_rows": 1000, "dom_rows": 200, "console_errors": 0,
               "profiles": {"resume": run.summarize_rounds([{**cold, **dom}])}}
    refresh = {"20": {"profiles": {"keel_path0": {"pooled": run.refresh_latencies([1, 3, 7])}}}}
    return {
        "schema_version": "1.0", "suite": run.SUITE.name,
        "provenance": {"git_head_sha": "a" * 40, "git_dirty": False, "keelc_sha256": "b" * 64,
                       "libkeel_rt_sha256": "c" * 64, "platform": "Darwin", "cpu": "arm64",
                       "logical_cpus": 12, "memory_bytes": 2**35, "rounds": 1, "warmup": 1, "smoke": True,
                       "timestamp_utc": "2026-11-28T00:00:00+00:00", "toolchains": {"node": {"version": "v26"}}},
        "metrics": {"ssr": ssr, "browser": browser, "fast_refresh": refresh},
    }


class CliTest(unittest.TestCase):
    def test_defaults(self):
        args = run.parse_args([])
        self.assertEqual(args.rounds, 3)
        self.assertEqual(args.out_dir, run.SUITE)
        self.assertIsNone(args.keelc)
        self.assertFalse(args.smoke)
        self.assertFalse(args.verify_sync)

    def test_flags(self):
        args = run.parse_args(["--rounds", "4", "--keelc", "/tmp/keelc",
                               "--out-dir", "/tmp/b9", "--smoke", "--verify-sync"])
        self.assertEqual(args.rounds, 4)
        self.assertEqual(args.keelc, Path("/tmp/keelc"))
        self.assertEqual(args.out_dir, Path("/tmp/b9"))
        self.assertTrue(args.smoke)
        self.assertTrue(args.verify_sync)

    def test_rejects_nonpositive_rounds(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            run.parse_args(["--rounds", "0"])
        self.assertEqual(error.exception.code, 2)


class ReportTest(unittest.TestCase):
    def test_markdown_renders_metrics_and_provenance(self):
        report = fixture()
        markdown = run.report_markdown(report, "d" * 64)
        self.assertIn("## Provenance\n\n```json\n" + json.dumps(report["provenance"], indent=2), markdown)
        self.assertIn("Report JSON SHA-256 `" + "d" * 64 + "`", markdown)
        self.assertIn("| keyed | keel | reused | 8.00 | 125,000 | 4.00 | 0.00 |", markdown)
        self.assertIn("| 20 | keel_path0 | 3.00 | 7.00 | 7.00 |", markdown)

    def test_verify_sync_cli_accepts_pair_without_toolchains(self):
        with tempfile.TemporaryDirectory() as temp:
            run.publish_reports(fixture(), Path(temp))
            with redirect_stdout(io.StringIO()):
                self.assertEqual(run.main(["--verify-sync", "--out-dir", temp, "--keelc", "/absent"]), 0)
            self.assertEqual(sorted(os.listdir(temp)), ["results.json", "results.md"])

    def test_verify_sync_rejects_missing_and_stale_reports(self):
        with tempfile.TemporaryDirectory() as temp, redirect_stderr(io.StringIO()):
            out = Path(temp)
            args = ["--verify-sync", "--out-dir", temp]
            self.assertEqual(run.main(args), 1)
            run.publish_reports(fixture(), out)
            json_path = out / "results.json"
            json_path.write_bytes(json_path.read_bytes() + b" ")
            self.assertEqual(run.main(args), 1)
            run.publish_reports(fixture(), out)
            markdown = out / "results.md"
            markdown.write_bytes(markdown.read_bytes().replace(b'"git_dirty": false', b'"git_dirty": true'))
            self.assertEqual(run.main(args), 1)

    def test_publish_restores_prior_pair_when_second_rename_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp)
            report = fixture()
            run.publish_reports(report, out)
            original = (out / "results.json").read_bytes()
            updated = deepcopy(report)
            updated["provenance"]["git_dirty"] = True
            replace = os.replace

            def fail_markdown(source, destination):
                if destination.name == "results.md":
                    raise OSError("simulated rename failure")
                replace(source, destination)

            with patch.object(run.os, "replace", side_effect=fail_markdown):
                with self.assertRaisesRegex(OSError, "simulated rename failure"):
                    run.publish_reports(updated, out)
            self.assertEqual((out / "results.json").read_bytes(), original)
            run.verify_sync(out)

    def test_publish_restores_prior_json_when_second_rename_is_interrupted(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp)
            report = fixture()
            run.publish_reports(report, out)
            original = (out / "results.json").read_bytes()
            updated = deepcopy(report)
            updated["provenance"]["git_dirty"] = True
            replace = os.replace

            def interrupt_markdown(source, destination):
                if destination.name == "results.md":
                    raise KeyboardInterrupt
                replace(source, destination)

            with patch.object(run.os, "replace", side_effect=interrupt_markdown):
                with self.assertRaises(KeyboardInterrupt):
                    run.publish_reports(updated, out)
            self.assertEqual((out / "results.json").read_bytes(), original)
            run.verify_sync(out)


class _FakeSocket:
    def settimeout(self, timeout):
        self.timeout = timeout


class _FakeResponse:
    def __init__(self, lines):
        self.lines = iter(lines)

    def readline(self):
        return next(self.lines, b"")


class FastRefreshTest(unittest.TestCase):
    def test_read_sse_frame_skips_heartbeats_and_comments(self):
        response = _FakeResponse([
            b":heartbeat\n", b"\n",
            b": another comment\n", b"\n",
            b"id: 7\n", b":comment between fields\n",
            b"event: fast_refresh_path0\n", b'data: {"generation": 7}\n', b"\n",
        ])
        frame = fr_bench.read_sse_frame(
            response, _FakeSocket(), time.monotonic() + 1, require_event=True)
        self.assertEqual(frame[b"id"], b"7")
        self.assertEqual(frame[b"event"], b"fast_refresh_path0")
        self.assertEqual(frame[b"data"], b'{"generation": 7}')

    def test_read_sse_frame_consumes_initial_comment_frame(self):
        response = _FakeResponse([b": connected\n", b"\n"])
        frame = fr_bench.read_sse_frame(response, _FakeSocket(), time.monotonic() + 1)
        self.assertNotIn(b"event", frame)
        self.assertNotIn(b"data", frame)

    def test_saves_times_delivery_not_producer_notification(self):
        with tempfile.TemporaryDirectory() as temp:
            leaf = Path(temp) / "p001.keel"
            leaf.write_text("initial")

            def verify(event, edit):
                return fr_bench.view_data(1, edit), 5_000_000_000

            with patch.object(fr_bench.time, "perf_counter_ns", return_value=1_000_000_000):
                measurements, _ = fr_bench.saves(
                    lambda: (1, {}), leaf, lambda package, edit: "next",
                    verify, packages=2, rounds=1, warmup=0, iterations=1)
        self.assertEqual(measurements, [[4000.0]])


if __name__ == "__main__":
    unittest.main()
