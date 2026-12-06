#!/usr/bin/env python3
"""Unit & Lean 4.14.0 kernel verification suite for FV3-04 (KOV-909)."""

from __future__ import annotations

import unittest

from tools.fv_verify.weak_mem_rt_verifier import (
    check_park_weak_memory_litmus,
    verify_weak_mem_rt_suite,
)


class TestFv3WeakMemRt(unittest.TestCase):
    def test_weak_mem_seqcst_chase_lev_and_arch_kernel_checked(self) -> None:
        res = verify_weak_mem_rt_suite()
        self.assertTrue(res["accepted"], res)
        self.assertEqual(res["evidence_kind"], "kernel_checked")
        self.assertEqual(
            len(res["lean4_kernel_replay"]["theorems_audited"]),
            3,
        )

    def test_relaxed_store_buffer_litmus_catches_lost_wakeup(self) -> None:
        weak = check_park_weak_memory_litmus(use_seqcst_fence=False)
        self.assertTrue(weak["lost_wakeup_possible"])
        self.assertEqual(weak["verdict"], "counterexample_store_buffer_lost_wakeup")
        fenced = check_park_weak_memory_litmus(use_seqcst_fence=True)
        self.assertFalse(fenced["lost_wakeup_possible"])


if __name__ == "__main__":
    unittest.main()
