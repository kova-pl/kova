#!/usr/bin/env python3
"""Regression & oracle test suite for KOV-1166 (MVS-E08 Local Decidability & Non-Local Propagation)."""

from __future__ import annotations

import json
import unittest

from research.mvs_e08_locality_propagation.run_e08_locality_propagation_experiment import (
    MODULE_DIR,
    TRAJECTORIES_PATH,
    run_experiment,
)


class TestKov1166MvsE08LocalityPropagation(unittest.TestCase):
    def test_real_codex_e08_trajectories(self) -> None:
        self.assertTrue(TRAJECTORIES_PATH.exists())
        records = json.loads(TRAJECTORIES_PATH.read_text())
        self.assertEqual(len(records), 18)
        for r in records:
            self.assertTrue(r["rounds"][0]["thread_id"].startswith("01a2"))

        summary = run_experiment()
        self.assertEqual(summary["issue_id"], "KOV-1166")
        cs = summary["condition_summaries"]

        ds_l1 = cs["auto/deepseek-v4.1-flash"]["L1_SIGNATURE_SUFFICIENT"]
        ds_l2 = cs["auto/deepseek-v4.1-flash"]["L2_CALLEE_BODY_INSPECTION"]
        ds_l3 = cs["auto/deepseek-v4.1-flash"]["L3_CROSS_CHAIN_PROPAGATION"]
        self.assertEqual(ds_l1["first_pass_rate"], 1.0)
        self.assertLess(ds_l1["mean_reasoning_tokens"], ds_l2["mean_reasoning_tokens"])
        self.assertLess(ds_l3["first_pass_rate"], ds_l1["first_pass_rate"])

        lu_l1 = cs["group/gpt-6-luna"]["L1_SIGNATURE_SUFFICIENT"]
        lu_l3 = cs["group/gpt-6-luna"]["L3_CROSS_CHAIN_PROPAGATION"]
        self.assertEqual(lu_l1["first_pass_rate"], 1.0)
        self.assertLess(lu_l3["eventual_pass_rate"], lu_l1["eventual_pass_rate"])
        self.assertTrue((MODULE_DIR / "locality_propagation_contract.kova").exists())


if __name__ == "__main__":
    unittest.main()
