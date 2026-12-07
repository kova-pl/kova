#!/usr/bin/env python3
"""Regression & oracle test suite for KOV-1160 (MVS-E02 Real Dual-Model Blind Annotation via Codex CLI)."""

from __future__ import annotations

import json
import unittest

from research.mvs_e02_decision_scale.run_e02_decision_scale_experiment import (
    MODULE_DIR,
    REAL_RATINGS_PATH,
    SCHEMA_PATH,
    run_experiment,
)


class TestKov1160MvsE02DecisionScale(unittest.TestCase):
    def test_real_codex_dual_model_ratings(self) -> None:
        self.assertTrue(SCHEMA_PATH.exists())
        self.assertTrue(REAL_RATINGS_PATH.exists())
        raw = json.loads(REAL_RATINGS_PATH.read_text())
        self.assertEqual(raw["deepseek"]["model"], "auto/deepseek-v4.1-flash")
        self.assertEqual(raw["luna"]["model"], "group/gpt-6-luna")
        self.assertTrue(raw["deepseek"]["thread_id"].startswith("01a24ff8-"))
        self.assertTrue(raw["luna"]["thread_id"].startswith("01a24ff8-"))

        summary = run_experiment()
        self.assertEqual(summary["issue_id"], "KOV-1160")
        self.assertEqual(summary["total_annotated_slices"], 24)
        self.assertEqual(summary["blind_tier_agreement_rate"], 1.0)
        self.assertEqual(summary["tier_cohens_kappa"], 1.0)
        self.assertAlmostEqual(summary["blind_context_span_agreement_rate"], 0.8333, places=3)
        self.assertEqual(len(summary["context_span_boundary_disagreements"]), 4)
        self.assertTrue(summary["all_negatives_rejected"])
        self.assertTrue((MODULE_DIR / "decision_scale_contract.kova").exists())


if __name__ == "__main__":
    unittest.main()
