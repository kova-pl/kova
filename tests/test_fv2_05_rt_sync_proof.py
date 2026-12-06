#!/usr/bin/env python3
"""Unit & Lean 4.14.0 kernel verification suite for FV2-05 (KOV-894): `rt.sync`."""

from __future__ import annotations

import unittest

from tools.fv_verify.rt_sync_verifier import verify_rt_sync_protocol


class TestFv2RtSyncProof(unittest.TestCase):
    def test_rt_sync_safe_arbitration_kernel_checked(self) -> None:
        res = verify_rt_sync_protocol()
        self.assertTrue(res["accepted"], res)
        self.assertEqual(res["evidence_kind"], "kernel_checked")

    def test_rt_sync_negative_scenarios_refuted(self) -> None:
        m_drop = verify_rt_sync_protocol(scenario="cancel_drops_claimed_permit")
        self.assertFalse(m_drop["accepted"])
        self.assertEqual(
            m_drop["counterexample"]["holders_next"]
            + m_drop["counterexample"]["avail_next"]
            + m_drop["counterexample"]["transit_next"],
            0,
        )

        m_dual = verify_rt_sync_protocol(scenario="dual_acquire_non_atomic")
        self.assertFalse(m_dual["accepted"])
        self.assertGreater(m_dual["counterexample"]["holders_next"], 1)

        m_aba = verify_rt_sync_protocol(scenario="missing_epoch_bump")
        self.assertFalse(m_aba["accepted"])
        self.assertTrue(m_aba["counterexample"]["stale_accepted"])


if __name__ == "__main__":
    unittest.main()
