import importlib.util
import io
import json
from pathlib import Path
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

SUITE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("b13_compiler_lsp_run", SUITE / "run.py")
RUN = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(RUN)


def metric(value):
    return {"median": value, "min": value, "max": value, "rounds": [value]}


def sample_report():
    phases = {phase: metric(index + 1) for index, phase in enumerate(RUN.REPORTED_PHASES)}
    provenance = {
        "git_head_sha": "1" * 40,
        "git_dirty": False,
        "keelc_sha256": "2" * 64,
        "libkeel_rt_sha256": "3" * 64,
        "platform": "test-platform",
        "cpu": "Test CPU",
        "logical_cpus": 8,
        "memory_bytes": 16 * 1024**3,
        "rounds": 1,
        "warmup": 0,
        "smoke": True,
        "timestamp_utc": "2026-01-01T00:00:00.000000+00:00",
        "toolchains": {
            "keelc": {
                "path": "/tmp/keelc",
                "sha256": "2" * 64,
                "version": "keelc test",
            },
            "libkeel_rt": {"path": "/tmp/libkeel_rt.a", "sha256": "3" * 64},
            "node": {"path": "/tmp/node", "version": "v-test"},
            "python": {"version": "3-test", "executable": "/tmp/python"},
            "time": {"path": "/usr/bin/time", "exists": True},
        },
    }
    return {
        "schema_version": "1.0",
        "suite": RUN.SUITE_NAME,
        "provenance": provenance,
        "workloads": {
            "a_self_hosted_compile": {
                "description": "test",
                "full_entry": "stage1/keelc_s1.keel",
                "smoke_entry": "stage1/tests/struct_handle_mutation.keel",
            },
            "b_workspace_queries": {
                "description": "test",
                "packages": 30,
                "workspace_files": 31,
                "workspace_sloc": 1000,
                "target_file": "src/main.keel",
                "definition_file": "src/pkg29/pkg29.keel",
                "target_prefix": "p29",
                "lsp_iterations": 10,
                "lsp_sessions": 1,
                "lsp_warmup_sessions": 0,
                "workspace_symbol_count": 100,
                "lsp_assertions": {
                    "clean_shutdown": True,
                    "completion_non_empty_with_members": True,
                    "definition_exact_declaration": True,
                    "diagnostics_empty": True,
                    "hover_non_empty": True,
                    "initialize_capabilities": True,
                    "workspace_symbol_non_empty": True,
                },
            },
        },
        "metrics": {
            "a_self_hosted_compile": [
                {
                    "profile": "release-self-link",
                    "source": "stage1/tests/struct_handle_mutation.keel",
                    "smoke_source": True,
                    "stage1_sloc": 36097,
                    "stage1_file_count": 51,
                    "compiled_sloc": 40,
                    "compile_wall_ms": metric(50.0),
                    "throughput_loc_per_sec": metric(800.0),
                    "peak_rss_bytes": metric(80 * 1024**2),
                    "phases_us": phases,
                    "artifacts": {
                        "kir_bytes": 100,
                        "kir_sha256": "a" * 64,
                        "object_bytes": 200,
                        "object_sha256": "b" * 64,
                        "binary_bytes": 300,
                        "binary_sha256": "c" * 64,
                    },
                    "deterministic_artifacts": True,
                }
            ],
            "b_lsp_latency": [
                {
                    "profile": "persistent-stdio",
                    "query": "completion",
                    "samples": 10,
                    "latency_ms": metric(1.0),
                    "p50_ms": 1.0,
                    "p95_ms": 1.2,
                    "p99_ms": 1.3,
                }
            ],
            "b_agent_query": [
                {
                    "profile": "cli",
                    "query": "check --json",
                    "wall_ms": metric(40.0),
                    "json_bytes": metric(151),
                    "json_sha256": "d" * 64,
                    "deterministic_json": True,
                }
            ],
        },
        "verification": {
            "stage1": {
                "stage1_sloc": 36097,
                "stage1_file_count": 51,
                "compiled_sloc": 40,
                "smoke_source": True,
                "artifact_checksums_deterministic": True,
            },
            "lsp_assertions": {
                "clean_shutdown": True,
                "completion_non_empty_with_members": True,
                "definition_exact_declaration": True,
                "diagnostics_empty": True,
                "hover_non_empty": True,
                "initialize_capabilities": True,
                "workspace_symbol_non_empty": True,
            },
            "agent_query_json_deterministic": True,
        },
    }


