#!/usr/bin/env python3
"""Unit & Full-Stack 20-Module Sign-Off Suite for FV3-06 (KOV-910)."""

from __future__ import annotations

from pathlib import Path
import unittest

from tools.fv_verify.fv3_full_stack_gate import run_fv3_full_stack_signoff
from tools.fv_verify.obs_probe_compiler import (
    compile_trusted_contract_to_obs_probe,
    prune_runtime_obs_checks,
)


class TestFv3ObsProbeAndFullStackSignoff(unittest.TestCase):
    def test_trusted_contract_compiles_to_bounded_obs_probe_and_prunes_proved(self) -> None:
        res = compile_trusted_contract_to_obs_probe(
            "keel_os_write",
            ["fd", "len"],
            "fd >= 0 && len >= 0 && len <= 65536",
        )
        self.assertTrue(res["accepted"], res)
        self.assertEqual(res["evidence_kind"], "smt_verdict")
        self.assertTrue(res["lean4_kernel_replay"]["accepted"])
        self.assertLessEqual(res["insn_count"], 32)

        # Reject backward branch (`rt.obs` acyclic WCET rule)
        bad_loop = compile_trusted_contract_to_obs_probe(
            "keel_os_bad",
            ["fd"],
            "fd >= 0",
            inject_backward_jump=True,
        )
        self.assertFalse(bad_loop["accepted"])
        self.assertEqual(bad_loop["reason"], "rejected_backward_branch_in_obs_probe")

        # Reject > 32 insns
        huge_contract = " && ".join(f"x >= {i}" for i in range(10))
        bad_len = compile_trusted_contract_to_obs_probe("keel_os_huge", ["x"], huge_contract)
        self.assertFalse(bad_len["accepted"])
        self.assertIn("exceeded_32_insn_wcet_budget", bad_len["reason"])

        pruned = prune_runtime_obs_checks(
            [
                {"id": "safe_loop_bound", "evidence_kind": "kernel_checked", "boundary": "internal"},
                {"id": "safe_slice_idx", "evidence_kind": "kernel_checked", "boundary": "internal"},
                {"id": "ffi_fd_nonneg", "evidence_kind": "runtime_probe", "boundary": "trusted_ffi"},
                {"id": "unaudited", "evidence_kind": "kernel_checked", "boundary": "internal"},
            ],
            audited_internal_ids=frozenset({"safe_loop_bound", "safe_slice_idx", "ffi_fd_nonneg"}),
        )
        self.assertEqual(pruned["pruned_kernel_checked"], ["safe_loop_bound", "safe_slice_idx"])
        self.assertEqual(pruned["retained_runtime_probes"], ["ffi_fd_nonneg", "unaudited"])

    def test_full_stack_20_lean_modules_zero_syntax_zero_cpp_signoff(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        gate = run_fv3_full_stack_signoff(repo_root)
        self.assertTrue(gate["gate_passed"], gate)
        self.assertEqual(gate["lean_module_count"], 20)
        self.assertGreaterEqual(gate["lean_kernel_checked_theorems"], 70)
        self.assertEqual(gate["cpp_files_touched"], [])
        self.assertEqual(gate["fundamental_syntax_files_touched"], [])
        self.assertEqual(gate["out_of_scope_paths"], [])


if __name__ == "__main__":
    unittest.main()
