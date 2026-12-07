#!/usr/bin/env python3
"""Regression & oracle test suite for KOV-1162 (MVS-E04 Compiler Diagnostics & Autonomous Repair)."""

from __future__ import annotations

import json
import unittest

from research.mvs_e04_diagnostic_repair.run_e04_diagnostic_repair_experiment import (
    MODULE_DIR,
    TRAJECTORIES_PATH,
    run_experiment,
)


class TestKov1162MvsE04DiagnosticRepair(unittest.TestCase):
    def test_real_codex_e04_trajectories(self) -> None:
        self.assertTrue(TRAJECTORIES_PATH.exists())
        records = json.loads(TRAJECTORIES_PATH.read_text())
        self.assertEqual(len(records), 24)

        summary = run_experiment()
        self.assertEqual(summary["issue_id"], "KOV-1162")
        ds = summary["diagnostic_summaries"]["auto/deepseek-v4.1-flash"]
        lu = summary["diagnostic_summaries"]["group/gpt-6-luna"]

        self.assertEqual(ds["D1_TERSE_CODE_ONLY"]["eventual_fix_rate"], 0.0)
        self.assertEqual(ds["D2_STRUCTURED_FACTS_COUNTEREXAMPLE"]["first_attempt_fix_rate"], 1.0)
        self.assertEqual(ds["D3_VERIFIED_MINIMAL_REPAIR_HINT"]["first_attempt_fix_rate"], 1.0)
        self.assertLess(
            ds["D3_VERIFIED_MINIMAL_REPAIR_HINT"]["mean_reasoning_tokens"],
            ds["D2_STRUCTURED_FACTS_COUNTEREXAMPLE"]["mean_reasoning_tokens"],
        )

        self.assertEqual(lu["D1_TERSE_CODE_ONLY"]["eventual_fix_rate"], 0.0)
        self.assertEqual(lu["D2_STRUCTURED_FACTS_COUNTEREXAMPLE"]["eventual_fix_rate"], 1.0)
        self.assertEqual(lu["D3_VERIFIED_MINIMAL_REPAIR_HINT"]["first_attempt_fix_rate"], 1.0)
        self.assertTrue((MODULE_DIR / "diagnostic_repair_contract.kova").exists())


if __name__ == "__main__":
    unittest.main()