class CLITest(unittest.TestCase):
    def test_defaults(self):
        args = RUN.parse_args([])
        self.assertIsNone(args.keelc)
        self.assertEqual(args.packages, 500)
        self.assertEqual(args.rounds, 3)
        self.assertFalse(args.smoke)
        self.assertFalse(args.verify_sync)
        self.assertIsNone(args.out_dir)

    def test_explicit_flags(self):
        args = RUN.parse_args(
            [
                "--keelc",
                "/tmp/keelc",
                "--packages",
                "500",
                "--rounds",
                "5",
                "--smoke",
                "--verify-sync",
                "--out-dir",
                "/tmp/b13-out",
            ]
        )
        self.assertEqual(args.keelc, Path("/tmp/keelc"))
        self.assertEqual(args.packages, 500)
        self.assertEqual(args.rounds, 5)
        self.assertTrue(args.smoke)
        self.assertTrue(args.verify_sync)
        self.assertEqual(args.out_dir, Path("/tmp/b13-out"))

    def test_invalid_rounds_and_packages(self):
        for argv in (["--rounds", "0"], ["--rounds", "nope"], ["--packages", "1"]):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    RUN.parse_args(argv)

    def test_smoke_constants(self):
        self.assertEqual(RUN.FULL_PACKAGES, 500)
        self.assertEqual(RUN.SMOKE_PACKAGES, 30)
        self.assertGreater(RUN.FULL_LSP_ITERATIONS, RUN.SMOKE_LSP_ITERATIONS)

    def test_verify_sync_cli(self):
        report = sample_report()
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            RUN.publish(report, directory)
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(
                    RUN.main(["--verify-sync", "--out-dir", str(directory)]),
                    0,
                )
            self.assertIn("reports are in sync", output.getvalue())


