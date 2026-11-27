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
            "keelc": {"version": "keelc test", "target": RUN.KEEL_TARGET},
            "node": {"version": "v-test", "v8": "v8-test"},
            "rustc": {"version": "rustc test", "target": RUN.RUST_TARGET},
            "wasmtime": {"available": False, "status": "skipped"},
            "tinygo": {"available": False, "status": "skipped"},
        },
        "libkeel_rt_archive": "libkeel_rt_wasip2.a",
    }
    return {
        "schema_version": "1.0",
        "suite": "b11_wasm_runtime",
        "provenance": provenance,
        "workloads": {},
        "metrics": {
            "a_cold_start": [
                {
                    "profile": "keel-o3",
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
                    "profile": "keel-o3",
                    "iterations": 100,
                    "execution_ms": metric(0.5),
                    "iterations_per_second": metric(200_000.0),
                    "checksum": "-828574509080201277",
                }
            ],
            "c_math_kernel": [
                {
                    "profile": "keel-o3",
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
                "profiles": ["keel-o3", "js-v8"],
            },
            "workload_c": {
                "reference_profile": "keel-o3",
                "reference_value": 8772.838271527366,
                "tolerance_abs": 8.772838271527366e-6,
                "tolerance_relative": 1e-9,
                "max_abs_error": 0.0,
                "max_relative_error": 0.0,
                "bit_exact": True,
                "profiles": [{"profile": "keel-o3", "relative_error": 0.0}],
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
        self.assertIsNone(args.keelc)
        self.assertIsNone(args.out_dir)

    def test_explicit_flags(self):
        args = RUN.parse_args(
            [
                "--keelc",
                "/tmp/keelc",
                "--rounds",
                "5",
                "--smoke",
                "--verify-sync",
                "--out-dir",
                "/tmp/b11-out",
            ]
        )
        self.assertEqual(args.keelc, Path("/tmp/keelc"))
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

    def test_verify_sync_rejects_single_timing_cell_edit(self):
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

    def test_verify_sync_requires_both_reports(self):
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaises(ValueError):
                RUN.verify_sync(Path(temporary))


class RuntimeArchiveTest(unittest.TestCase):
    def test_prefers_adjacent_wasip2_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            compiler_dir = Path(temporary) / "build"
            compiler_dir.mkdir()
            keelc = compiler_dir / "keelc"
            keelc.touch()
            adjacent = compiler_dir / "libkeel_rt_wasip2.a"
            adjacent.touch()
            (compiler_dir.parent / "lib").mkdir()
            (compiler_dir.parent / "lib" / "libkeel_rt_wasip2.a").touch()
            self.assertEqual(RUN.wasm_runtime_archive(keelc), adjacent.resolve())

    def test_finds_packaged_lib_wasip2_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary) / "package"
            compiler_dir = package / "bin"
            compiler_dir.mkdir(parents=True)
            keelc = compiler_dir / "keelc"
            keelc.touch()
            packaged = package / "lib" / "libkeel_rt_wasip2.a"
            packaged.parent.mkdir()
            packaged.touch()
            self.assertEqual(RUN.wasm_runtime_archive(keelc), packaged.resolve())

    def test_falls_back_to_native_runtime_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            compiler_dir = Path(temporary) / "build"
            compiler_dir.mkdir()
            keelc = compiler_dir / "keelc"
            keelc.touch()
            adjacent = compiler_dir / "libkeel_rt.a"
            adjacent.touch()
            self.assertEqual(RUN.wasm_runtime_archive(keelc), adjacent.resolve())

    def test_ignores_unrelated_math_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            compiler_dir = Path(temporary) / "build"
            compiler_dir.mkdir()
            keelc = compiler_dir / "keelc"
            keelc.touch()
            (compiler_dir / "libkeel_rt_math_wasm32.a").touch()
            with self.assertRaises(FileNotFoundError):
                RUN.wasm_runtime_archive(keelc)


class ParityTest(unittest.TestCase):
    def test_exact_checksum_and_tolerant_math(self):
        b_rows = [
            {"profile": "keel-o3", "checksum": "-7"},
            {"profile": "rust-o3", "checksum": "-7"},
            {"profile": "js-v8", "checksum": "-7"},
        ]
        c_rows = [
            {"profile": "keel-o3", "value": 1.0},
            {"profile": "rust-o3", "value": 1.0},
            {"profile": "js-v8", "value": 1.0 + 5e-10},
        ]
        result = RUN.verify_parity(b_rows, c_rows)
        self.assertTrue(result["workload_b"]["exact_parity"])
        self.assertFalse(result["workload_c"]["bit_exact"])
        self.assertAlmostEqual(result["workload_c"]["max_relative_error"], 5e-10)

    def test_checksum_mismatch_fails(self):
        b_rows = [
            {"profile": "keel-o3", "checksum": "-7"},
            {"profile": "rust-o3", "checksum": "-8"},
        ]
        c_rows = [{"profile": "keel-o3", "value": 1.0}]
        with self.assertRaises(ValueError):
            RUN.verify_parity(b_rows, c_rows)

    def test_math_outside_tolerance_fails(self):
        b_rows = [{"profile": "keel-o3", "checksum": "-7"}]
        c_rows = [
            {"profile": "keel-o3", "value": 1.0},
            {"profile": "js-v8", "value": 1.0 + 2e-9},
        ]
        with self.assertRaises(ValueError):
            RUN.verify_parity(b_rows, c_rows)


if __name__ == "__main__":
    unittest.main()
