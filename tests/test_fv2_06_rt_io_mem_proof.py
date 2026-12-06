#!/usr/bin/env python3
"""Unit & Lean 4.14.0 kernel verification suite for FV2-06 (KOV-895): `rt.io` & `rt.mem`."""

from __future__ import annotations

import unittest

from tools.fv_verify.rt_io_mem_verifier import verify_rt_io_and_mem_protocols


class TestFv2RtIoMemProof(unittest.TestCase):
    def test_rt_io_and_mem_safe_protocols_kernel_checked(self) -> None:
        res = verify_rt_io_and_mem_protocols()
        self.assertTrue(res["accepted"], res)
        self.assertEqual(res["evidence_kind"], "kernel_checked")
        self.assertTrue(res["epoll_x86_64_packed_bv128_verified"])

    def test_rt_io_and_mem_negative_scenarios_refuted(self) -> None:
        m_dma = verify_rt_io_and_mem_protocols(scenario="reclaim_buffer_before_cqe")
        self.assertFalse(m_dma["accepted"])
        self.assertTrue(m_dma["counterexample"]["kernel_in_flight"])

        m_epoll = verify_rt_io_and_mem_protocols(scenario="x86_64_epoll_wrong_offset_8")
        self.assertFalse(m_epoll["accepted"])
        self.assertEqual(m_epoll["reason"], "x86_64_epoll_event_offset_mismatch")

        m_lease = verify_rt_io_and_mem_protocols(scenario="reclaim_slot_with_active_lease")
        self.assertFalse(m_lease["accepted"])
        self.assertGreaterEqual(m_lease["counterexample"]["active_leases"], 1)


if __name__ == "__main__":
    unittest.main()