class WorkloadGenerationTest(unittest.TestCase):
    def test_dependencies_keep_layered_diamond_edges(self):
        self.assertEqual(RUN.dependencies(0), [])
        self.assertEqual(RUN.dependencies(1), [0])
        self.assertEqual(RUN.dependencies(10), [4, 8])
        self.assertEqual(RUN.dependencies(35), [17, 32, 33])

    def test_workspace_is_deterministic_and_complete(self):
        with tempfile.TemporaryDirectory() as temporary:
            first = Path(temporary) / "first"
            second = Path(temporary) / "second"
            files_a, main_a = RUN.write_workspace(first, 7)
            files_b, main_b = RUN.write_workspace(second, 7)
            self.assertEqual(len(files_a), 7)
            self.assertEqual(len(files_b), 7)
            self.assertEqual(main_a.read_text(), main_b.read_text())
            for left, right in zip(files_a, files_b):
                self.assertEqual(left.name, right.name)
                self.assertEqual(left.read_text(), right.read_text())
            main = main_a.read_text()
            self.assertIn("let lsp_state = p06_make(seed)", main)
            self.assertIn("let total = lsp_state.total", main)
            self.assertIn("let doubled = p06_value(total)", main)
            self.assertIn("import pkg06", main)
            self.assertEqual(
                (first / "keel.mod").read_text(),
                (second / "keel.mod").read_text(),
            )

    def test_exact_stage1_sloc_definition(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "sample.keel"
            path.write_text(
                "// comment\n"
                "\n"
                "pub fn value() -> i64 {\n"
                "  // indented comment\n"
                "  return 1\n"
                "}\n",
                encoding="utf-8",
            )
            self.assertEqual(RUN.source_sloc([path]), 3)
        self.assertEqual(
            RUN.source_sloc(sorted((RUN.ROOT / "stage1").rglob("*.keel"))),
            36097,
        )


class ParsingTest(unittest.TestCase):
    def test_peak_rss(self):
        stderr = " 0.05 real\n         83148800  maximum resident set size\n"
        self.assertEqual(RUN.parse_peak_rss(stderr), 83148800)

    def test_timings_locate_json_after_diagnostics(self):
        timings = {phase: index for index, phase in enumerate(RUN.PHASES)}
        stdout = (
            '{"file":"main.keel","error_count":0,"diagnostics":[]}\n'
            + json.dumps(timings)
            + "\n"
        )
        self.assertEqual(RUN.parse_timings(stdout), timings)

    def test_missing_timings_fail(self):
        with self.assertRaises(ValueError):
            RUN.parse_timings("not json\n")

    def test_agent_validators(self):
        RUN.validate_check_json({"error_count": 0, "diagnostics": []})
        RUN.validate_sema_json({"schema_version": 1, "diagnostics": [], "symbols": [{}]})
        with self.assertRaises(ValueError):
            RUN.validate_check_json({"error_count": 1, "diagnostics": []})
        with self.assertRaises(ValueError):
            RUN.validate_sema_json({"schema_version": 1, "diagnostics": [], "symbols": []})

    def test_lsp_metric_rows(self):
        samples = [1.0, 2.0, 3.0]
        result = {
            "sessions": 1,
            "metrics": {
                name: {
                    "samples_ms": samples,
                    "p50_ms": 2.0,
                    "p95_ms": 3.0,
                    "p99_ms": 3.0,
                }
                for name in (
                    "initialize",
                    "workspace_symbol",
                    "startup",
                    "did_open_diagnostics",
                    "completion",
                    "definition",
                    "hover",
                )
            },
        }
        rows = RUN.lsp_metric_rows(result)
        self.assertEqual(len(rows), 7)
        self.assertEqual(rows[0]["query"], "initialize")
        self.assertEqual(rows[-1]["latency_ms"]["median"], 2.0)


class ProvenanceTest(unittest.TestCase):
    def test_render_embeds_exact_provenance_and_digest(self):
        report = sample_report()
        digest = "a" * 64
        markdown = RUN.render_markdown(report, digest)
        self.assertIn(
            "# B13 · Self-hosted compiler throughput and workspace LSP latency",
            markdown,
        )
        match = re.search(RUN.PROVENANCE_TRAILER, markdown, re.M | re.S)
        self.assertIsNotNone(match)
        self.assertEqual(json.loads(match.group(1)), report["provenance"])
        self.assertEqual(match.group(2), digest)

    def test_publish_is_atomic_and_verifies(self):
        report = sample_report()
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            json_path, markdown_path = RUN.publish(report, directory)
            self.assertTrue(json_path.is_file())
            self.assertTrue(markdown_path.is_file())
            self.assertEqual(
                json.loads(json_path.read_text(encoding="utf-8"))["suite"],
                RUN.SUITE_NAME,
            )
            RUN.verify_sync(directory)
            self.assertEqual(
                [path.name for path in directory.iterdir() if path.name.startswith(".")],
                [],
            )

    def test_verify_sync_rejects_tampering(self):
        report = sample_report()
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            _, markdown_path = RUN.publish(report, directory)
            markdown_path.write_text(
                markdown_path.read_text(encoding="utf-8") + "\nextra\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                RUN.verify_sync(directory)

    def test_verify_sync_rejects_provenance_change(self):
        report = sample_report()
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            json_path, _ = RUN.publish(report, directory)
            changed = json.loads(json_path.read_text(encoding="utf-8"))
            changed["provenance"]["cpu"] = "Different CPU"
            json_path.write_text(
                json.dumps(changed, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                RUN.verify_sync(directory)

    def test_verify_sync_requires_both_reports(self):
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaises(ValueError):
                RUN.verify_sync(Path(temporary))


if __name__ == "__main__":
    unittest.main()
