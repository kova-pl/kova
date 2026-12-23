import importlib.util
import io
import json
from pathlib import Path
import re
import tempfile
import unittest
from contextlib import redirect_stderr
from unittest import mock

SUITE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("b11_wasm_runtime_run", SUITE / "run.py")
RUN = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(RUN)


def metric(value):
    return {"median": value, "min": value, "max": value, "rounds": [value]}


def sample_report():
    provenance = {
        "git_head_sha": "1" * 40,
        "git_dirty": False,
        "kova_sha256": "2" * 64,
        "libkova_rt_sha256": "3" * 64,
        "platform": "test-platform",
        "cpu": "Test CPU",
        "logical_cpus": 8,
        "memory_bytes": 16 * 1024**3,
        "rounds": 1,
        "warmup": 0,
        "smoke": True,
        "timestamp_utc": "2026-01-01T00:00:00.000000+00:00",
        "toolchains": {
            "kova": {"version": "kova test", "target": RUN.KOVA_TARGET},
            "node": {"version": "v-test", "v8": "v8-test"},
            "rustc": {"version": "rustc test", "target": RUN.RUST_TARGET},
            "wasmtime": {"available": False, "status": "skipped"},
            "tinygo": {"available": False, "status": "skipped"},
        },
        "libkova_rt_archive": "libkova_rt_wasip2.a",
    }
    return {
        "schema_version": "1.0",
        "suite": "b11_wasm_runtime",
        "provenance": provenance,
        "workloads": {},
        "metrics": {
            "a_cold_start": [
                {
                    "profile": "kova-o3",
                    "artifact": "minimal",
                    "raw_bytes": 2220,
                    "gzip_bytes": 1194,
                    "cold_compile_ms": metric(0.25),
                    "cold_instantiate_ms": metric(0.05),
                    "cold_compile_instantiate_ms": metric(0.30),
                    "cold_total_ms": metric(0.40),
                    "subprocess_wall_ms": metric(40.0),
                }
            ],
            "b_crypto_automata": [
                {
                    "profile": "kova-o3",
                    "iterations": 100,
                    "execution_ms": metric(0.5),
                    "iterations_per_second": metric(200_000.0),
                    "checksum": "-828574509080201277",
                }
            ],
            "c_math_kernel": [
                {
                    "profile": "kova-o3",
                    "iterations": 20_000,
                    "execution_ms": metric(33.0),
                    "iterations_per_second": metric(600_000.0),
                    "value": 8772.838271527366,
                }
            ],
        },
        "verification": {
            "workload_b": {
                "checksum": "-828574509080201277",
                "exact_parity": True,
                "profiles": ["kova-o3", "js-v8"],
            },
            "workload_c": {
                "reference_profile": "kova-o3",
                "reference_value": 8772.838271527366,
                "tolerance_abs": 8.772838271527366e-6,
                "tolerance_relative": 1e-9,
                "max_abs_error": 0.0,
                "max_relative_error": 0.0,
                "bit_exact": True,
                "profiles": [{"profile": "kova-o3", "relative_error": 0.0}],
            },
        },
        "optional_engines": {
            "wasmtime": {"status": "skipped", "reason": "not found"},
            "tinygo": {"status": "skipped", "reason": "not found", "version": None},
        },
    }


class CLITest(unittest.TestCase):
    def test_defaults(self):
        args = RUN.parse_args([])
        self.assertEqual(args.rounds, 3)
        self.assertFalse(args.smoke)
        self.assertFalse(args.verify_sync)
        self.assertIsNone(args.kova)
        self.assertIsNone(args.out_dir)

    def test_explicit_flags(self):
        args = RUN.parse_args(
            [
                "--kova",
                "/tmp/kova",
                "--rounds",
                "5",
                "--smoke",
                "--verify-sync",
                "--out-dir",
                "/tmp/b11-out",
            ]
        )
        self.assertEqual(args.kova, Path("/tmp/kova"))
        self.assertEqual(args.rounds, 5)
        self.assertTrue(args.smoke)
        self.assertTrue(args.verify_sync)
        self.assertEqual(args.out_dir, Path("/tmp/b11-out"))

    def test_rounds_must_be_positive(self):
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                RUN.parse_args(["--rounds", "0"])
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                RUN.parse_args(["--rounds", "not-a-number"])

    def test_smoke_iterations_are_reduced(self):
        self.assertEqual(RUN.B_SMOKE_ITERATIONS * 20, RUN.B_FULL_ITERATIONS)
        self.assertEqual(RUN.C_FULL_ITERATIONS, 500_000)
        self.assertEqual(RUN.C_SMOKE_ITERATIONS, 20_000)


