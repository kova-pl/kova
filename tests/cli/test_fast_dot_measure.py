"""Smoke-test the measured dot-product report with the selected compiler."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


class FastDotMeasureTests(unittest.TestCase):
    def test_report(self):
        binary = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
        with tempfile.TemporaryDirectory(prefix="kov2040-measure-test-") as directory:
            report = Path(directory) / "report.json"
            result = subprocess.run(
                [sys.executable, "-B", str(ROOT / "scripts/measure_fast_dot.py"),
                 "--kova-bin", str(binary), "--json", str(report)],
                cwd=ROOT, capture_output=True, text=True, timeout=600,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            rows = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(len(rows), 28)
            self.assertEqual({row["length"] for row in rows}, {3, 4, 7, 64, 1024, 4096, 65536})
            for row in rows:
                self.assertEqual(len(row["samples_ns"]), 7)
                self.assertGreater(row["median_ns"], 0)
                self.assertEqual(row["grouped_reference_bits"], row["actual_bits"])


if __name__ == "__main__":
    unittest.main()
