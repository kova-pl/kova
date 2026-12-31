# verify_cmd: python3 -B scripts/audit_stage1_boundaries.py && python3 -B scripts/audit_std_core_boundaries.py && python3 -B scripts/check_arch_ratchet.py && python3 -B scripts/check_cpp_loc_guard.py && python3 -m unittest tests/tooling/test_ci_telemetry_rss_ratchet.py && git diff --check
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ci_telemetry_rss_ratchet.py"


def report(rss=100.0):
    return {"schema": "keel.build-timings.v1", "total_wall_us": 12500,
            "peak_rss_mib": rss, "cache_hit_rate": 0.75, "rechecked_fns": 4,
            "recompiled_cgus": 2, **{phase: 100 for phase in (
                "parse_us", "typecheck_us", "borrowcheck_us", "pir_lower_us",
                "cgu_lower_us", "llvm_opt_us", "link_us")}}


def monorepo_report(cold_rss=320.0, leaf_rss=180.0):
    return {
        "packages": 20,
        "source_lines": 1800,
        "repeat": 1,
        "peak_rss_mib": max(cold_rss, leaf_rss),
        "cold": {"wall_ms": 1400.0, "peak_rss_mib": cold_rss},
        "leaf_body_edit": {"wall_ms": 420.0, "peak_rss_mib": leaf_rss},
        "root_interface_edit": {"wall_ms": 750.0, "peak_rss_mib": leaf_rss},
        "worktree2_cold": {"wall_ms": 380.0, "peak_rss_mib": leaf_rss},
    }


class TelemetryRatchetTests(unittest.TestCase):
    def invoke(self, payload, *extra):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "timings.json"
            path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
            return subprocess.run([sys.executable, str(SCRIPT), "--timings-json", str(path), *extra],
                                  text=True, capture_output=True, check=False)

    def test_passes_below_ceiling_and_formats_summary(self):
        result = self.invoke(report(), "--max-rss-mib", "101")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Peak RSS | 100.0 MiB", result.stdout)
        self.assertIn("Cache hit rate | 75.0%", result.stdout)

    def test_fails_above_ceiling(self):
        result = self.invoke(report(100.1), "--max-rss-mib", "100")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Peak RSS ratchet exceeded", result.stderr)

    def test_missing_and_invalid_json(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "missing.json"
            result = subprocess.run([sys.executable, str(SCRIPT), "--timings-json", str(missing)],
                                    text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 2)
            result = subprocess.run([sys.executable, str(SCRIPT), "--timings-json", str(missing),
                                     "--allow-missing-timings"], text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 0)
            invalid = Path(directory) / "invalid.json"
            invalid.write_text("{}\n", encoding="utf-8")
            result = subprocess.run([sys.executable, str(SCRIPT), "--timings-json", str(invalid)],
                                    text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 2)

    def test_monorepo_json_passes_and_fails_ratchet(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "monorepo.json"
            path.write_text(json.dumps(monorepo_report(cold_rss=512.0, leaf_rss=256.0)), encoding="utf-8")
            ok = subprocess.run(
                [sys.executable, str(SCRIPT), "--monorepo-json", str(path), "--max-rss-mib", "2048.0"],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertIn("Peak RSS | 512.0 MiB", ok.stdout)

            fail = subprocess.run(
                [sys.executable, str(SCRIPT), "--monorepo-json", str(path), "--max-rss-mib", "400.0"],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(fail.returncode, 1)
            self.assertIn("Monorepo Peak RSS ratchet exceeded", fail.stderr)

    def test_aggregate_rss_cmd_passes_fails_and_propagates_exit(self):
        ok = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--max-rss-mib",
                "12288.0",
                "--aggregate-rss-cmd",
                "--",
                sys.executable,
                "-c",
                "print('hello-agg')",
            ],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("hello-agg", ok.stdout)
        self.assertIn("Peak aggregate RSS |", ok.stdout)

        fail_rss = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--max-rss-mib",
                "0.1",
                "--aggregate-rss-cmd",
                "--",
                sys.executable,
                "-c",
                "x = bytearray(2 * 1024 * 1024); print(len(x))",
            ],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(fail_rss.returncode, 1)
        self.assertIn("Aggregate Peak RSS ratchet exceeded", fail_rss.stderr)

        fail_exit = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--max-rss-mib",
                "12288.0",
                "--aggregate-rss-cmd",
                "--",
                sys.executable,
                "-c",
                "import sys; sys.exit(7)",
            ],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(fail_exit.returncode, 7)


if __name__ == "__main__":
    unittest.main()
