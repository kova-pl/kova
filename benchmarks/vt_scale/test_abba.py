"""Unit tests for the VT-Next-4 paired ABBA harness."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True
import abba
import abba_report


class AbbaSkeletonTests(unittest.TestCase):
    def test_strict_abba_order(self):
        self.assertEqual(abba_report.block_order("ABBA"), ("A", "B", "B", "A"))
        with self.assertRaises(ValueError):
            abba_report.block_order("BAAB")

    def test_full_matrix_has_fifteen_configurations(self):
        specs = abba.matrix_specs("full")
        self.assertEqual(len(specs), 15)
        self.assertEqual(
            [spec.id for spec in specs],
            [
                "S1-100000",
                "S1-1000000",
                "S2-100000",
                "S2-1000000",
                "W1-1w",
                "W1-2w",
                "W1-4w",
                "W1-8w",
                "M1",
                "M2",
                "L1",
                "T1",
                "E1",
                "C1",
                "P1",
            ],
        )
        self.assertEqual(abba.default_blocks("full"), 10)
        self.assertEqual(abba.default_blocks("smoke"), 2)


if __name__ == "__main__":
    unittest.main()
