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


if __name__ == "__main__":
    unittest.main()
