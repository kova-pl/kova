#!/usr/bin/env python3
"""Unit & Lean 4.14.0 kernel verification suite for FV2-04 (KOV-893): `rt.coro`."""

from __future__ import annotations

import unittest

from tools.fv_verify.rt_coro_verifier import verify_rt_coro_protocol


class TestFv2RtCoroProof(unittest.TestCase):
    def test_rt_coro_safe_protocol_kernel_checked(self) -> None:
        res = verify_rt_coro_protocol()
        self.assertTrue(res["accepted"], res)
        self.assertEqual(res["evidence_kind"], "kernel_checked")

    def test_rt_coro_negative_scenarios_refuted(self) -> None:
        m1 = verify_rt_coro_protocol(scenario="early_reclaim_on_cancel")
        self.assertFalse(m1["accepted"])
        self.assertTrue(m1["counterexample"]["frame_reclaimed_next"])

        m2 = verify_rt_coro_protocol(scenario="early_parent_write_restore")
        self.assertFalse(m2["accepted"])
        self.assertTrue(m2["counterexample"]["parent_write_next"])

        m3 = verify_rt_coro_protocol(scenario="nested_resume_stack_growth")
        self.assertFalse(m3["accepted"])
        self.assertGreater(m3["counterexample"]["host_stack_next"], 1)


if __name__ == "__main__":
    unittest.main()
