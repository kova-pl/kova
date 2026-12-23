import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from benchmarks.b7_json_string_cow import run


def report_fixture():
    checksums = {"fnv1a64": "123456789abcdef0", "numeric_sum": 42}
    row = {
        "wall_ms": 12,
        "workload_ms": 10,
        "records_per_second": 100,
        "peak_rss_bytes": 1024,
        "alloc_count": None,
    }
    return {
        "schema_version": "1.0",
        "suite": run.SUITE.name,
        "provenance": {
            "git_head_sha": "a" * 40,
            "git_dirty": False,
            "kova_sha256": "c" * 64,
            "libkeel_rt_sha256": "d" * 64,
            "platform": "macOS-arm64",
            "cpu": "Apple M2 Max",
            "logical_cpus": 12,
            "memory_bytes": 64 * 1024**3,
            "rounds": 1,
            "warmup": 1,
            "smoke": True,
            "timestamp_utc": "2026-11-28T00:00:00+00:00",
            "toolchains": {"kova": {"version": "test"}},
        },
        "workload_sizes": {"json": 1},
        "verification": {"json": checksums},
        "metrics": {"json": {"kova-o3": run.summarize([row], checksums)}},
    }


class CliTests(unittest.TestCase):
    def test_defaults(self):
        args = run.parse_args([])
        self.assertIsNone(args.kova)
        self.assertEqual(args.rounds, 3)
        self.assertEqual(args.out_dir, run.SUITE)
        self.assertFalse(args.smoke)
        self.assertFalse(args.verify_sync)
        self.assertFalse(args.serde_json)

    def test_explicit_options_and_smoke_override(self):
        args = run.parse_args(["--kova", "/tmp/kova", "--out-dir", "out", "--rounds", "5"])
        self.assertEqual(args.kova, Path("/tmp/kova"))
        self.assertEqual(args.out_dir, Path("out"))
        self.assertEqual(args.rounds, 5)
        self.assertEqual(run.parse_args(["--rounds", "8", "--smoke"]).rounds, 1)
        self.assertTrue(run.parse_args(["--verify-sync"]).verify_sync)
        self.assertTrue(run.parse_args(["--serde-json"]).serde_json)

    def test_nonpositive_rounds_fail(self):
        with self.assertRaises(SystemExit) as result, patch("sys.stderr"):
            run.parse_args(["--rounds", "0"])
        self.assertEqual(result.exception.code, 2)

    def test_compiler_paths_find_packaged_compact_runtime(self):
        with tempfile.TemporaryDirectory() as temp:
            package = Path(temp)
            compiler = package / "bin/kova"
            compiler.parent.mkdir()
            compiler.write_bytes(b"compiler")
            compiler.chmod(0o755)
            runtime = package / "lib/libkeel_rt.a"
            compact = package / "lib/libkeel_rt_compact.a"
            runtime.parent.mkdir()
            runtime.write_bytes(b"full")
            compact.write_bytes(b"compact")
            found, found_runtime, found_compact = run.compiler_paths(compiler)
            expected_compiler = compiler.resolve()
            expected_runtime = runtime.resolve()
            expected_compact = compact.resolve()
        self.assertEqual(found, expected_compiler)
        self.assertEqual(found_runtime, expected_runtime)
        self.assertEqual(found_compact, expected_compact)


class VerificationTests(unittest.TestCase):
    def test_fixture_and_reference(self):
        orders = [run.fixture_record(i) for i in range(20)]
        self.assertTrue(all(len(order["tags"][1].encode()) == 23 for order in orders))
        self.assertTrue(all(len(order["description"].encode()) > 64 for order in orders))
        self.assertTrue(all(len(item["payload"].encode()) > 64 and len(item["zones"]) == 2
                            for order in orders for item in order["items"]))
        self.assertEqual(run.fnv_update(b"hello"), 0xa430d84680aabd0b)
        self.assertEqual(run.json_reference(2000), {
            "fnv1a64": "31a5c5fdb2a00fb0", "numeric_sum": 2173600,
        })
        self.assertEqual(run.cow_reference(50000), {
            "unique_inplace": {"checksum": 91614836},
            "shared_read": {"checksum": 331601762},
            "fork_write": {"checksum": 236780052},
        })

    def test_measurement(self):
        rss = b"        0.03 real         0.02 user         0.01 sys\n  16384 maximum resident set size\n"
        checksums, data = run.parse_measurement("json", 10, b"json 42 7 10000000 -1\n", rss, 12000000)
        self.assertEqual(checksums, {"fnv1a64": "000000000000002a", "numeric_sum": 7})
        self.assertEqual(data, {
            "wall_ms": 12, "workload_ms": 10, "records_per_second": 1000,
            "peak_rss_bytes": 16384, "alloc_count": None,
        })
        with self.assertRaisesRegex(ValueError, "Peak RSS"):
            run.parse_measurement("json", 10, b"json 42 7 10000000 19\n", b"", 12000000)

    def test_go_fork_requires_visible_allocations(self):
        expected = {"checksum": 7}
        measurements = {"alloc_count": 0, "peak_rss_bytes": 1, "wall_ms": 1, "workload_ms": 1,
                        "ops_per_second": 1}
        with patch.object(run, "command", return_value=(b"", b"")), patch.object(
            run, "parse_measurement", return_value=(expected, measurements)
        ):
            with self.assertRaisesRegex(ValueError, "at least one allocation"):
                run.measure(Path("go"), "fork_write", 1024, Path("fixture"), None, expected)

    def test_serde_json_profile_only_runs_json_workload(self):
        binaries = ("keel-o3", "rust-serde-json", "c")
        self.assertEqual(run.profiles_for_workload(binaries, "json"), binaries)
        self.assertEqual(run.profiles_for_workload(binaries, "fork_write"), ("keel-o3", "c"))


class ReportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.json_path = self.directory / "results.json"
        self.md_path = self.directory / "results.md"

    def cli_verify(self):
        return subprocess.run([sys.executable, run.SUITE / "run.py", "--verify-sync",
                               "--out-dir", self.directory], capture_output=True, text=True)

    def test_provenance_and_verify_sync_cli(self):
        report = report_fixture()
        run.publish_reports(report, self.directory)
        raw = self.json_path.read_bytes()
        self.assertEqual(json.loads(raw), report)
        rendered = self.md_path.read_text()
        digest = hashlib.sha256(raw).hexdigest()
        self.assertIn(f"Report JSON SHA-256 `{digest}`", rendered)
        self.assertEqual(json.loads(rendered.split("```json\n")[1].split("\n```")[0]), report["provenance"])
        self.assertEqual(self.cli_verify().returncode, 0)

        self.md_path.write_text(rendered.replace("Apple M2 Max", "Different CPU"))
        self.assertNotEqual(self.cli_verify().returncode, 0)
        self.md_path.write_text(rendered)
        self.json_path.write_bytes(raw + b" ")
        self.assertNotEqual(self.cli_verify().returncode, 0)

    def test_markdown_documents_copy_and_sso_caveats(self):
        rendered = run.report_markdown(report_fixture(), "f" * 64)
        self.assertIn("no public owned bulk-copy API", rendered)
        self.assertIn("not a short-string optimization (SSO) microbenchmark", rendered)

    def test_missing_report_fails(self):
        self.assertNotEqual(self.cli_verify().returncode, 0)

    def test_verify_sync_requires_canonical_json(self):
        report = report_fixture()
        run.publish_reports(report, self.directory)
        raw = self.json_path.read_bytes()
        self.json_path.write_bytes(raw.replace(b"\n  ", b"\n    ", 1))
        with self.assertRaisesRegex(ValueError, "canonical deterministic"):
            run.verify_sync(self.directory)

    def test_failed_markdown_replace_restores_previous_pair(self):
        report = report_fixture()
        run.publish_reports(report, self.directory)
        old = self.json_path.read_bytes()
        report["provenance"]["git_dirty"] = True
        replace = os.replace

        def fail_markdown(src, dest):
            if dest == self.md_path:
                raise OSError("cannot replace Markdown")
            replace(src, dest)

        with patch.object(run.os, "replace", side_effect=fail_markdown):
            with self.assertRaisesRegex(OSError, "cannot replace Markdown"):
                run.publish_reports(report, self.directory)
        self.assertEqual(self.json_path.read_bytes(), old)
        run.verify_sync(self.directory)
        self.assertEqual(set(self.directory.iterdir()), {self.json_path, self.md_path})

    def test_interrupted_markdown_replace_restores_previous_pair(self):
        report = report_fixture()
        run.publish_reports(report, self.directory)
        old_json = self.json_path.read_bytes()
        old_markdown = self.md_path.read_bytes()
        report["provenance"]["git_dirty"] = True
        replace = os.replace

        def interrupt_markdown(src, dest):
            if dest == self.md_path:
                raise KeyboardInterrupt
            replace(src, dest)

        with patch.object(run.os, "replace", side_effect=interrupt_markdown):
            with self.assertRaises(KeyboardInterrupt):
                run.publish_reports(report, self.directory)
        self.assertEqual(self.json_path.read_bytes(), old_json)
        self.assertEqual(self.md_path.read_bytes(), old_markdown)
        run.verify_sync(self.directory)

    def test_interrupt_after_markdown_publish_keeps_new_pair(self):
        report = report_fixture()
        run.publish_reports(report, self.directory)
        report["provenance"]["git_dirty"] = True
        expected = (json.dumps(report, indent=2, allow_nan=False) + "\n").encode()
        replace = os.replace

        def interrupt_after_markdown(src, dest):
            replace(src, dest)
            if dest == self.md_path:
                raise KeyboardInterrupt

        with patch.object(run.os, "replace", side_effect=interrupt_after_markdown):
            with self.assertRaises(KeyboardInterrupt):
                run.publish_reports(report, self.directory)
        self.assertEqual(self.json_path.read_bytes(), expected)
        run.verify_sync(self.directory)


if __name__ == "__main__":
    unittest.main()
