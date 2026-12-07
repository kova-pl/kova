#!/usr/bin/env python3
"""Regression & oracle test suite for KOV-1167 (MVS-E09 Semantic Orthogonality & Combinatorial Explosion)."""

from __future__ import annotations

import json
import unittest

from research.mvs_e09_semantic_orthogonality.run_e09_semantic_orthogonality_experiment import (
    MODULE_DIR,
    TRAJECTORIES_PATH,
    run_experiment,
)


class TestKov1167MvsE09SemanticOrthogonality(unittest.TestCase):
    def test_real_codex_e09_trajectories(self) -> None:
        self.assertTrue(TRAJECTORIES_PATH.exists())
        records = json.loads(TRAJECTORIES_PATH.read_text())
        self.assertEqual(len(records), 24)
        for r in records:
            self.assertTrue(r["rounds"][0]["thread_id"].startswith("01a2"))

        summary = run_experiment()
        self.assertEqual(summary["issue_id"], "KOV-1167")
        cs = summary["condition_summaries"]

        ds_p1 = cs["auto/deepseek-v4.1-flash"]["P1_CONVERGED_SINGLE_IDIOM"]
        ds_p2 = cs["auto/deepseek-v4.1-flash"]["P2_EXPLICIT_MODAL_ENTRY"]
        ds_p3 = cs["auto/deepseek-v4.1-flash"]["P3_COMBINATORIAL_OVERLAP_SURFACE"]
        self.assertEqual(ds_p1["first_pass_rate"], 1.0)
        self.assertEqual(ds_p2["first_pass_rate"], 1.0)
        self.assertGreater(ds_p3["mean_reasoning_tokens"], ds_p1["mean_reasoning_tokens"] * 4.5)

        lu_p1 = cs["group/gpt-6-luna"]["P1_CONVERGED_SINGLE_IDIOM"]
        lu_p2 = cs["group/gpt-6-luna"]["P2_EXPLICIT_MODAL_ENTRY"]
        lu_p3 = cs["group/gpt-6-luna"]["P3_COMBINATORIAL_OVERLAP_SURFACE"]
        self.assertEqual(lu_p1["first_pass_rate"], 1.0)
        self.assertEqual(lu_p2["first_pass_rate"], 1.0)
        self.assertEqual(lu_p3["first_pass_rate"], 0.75)
        self.assertTrue((MODULE_DIR / "semantic_orthogonality_contract.kova").exists())


if __name__ == "__main__":
    unittest.main()
