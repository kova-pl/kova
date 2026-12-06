#!/usr/bin/env python3
"""Unit & Lean 4.14.0 kernel verification suite for FV3-05 (KOV-911)."""

from __future__ import annotations

from pathlib import Path
import unittest

from tools.fv_verify.std_autoharness import (
    ProjectionProofCas,
    check_naive_abs_i64_overflow_caught,
    run_bv64_autoharness_on_std_math,
)


class TestFv3StdAutoharnessAndCas(unittest.TestCase):
    def test_readonly_std_math_autoharness_and_lean4_kernel_checked(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        res = run_bv64_autoharness_on_std_math(repo_root)
        self.assertTrue(res["accepted"], res)
        self.assertEqual(res["evidence_kind"], "smt_verdict")
        self.assertTrue(res["lean4_kernel_replay"]["accepted"])
        self.assertTrue(res["readonly_preserved"])
        self.assertTrue(all(res["harnesses_proved"].values()))

        neg = check_naive_abs_i64_overflow_caught()
        self.assertTrue(neg["overflow_caught"])
        self.assertEqual(neg["counterexample_v"], -(1 << 63))

    def test_projection_cas_hit_on_comments_and_sibling_edits_miss_on_callee_change(self) -> None:
        cas = ProjectionProofCas()
        v1 = """
        @requires(x >= 0)
        @ensures(result >= 0)
        pub fn compute_score(x: i64) -> i64 {
            return helper(x) + 1
        }
        """
        k1 = cas.compute_key(v1, "compute_score", {"helper": "@ensures(result >= 0)"})
        cas.put(k1, {"evidence_kind": "kernel_checked", "thm": "score_ok"})

        # Add comments, whitespace, and a brand-new sibling function -> MUST HIT CAS!
        v2 = """
        // Added module doc comment and unrelated helper
        pub fn unrelated_formatter(y: i64) -> i64 {
            return y * 10
        }

        @requires(x >= 0)
        @ensures(result >= 0)
        pub fn compute_score(x: i64) -> i64 {
            // inline note that does not alter semantics
            return helper(x) + 1
        }
        """
        k2 = cas.compute_key(v2, "compute_score", {"helper": "@ensures(result >= 0)"})
        self.assertEqual(k1, k2)
        self.assertTrue(cas.lookup(k2)["cache_hit"])

        # Mutate callee `helper`'s `@ensures` contract -> MUST MISS CAS!
        k3 = cas.compute_key(v2, "compute_score", {"helper": "@ensures(result >= -1)"})
        self.assertFalse(cas.lookup(k3)["cache_hit"])
        self.assertEqual(cas.lookup(k3)["verdict"], "cas_miss_reverify")


if __name__ == "__main__":
    unittest.main()
