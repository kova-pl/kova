#!/usr/bin/env python3
"""Unit & Lean 4.14.0 kernel verification suite for FV3-02 (KOV-907)."""

from __future__ import annotations

import unittest

from tools.fv_verify.prophecy_view_prover import verify_prophecy_reborrow_and_view


class TestFv3ProphecyView(unittest.TestCase):
    def test_prophecy_reborrow_vec_view_and_frozen_island_kernel_checked(self) -> None:
        res = verify_prophecy_reborrow_and_view(scenario="valid")
        self.assertTrue(res["accepted"], res)
        self.assertEqual(res["evidence_kind"], "kernel_checked")

    def test_prophecy_and_view_negative_scenarios_refuted(self) -> None:
        r1 = verify_prophecy_reborrow_and_view(scenario="wrong_branch_reborrow_alias")
        self.assertFalse(r1["accepted"])
        self.assertFalse(r1["counterexample"]["pick_a"])

        r2 = verify_prophecy_reborrow_and_view(scenario="forgot_unselected_prophecy_frame")
        self.assertFalse(r2["accepted"])

        r3 = verify_prophecy_reborrow_and_view(scenario="unchecked_push_past_capacity")
        self.assertFalse(r3["accepted"])
        self.assertGreaterEqual(r3["counterexample"]["v_len"], r3["counterexample"]["v_cap"])


if __name__ == "__main__":
    unittest.main()