class ProvenanceTest(unittest.TestCase):
    def test_render_embeds_exact_provenance_and_digest(self):
        report = sample_report()
        digest = "a" * 64
        markdown = RUN.render_markdown(report, digest)
        self.assertEqual(RUN.render_markdown(report, digest), markdown)
        self.assertIn("# B11 · WASM runtime execution and cold instantiation", markdown)
        match = re.search(
            r"^## Provenance\n\n```json\n(.*?)\n```\n\nReport JSON SHA-256 `([0-9a-f]{64})`\n\Z",
            markdown,
            re.M | re.S,
        )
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
                "b11_wasm_runtime",
            )
            RUN.verify_sync(directory)
            self.assertEqual(
                [path.name for path in directory.iterdir() if path.name.startswith(".")],
                [],
            )

    def test_publish_rolls_back_json_and_cleans_staging_on_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            json_path, markdown_path = RUN.publish(sample_report(), directory)
            original_json = json_path.read_bytes()
            original_markdown = markdown_path.read_bytes()
            updated = sample_report()
            updated["provenance"]["timestamp_utc"] = "2026-01-02T00:00:00.000000+00:00"
            real_replace = RUN.os.replace

            def fail_markdown_replace(source, destination):
                if Path(destination).name == "results.md":
                    raise OSError("simulated markdown publish failure")
                return real_replace(source, destination)

            with mock.patch.object(RUN.os, "replace", side_effect=fail_markdown_replace):
                with self.assertRaises(OSError):
                    RUN.publish(updated, directory)

            self.assertEqual(json_path.read_bytes(), original_json)
            self.assertEqual(markdown_path.read_bytes(), original_markdown)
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

    def test_cli_verify_sync_rejects_single_timing_cell_edit(self):
        report = sample_report()
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            _, markdown_path = RUN.publish(report, directory)
            markdown = markdown_path.read_text(encoding="utf-8")
            self.assertIn("| 0.300 |", markdown)
            markdown_path.write_text(
                markdown.replace("| 0.300 |", "| 9.999 |", 1),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                RUN.verify_sync(directory)
            with self.assertRaises(ValueError):
                RUN.main(["--verify-sync", "--out-dir", str(directory)])

    def test_verify_sync_requires_both_reports(self):
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaises(ValueError):
                RUN.verify_sync(Path(temporary))


class RuntimeArchiveTest(unittest.TestCase):
    def test_prefers_adjacent_wasip2_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            compiler_dir = Path(temporary) / "build"
            compiler_dir.mkdir()
            kova = compiler_dir / "kova"
            kova.touch()
            adjacent = compiler_dir / "libkova_rt_wasip2.a"
            adjacent.touch()
            (compiler_dir.parent / "lib").mkdir()
            (compiler_dir.parent / "lib" / "libkova_rt_wasip2.a").touch()
            self.assertEqual(RUN.wasm_runtime_archive(kova), adjacent.resolve())

    def test_finds_packaged_lib_wasip2_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary) / "package"
            compiler_dir = package / "bin"
            compiler_dir.mkdir(parents=True)
            kova = compiler_dir / "kova"
            kova.touch()
            packaged = package / "lib" / "libkova_rt_wasip2.a"
            packaged.parent.mkdir()
            packaged.touch()
            self.assertEqual(RUN.wasm_runtime_archive(kova), packaged.resolve())

    def test_prefers_target_directory_like_the_linker(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary)
            kova = package / "bin" / "kova"
            kova.parent.mkdir()
            kova.touch()
            archive = package / "lib" / "wasm32" / "libkova_rt_wasip2.a"
            archive.parent.mkdir(parents=True)
            archive.touch()
            (kova.parent / archive.name).touch()
            self.assertEqual(RUN.wasm_runtime_archive(kova), archive.resolve())

    def test_falls_back_to_native_runtime_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            compiler_dir = Path(temporary) / "build"
            compiler_dir.mkdir()
            kova = compiler_dir / "kova"
            kova.touch()
            adjacent = compiler_dir / "libkeel_rt.a"
            adjacent.touch()
            self.assertEqual(RUN.wasm_runtime_archive(kova), adjacent.resolve())

    def test_ignores_unrelated_math_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            compiler_dir = Path(temporary) / "build"
            compiler_dir.mkdir()
            kova = compiler_dir / "kova"
            kova.touch()
            (compiler_dir / "libkova_rt_math_wasm32.a").touch()
            with self.assertRaises(FileNotFoundError):
                RUN.wasm_runtime_archive(kova)


