#!/usr/bin/env python3
"""Regression & oracle test suite for KOV-1165 (MVS-E07 Real Codex CLI 2x2 Ablation Study)."""

from __future__ import annotations

import json
import unittest

from research.mvs_e07_ablation_2x2.run_e07_ablation_2x2_experiment import (
    MODULE_DIR,
    TRAJECTORIES_PATH,
    deterministic_mechanical_annotator,
    run_experiment,
)


class TestKov1165MvsE07Ablation2x2(unittest.TestCase):
    def test_real_codex_2x2_ablation_and_hypothesis(self) -> None:
        self.assertTrue(TRAJECTORIES_PATH.exists())
        records = json.loads(TRAJECTORIES_PATH.read_text())
        self.assertEqual(len(records), 32)
        for r in records:
            self.assertGreaterEqual(len(r["rounds"]), 1)
            self.assertTrue(r["rounds"][0]["thread_id"].startswith("01a24ff"))

        summary = run_experiment()
        self.assertEqual(summary["issue_id"], "KOV-1165")
        self.assertTrue(summary["owner_hypothesis_confirmed"])

        luna = summary["cell_summaries"]["group/gpt-6-luna"]
        self.assertEqual(luna["Group_C_HighAnnot_LowReason"]["first_pass_rate"], 1.0)
        self.assertEqual(luna["Group_A_LowAnnot_LowReason"]["first_pass_rate"], 1.0)
        self.assertEqual(luna["Group_B_LowAnnot_HighReason"]["first_pass_rate"], 0.5)
        self.assertEqual(luna["Group_D_HighAnnot_HighReason"]["first_pass_rate"], 0.0)

        ds = summary["cell_summaries"]["auto/deepseek-v4.1-flash"]
        self.assertEqual(ds["Group_C_HighAnnot_LowReason"]["first_pass_rate"], 1.0)
        self.assertLess(
            ds["Group_C_HighAnnot_LowReason"]["mean_reasoning_tokens"],
            ds["Group_B_LowAnnot_HighReason"]["mean_reasoning_tokens"] * 0.6,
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
