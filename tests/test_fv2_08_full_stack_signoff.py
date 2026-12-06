#!/usr/bin/env python3
"""Unit & full-stack sign-off test suite for FV2-08 (KOV-896)."""

from __future__ import annotations

import unittest
from pathlib import Path

from tools.fv_verify.arena_escape_tv import verify_arena_scalarization_rule
from tools.fv_verify.fv2_full_stack_gate import run_full_stack_fv_signoff


class TestFv2FullStackSignoff(unittest.TestCase):
    def test_local_arena_scalarization_proof_and_suspend_rejection(self) -> None:
        ok = verify_arena_scalarization_rule(scenario="valid")
        self.assertTrue(ok["accepted"], ok)
        self.assertEqual(ok["evidence_kind"], "kernel_checked")

        bad_susp = verify_arena_scalarization_rule(scenario="ignore_may_suspend_barrier")
        self.assertFalse(bad_susp["accepted"])
        self.assertTrue(bad_susp["counterexample"]["cross_susp"])

        bad_ret = verify_arena_scalarization_rule(scenario="ignore_return_escape")
        self.assertFalse(bad_ret["accepted"])
        self.assertTrue(bad_ret["counterexample"]["esc_ret"])

    def test_full_stack_lean4_kova_zero_cpp_and_anti_collision_gate(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        report = run_full_stack_fv_signoff(repo_root)
        self.assertTrue(report["gate_passed"], report)
        self.assertGreaterEqual(report["lean_module_count"], 14)
        self.assertGreaterEqual(report["lean_kernel_checked_theorems"], 48)
        self.assertEqual(report["kova_corpus_goals_proved"], 3)
        self.assertEqual(report["cpp_files_touched"], [])
        self.assertEqual(report["swarm_write_collisions"], [])


if __name__ == "__main__":
    unittest.main()
