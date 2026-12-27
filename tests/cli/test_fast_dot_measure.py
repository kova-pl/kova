"""Smoke-test the measured dot-product report with the selected compiler."""
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


def as_float(bits):
    return struct.unpack(">d", struct.pack(">Q", int(bits, 16)))[0]


class FastDotMeasureTests(unittest.TestCase):
    def test_report(self):
        binary = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
        with tempfile.TemporaryDirectory(prefix="kov2040-measure-test-") as directory:
            report = Path(directory) / "report.json"
            result = subprocess.run(
                [sys.executable, "-B", str(ROOT / "scripts/measure_fast_dot.py"),
                 "--kova-bin", str(binary), "--json", str(report)],
                cwd=ROOT, capture_output=True, text=True, timeout=300,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            rows = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(len(rows), 28)
            self.assertEqual({row["length"] for row in rows}, {3, 4, 7, 64, 1024, 4096, 65536})
            for row in rows:
                self.assertEqual(len(row["samples_ns"]), 7)
                self.assertGreater(row["median_ns"], 0)
                self.assertEqual(row["absolute_error"], 0.0)
                if row["implementation"] == "grouped":
                    self.assertEqual(as_float(row["actual_bits"]), as_float(row["grouped_reference_bits"]))
                else:
                    self.assertEqual(as_float(row["actual_bits"]), row["sequential_reference"])
            cancellation = [row for row in rows if row["dataset"] == "cancellation" and row["length"] == 4]
            self.assertEqual(
                [(row["implementation"], row["actual_bits"]) for row in cancellation],
                [("grouped", "c018000000000000"), ("sequential", "c014400000000000")],
                cancellation,
            )
            grouped = next(row for row in cancellation if row["implementation"] == "grouped")
            sequential = next(row for row in cancellation if row["implementation"] == "sequential")
            self.assertEqual(as_float(grouped["actual_bits"]), -6.0)
            self.assertEqual(as_float(grouped["actual_bits"]), as_float(grouped["grouped_reference_bits"]))
            self.assertEqual(as_float(sequential["actual_bits"]), -5.0625)
            self.assertEqual(as_float(sequential["actual_bits"]), sequential["sequential_reference"])
            self.assertNotEqual(grouped["actual_bits"], sequential["actual_bits"])
            self.assertEqual(grouped["absolute_error"], 0.0)
            self.assertEqual(sequential["absolute_error"], 0.0)


if __name__ == "__main__":
    unittest.main()
