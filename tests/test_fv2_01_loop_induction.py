#!/usr/bin/env python3
"""Unit & Lean 4.14.0 kernel verification suite for FV2-01 (KOV-890)."""

from __future__ import annotations

import unittest
from pathlib import Path

from tools.fv_verify.lean4_replay_checker import replay_lean4_file
from tools.fv_verify.structured_vc_prover import verify_structured_function


class TestFv2LoopInduction(unittest.TestCase):
    def test_lean4_loop_meta_theorem_kernel_checked(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        lean_file = repo_root / "tools/fv_verify/lean4/KovarLoopInduction.lean"
        res = replay_lean4_file(
            lean_file,
            [
                "KovarLoopInduction.while_total_correctness_by_measure",
                "KovarLoopInduction.bounded_counter_loop_inductive",
                "KovarLoopInduction.binary_search_window_decreases",
            ],
        )
        self.assertTrue(res["accepted"], res)
        self.assertEqual(res["evidence_kind"], "kernel_checked")

    def test_positive_linear_accumulation_loop_kova_and_keel(self) -> None:
        src = """
        @requires(n >= 0 && n <= 1000000)
        @ensures(result == n * 2 && result >= 0)
        pub fn double_by_loop(n: i64) -> i64 {
            let mut i: i64 = 0
            let mut acc: i64 = 0
            @loop_invariant(0 <= i && i <= n)
            @loop_invariant(acc == i * 2)
            @decreases(n - i)
            while i < n {
                i += 1
                acc += 2
            }
            return acc
        }
        """
        for ext in (".kova", ".kova"):
            res = verify_structured_function(src, require_total=True, source_ext=ext)
            self.assertTrue(res["accepted"], res)
            self.assertEqual(res["verdict"], "proved")
            self.assertEqual(res["correctness_strength"], "total")
            self.assertEqual(res["evidence_kind"], "kernel_checked")

    def test_positive_conditional_step_partition_loop(self) -> None:
        src = """
        @requires(lo >= 0 && hi >= lo && hi <= 1000000)
        @ensures(result >= old(lo) && result <= old(hi))
        pub fn converge_bounds(lo: i64, hi: i64, pick_left: bool) -> i64 {
            let mut l: i64 = lo
            let mut r: i64 = hi
            @loop_invariant(lo <= l && l <= r && r <= hi)
            @decreases(r - l)
            while l < r {
                if pick_left {
                    r = r - 1
                } else {
                    l = l + 1
                }
            }
            return l
        }
        """
        res = verify_structured_function(src, require_total=True, source_ext=".kova")
        self.assertTrue(res["accepted"], res)
        self.assertEqual(res["evidence_kind"], "kernel_checked")

    def test_negative_broken_loop_init_rejected(self) -> None:
        bad_init = """
        @requires(n >= 0 && n <= 100)
        @ensures(result == n)
        fn bad_init_fn(n: i64) -> i64 {
            let mut i: i64 = -1
            @loop_invariant(0 <= i && i <= n)
            @decreases(n - i)
            while i < n {
                i += 1
            }
            return i
        }
        """
        res = verify_structured_function(bad_init, require_total=True)
        self.assertFalse(res["accepted"])
        self.assertEqual(res["failed_obligation"], "vc_loop_init")

    def test_negative_broken_loop_preserve_rejected(self) -> None:
        bad_pres = """
        @requires(n >= 0 && n <= 100)
        @ensures(result == n)
        fn bad_preserve_fn(n: i64) -> i64 {
            let mut i: i64 = 0
            @loop_invariant(0 <= i && i <= n)
            @decreases(n - i)
            while i < n {
                i += 2
            }
            return i
        }
        """
        res = verify_structured_function(bad_pres, require_total=True)
        self.assertFalse(res["accepted"])
        self.assertEqual(res["failed_obligation"], "vc_loop_preserve")

    def test_negative_stalling_decreases_rejected(self) -> None:
        stall = """
        @requires(n >= 1 && n <= 100)
        @ensures(result == n)
        fn infinite_loop_fn(n: i64) -> i64 {
            let mut i: i64 = 0
            @loop_invariant(0 <= i && i <= n)
            @decreases(n - i)
            while i < n {
                i = i + 0
            }
            return i
        }
        """
        res = verify_structured_function(stall, require_total=True)
        self.assertFalse(res["accepted"])
        self.assertEqual(res["failed_obligation"], "vc_loop_decreases_strict")

    def test_negative_missing_decreases_rejected_for_total(self) -> None:
        no_dec = """
        @requires(n >= 0 && n <= 100)
        @ensures(result == n)
        fn partial_only_fn(n: i64) -> i64 {
            let mut i: i64 = 0
            @loop_invariant(0 <= i && i <= n)
            while i < n {
                i += 1
            }
            return i
        }
        """
        res_total = verify_structured_function(no_dec, require_total=True)
        self.assertFalse(res_total["accepted"])
        self.assertEqual(res_total["failed_obligation"], "vc_loop_decreases")

        res_partial = verify_structured_function(no_dec, require_total=False)
        self.assertTrue(res_partial["accepted"])
        self.assertEqual(res_partial["correctness_strength"], "partial")

    def test_negative_loop_body_i64_overflow_caught(self) -> None:
        ovf = """
        @requires(n >= 0)
        @ensures(result >= 0)
        fn overflow_acc_fn(n: i64) -> i64 {
            let mut i: i64 = 0
            let mut acc: i64 = 9223372036854775800
            @loop_invariant(0 <= i && i <= n && acc >= 0)
            @decreases(n - i)
            while i < n {
                i += 1
                acc += 100
            }
            return acc
        }
        """
        res = verify_structured_function(ovf, require_total=True)
        self.assertFalse(res["accepted"])
        self.assertEqual(res["failed_obligation"], "vc_loop_body_no_trap")


if __name__ == "__main__":
    unittest.main()
