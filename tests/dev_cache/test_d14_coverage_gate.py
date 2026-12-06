#!/usr/bin/env python3
"""Automated Coverage Gate (`D1`–`D12` · `P-KOV-102`): Enforces Function, Line, and Branch Coverage Thresholds."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import keel_coverage_tool as kct  # noqa: E402


class TestD14CoverageThresholds(unittest.TestCase):
    def test_pure_kovar_dev_cache_coverage_meets_strict_thresholds(self) -> None:
        summary = kct.collect_coverage(verbose=True)
        totals = summary["totals"]

        # 100% of all 91 pure-Kovar functions across all 12 modules MUST be covered!
        self.assertEqual(
            totals["functions_hit"],
            totals["functions_total"],
            f"Uncovered functions remain: {summary['modules']}",
        )
        self.assertEqual(totals["functions_pct"], 100.0)

        # Enforce >= 98.5% executable line coverage and >= 93.0% decision-branch coverage
        self.assertGreaterEqual(totals["lines_pct"], 98.5, f"Line coverage too low: {totals['lines_pct']}%")
        self.assertGreaterEqual(totals["branches_pct"], 93.0, f"Branch coverage too low: {totals['branches_pct']}%")


if __name__ == "__main__":
    unittest.main()