class FairnessTest(unittest.TestCase):
    def test_node_environment_strips_coverage_and_compile_cache(self):
        with mock.patch.dict(
            RUN.os.environ,
            {
                "NODE_V8_COVERAGE": "/tmp/coverage",
                "NODE_COMPILE_CACHE": "/tmp/compile-cache",
                "B11_ENV_SENTINEL": "kept",
            },
        ):
            environment = RUN.node_environment()
        self.assertNotIn("NODE_V8_COVERAGE", environment)
        self.assertNotIn("NODE_COMPILE_CACHE", environment)
        self.assertEqual(environment["B11_ENV_SENTINEL"], "kept")

    def test_cold_wall_timer_stops_before_json_parsing(self):
        events = []
        output = json.dumps(
            {
                "read_ms": 1.0,
                "compile_ms": 2.0,
                "instantiate_ms": 3.0,
                "total_ms": 6.0,
                "imports": [],
            }
        )
        parsed = {
            "read_ms": 1.0,
            "compile_ms": 2.0,
            "instantiate_ms": 3.0,
            "total_ms": 6.0,
            "imports": [],
        }

        def capture(*args, **kwargs):
            events.append("capture")
            return output

        def parse(*args, **kwargs):
            events.append("parse")
            return parsed

        def clock():
            events.append("clock")
            return 10.0 if events.count("clock") == 1 else 10.1

        with (
            mock.patch.object(RUN, "run_capture", side_effect=capture),
            mock.patch.object(RUN, "parse_json_output", side_effect=parse),
            mock.patch.object(RUN.time, "perf_counter", side_effect=clock),
        ):
            sample = RUN.cold_host_sample(Path("module.wasm"), False)

        self.assertEqual(events, ["clock", "capture", "clock", "parse"])
        self.assertAlmostEqual(sample["subprocess_wall_ms"], 100.0)

    def test_native_js_checksums_match_pre_fairness_values(self):
        expected = {
            RUN.B_SMOKE_ITERATIONS: "-828574509080201277",
            RUN.B_FULL_ITERATIONS: "-6577638704715604351",
        }
        for iterations, checksum in expected.items():
            with self.subTest(iterations=iterations):
                result = RUN.run_json(
                    [
                        "node",
                        str(RUN.HOST),
                        "--mode",
                        "native-run",
                        "--module",
                        str(RUN.JS_COMPUTE),
                        "--workload",
                        "b",
                        "--iterations",
                        str(iterations),
                        "--rounds",
                        "1",
                        "--warmup",
                        "0",
                    ],
                    env=RUN.node_environment(),
                    timeout=60,
                )
                self.assertEqual(result["samples"][0]["value"], checksum)

    def test_wasmtime_requires_matching_single_checksum(self):
        toolchains = {"wasmtime": {"available": True, "path": "/usr/bin/wasmtime"}}
        artifacts = {
            "kova-o3": {"compute": Path("kova.wasm")},
            "rust-o3": {"compute": Path("rust.wasm")},
        }
        with mock.patch.object(RUN, "run_capture", return_value="-7\n"):
            result = RUN.wasmtime_checks(toolchains, artifacts, 100, "-7")
        self.assertEqual([check["status"] for check in result["checks"]], ["ok", "ok"])

        for output in ("-8\n", "checksum: -7\n", ""):
            with self.subTest(output=output):
                with mock.patch.object(RUN, "run_capture", return_value=output):
                    with self.assertRaises(ValueError):
                        RUN.wasmtime_checks(toolchains, artifacts, 100, "-7")


class ParityTest(unittest.TestCase):
    def test_exact_checksum_and_tolerant_math(self):
        b_rows = [
            {"profile": "kova-o3", "checksum": "-7"},
            {"profile": "rust-o3", "checksum": "-7"},
            {"profile": "js-v8", "checksum": "-7"},
        ]
        c_rows = [
            {"profile": "kova-o3", "value": 1.0},
            {"profile": "rust-o3", "value": 1.0},
            {"profile": "js-v8", "value": 1.0 + 5e-10},
        ]
        result = RUN.verify_parity(b_rows, c_rows)
        self.assertTrue(result["workload_b"]["exact_parity"])
        self.assertFalse(result["workload_c"]["bit_exact"])
        self.assertAlmostEqual(result["workload_c"]["max_relative_error"], 5e-10)

    def test_checksum_mismatch_fails(self):
        b_rows = [
            {"profile": "kova-o3", "checksum": "-7"},
            {"profile": "rust-o3", "checksum": "-8"},
        ]
        c_rows = [{"profile": "kova-o3", "value": 1.0}]
        with self.assertRaises(ValueError):
            RUN.verify_parity(b_rows, c_rows)

    def test_math_outside_tolerance_fails(self):
        b_rows = [{"profile": "kova-o3", "checksum": "-7"}]
        c_rows = [
            {"profile": "kova-o3", "value": 1.0},
            {"profile": "js-v8", "value": 1.0 + 2e-9},
        ]
        with self.assertRaises(ValueError):
            RUN.verify_parity(b_rows, c_rows)


if __name__ == "__main__":
    unittest.main()
