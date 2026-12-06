#!/usr/bin/env python3
"""Unit & Lean 4.14.0 kernel verification suite for FV3-01 (KOV-906)."""

from __future__ import annotations

import unittest

from tools.fv_verify.auto_inv_synthesizer import synthesize_and_verify_unannotated_loop


class TestFv3AutoInvSynth(unittest.TestCase):
    def test_zero_annotation_linear_and_countdown_loops_auto_proved(self) -> None:
        # Notice: ZERO @loop_invariant and ZERO @decreases written by user!
        linear_kova = """
        @requires(n >= 0 && n <= 200000)
        @ensures(result == n * 5 && result >= 0)
        pub fn sum5_auto(n: i64) -> i64 {
            let mut i: i64 = 0
            let mut total: i64 = 0
            while i < n {
                i += 1
                total += 5
            }
            return total
        }
        """
        res1 = synthesize_and_verify_unannotated_loop(linear_kova)
        self.assertTrue(res1["accepted"], res1)
        self.assertEqual(res1["evidence_kind"], "kernel_checked")
        self.assertIn("total == i * 5", res1["synthesized_invariants"])

        interval_kova = """
        @requires(lo >= 0 && hi >= lo && hi <= 500000)
        @ensures(result >= old(lo) && result <= old(hi))
        pub fn conv_auto(lo: i64, hi: i64, go_left: bool) -> i64 {
            let mut l: i64 = lo
            let mut r: i64 = hi
            while l < r {
                if go_left {
                    r -= 1
                } else {
                    l += 1
                }
            }
            return l
        }
        """
        res2 = synthesize_and_verify_unannotated_loop(interval_kova)
        self.assertTrue(res2["accepted"], res2)
        self.assertEqual(res2["evidence_kind"], "kernel_checked")
        self.assertEqual(res2["synthesized_decreases"], "r - l")

    def test_anti_reward_hacking_and_non_terminating_negatives(self) -> None:
        orig = """
        @requires(n >= 0 && n <= 100)
        @ensures(result == n * 2)
        pub fn target_fn(n: i64) -> i64 {
            let mut i: i64 = 0
            let mut s: i64 = 0
            while i < n {
                i += 1
                s += 2
            }
            return s
        }
        """
        # Reward-hacking attempt: Agent weakens `@ensures(result == n * 2)` to `@ensures(result >= 0)`!
        hacked = orig.replace("@ensures(result == n * 2)", "@ensures(result >= 0)")
        r_hack = synthesize_and_verify_unannotated_loop(orig, tampered_candidate_source=hacked)
        self.assertFalse(r_hack["accepted"])
        self.assertEqual(r_hack["verdict"], "rejected_reward_hacking")
        self.assertIn("ens_sha256", r_hack["tampered_components"])

        # Non-terminating loop -> synthesizer refuses to emit total correctness
        stalled = """
        @requires(n >= 1 && n <= 100)
        @ensures(result >= 0)
        pub fn stall_loop(n: i64) -> i64 {
            let mut i: i64 = 0
            while i < n {
                i += 0
            }
            return i
        }
        """
        r_stall = synthesize_and_verify_unannotated_loop(stalled)
        self.assertFalse(r_stall["accepted"])
        self.assertEqual(r_stall["verdict"], "no_ranking_metric_found")


if __name__ == "__main__":
    unittest.main()
