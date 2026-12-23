import importlib.util
import unittest
from pathlib import Path
from unittest import mock


SUITE = Path(__file__).resolve().parent


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RUN = load_module("b11_freestanding_run", SUITE / "run_freestanding.py")
RATCHET = load_module("b11_size_ratchet", SUITE / "size_ratchet.py")


class FreestandingRunnerTest(unittest.TestCase):
    def test_abba_measurement_reports_inconclusive_below_six_pairs(self):
        with mock.patch.object(RUN, "wasm_result", return_value=("digest", 1.0, [])):
            report = RUN.measure(
                {"kova": Path("kova.wasm"), "rust": Path("rust.wasm")},
                5,
                1,
            )

        self.assertEqual(report["discipline"]["status"], "Inconclusive")
        self.assertEqual(
            report["schedule"],
            ["kova", "rust", "rust", "kova", "kova", "rust", "rust", "kova", "kova", "rust"],
        )

    def test_abba_measurement_rejects_kova_rust_digest_mismatch(self):
        with mock.patch.object(RUN, "wasm_result",
                               side_effect=lambda path, *_: (
                                   "kova-digest" if path.name.startswith("kova") else "rust-digest",
                                   1.0,
                                   [],
                               )):
            with self.assertRaisesRegex(ValueError, "digests differ"):
                RUN.measure(
                    {"kova": Path("kova.wasm"), "rust": Path("rust.wasm")},
                    1,
                    1,
                )

    def test_size_ratchet_accepts_target_window(self):
        report = {
            "size_ratchet": [
                {"family": "kova", "gzip_bytes": 8362},
                {"family": "rust", "gzip_bytes": 7026},
            ]
        }
        self.assertEqual(RATCHET.check_sizes(report), [])

    def test_size_ratchet_rejects_below_sanity_floor(self):
        report = {
            "size_ratchet": [
                {"family": "kova", "gzip_bytes": 1},
                {"family": "rust", "gzip_bytes": 7026},
            ]
        }
        self.assertEqual(
            RATCHET.check_sizes(report),
            ["kova: gzip size 1 outside [256, 16384]"],
        )

    def test_size_ratchet_rejects_above_upper_bound(self):
        report = {
            "size_ratchet": [
                {"family": "kova", "gzip_bytes": 16385},
                {"family": "rust", "gzip_bytes": 7026},
            ]
        }
        self.assertEqual(
            RATCHET.check_sizes(report),
            ["kova: gzip size 16385 outside [256, 16384]"],
        )

    def test_size_ratchet_rejects_missing_size_ratchet(self):
        diagnostics = RATCHET.check_sizes({})
        self.assertEqual(
            diagnostics,
            ["kova: missing size ratchet row", "rust: missing size ratchet row"],
        )

    def test_size_ratchet_rejects_empty_size_ratchet(self):
        diagnostics = RATCHET.check_sizes({"size_ratchet": []})
        self.assertEqual(
            diagnostics,
            ["kova: missing size ratchet row", "rust: missing size ratchet row"],
        )

    def test_size_ratchet_rejects_missing_family(self):
        diagnostics = RATCHET.check_sizes(
            {"size_ratchet": [{"family": "kova", "gzip_bytes": 80 * 1024}]}
        )
        self.assertEqual(diagnostics, ["rust: missing size ratchet row"])

    def test_size_ratchet_rejects_duplicate_family(self):
        report = {
            "size_ratchet": [
                {"family": "kova", "gzip_bytes": 80 * 1024},
                {"family": "kova", "gzip_bytes": 81 * 1024},
                {"family": "rust", "gzip_bytes": 60 * 1024},
            ]
        }
        self.assertEqual(
            RATCHET.check_sizes(report),
            ["kova: duplicate size ratchet row"],
        )


if __name__ == "__main__":
    unittest.main()
