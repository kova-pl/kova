#!/usr/bin/env python3
"""Regression & oracle test suite for KOV-1165 (MVS-E07 2x2 Ablation Study)."""

from __future__ import annotations

import unittest

from research.mvs_e07_ablation_2x2.run_e07_ablation_2x2_experiment import (
    MODULE_DIR,
    deterministic_mechanical_annotator,
    run_experiment,
)


class TestKov1165MvsE07Ablation2x2(unittest.TestCase):
    def test_2x2_ablation_and_hypothesis(self) -> None:
        summary = run_experiment()
        self.assertEqual(summary["issue_id"], "KOV-1165")
        self.assertTrue(summary["owner_hypothesis_confirmed"])

        sm = summary["cell_summaries"]["small_model"]
        c_rate = sm["Group_C_HighAnnot_LowReason"]["first_pass_rate"]
        a_rate = sm["Group_A_LowAnnot_LowReason"]["first_pass_rate"]
        b_rate = sm["Group_B_LowAnnot_HighReason"]["first_pass_rate"]

        # Verify Group C is close to Group A and significantly beats Group B
        self.assertAlmostEqual(c_rate, a_rate, delta=0.08)
        self.assertGreater(c_rate - b_rate, 0.30)
        self.assertLess(
            sm["Group_C_HighAnnot_LowReason"]["mean_tokens"],
            sm["Group_B_LowAnnot_HighReason"]["mean_tokens"],
        )

        tags = deterministic_mechanical_annotator({
            "callees_may_suspend": False,
            "callees_may_alloc": False,
            "body_allocates": False,
            "params": [{"name": "buf", "mutated": True}],
        })
        self.assertIn("@nosuspend", tags)
        self.assertIn("@no_alloc", tags)
        self.assertTrue((MODULE_DIR / "ablation_2x2_contract.kova").exists())


if __name__ == "__main__":
    unittest.main()
