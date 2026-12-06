#!/usr/bin/env python3
"""Unit & Lean 4.14.0 kernel verification suite for FV2-02 (KOV-891)."""

from __future__ import annotations

import unittest
from pathlib import Path

from tools.fv_verify.adt_interproc_prover import (
    verify_bv64_bitwise_fn,
    verify_modular_interproc_call,
    verify_struct_span_advance_unit,
)
from tools.fv_verify.lean4_replay_checker import replay_lean4_file


class TestFv2AdtInterprocBitwise(unittest.TestCase):
    def test_lean4_adt_interproc_bitwise_kernel_checked(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        lean_file = repo_root / "tools/fv_verify/lean4/KovarAdtBitwise.lean"
        res = replay_lean4_file(
            lean_file,
            [
                "KovarAdtBitwise.try_result_bind_wp_exact",
                "KovarAdtBitwise.struct_span_advance_preserves_valid",
                "KovarAdtBitwise.modular_call_frame_separation",
                "KovarAdtBitwise.packed_u64_handle_roundtrip",
            ],
        )
        self.assertTrue(res["accepted"], res)
        self.assertEqual(res["evidence_kind"], "kernel_checked")

    def test_struct_and_result_try_propagation_positive_and_negative(self) -> None:
        ok = verify_struct_span_advance_unit(allow_negative_delta_bug=False)
        self.assertTrue(ok["accepted"], ok)
        self.assertEqual(ok["evidence_kind"], "kernel_checked")

        bad = verify_struct_span_advance_unit(allow_negative_delta_bug=True)
        self.assertFalse(bad["accepted"])
        self.assertEqual(bad["verdict"], "refuted")
        self.assertLess(bad["counterexample"]["delta"], 0)

    def test_modular_interprocedural_call_positive_conditional_and_negatives(self) -> None:
        closed = verify_modular_interproc_call(
            caller_Satisfies_callee_req=True,
            callee_clobbers_unlisted_var=False,
            callee_has_closed_proof=True,
        )
        self.assertTrue(closed["accepted"])
        self.assertEqual(closed["closure_status"], "closed")

        cond = verify_modular_interproc_call(callee_has_closed_proof=False)
        self.assertTrue(cond["accepted"])
        self.assertEqual(cond["closure_status"], "conditional_on_callee")

        bad_req = verify_modular_interproc_call(caller_Satisfies_callee_req=False)
        self.assertFalse(bad_req["accepted"])
        self.assertEqual(bad_req["failed_obligation"], "vc_callsite_requires")

        bad_frame = verify_modular_interproc_call(callee_clobbers_unlisted_var=True)
        self.assertFalse(bad_frame["accepted"])
        self.assertEqual(bad_frame["failed_obligation"], "vc_caller_frame_or_ensures")

    def test_bv64_bitwise_packing_and_oob_shift_rejection(self) -> None:
        ok = verify_bv64_bitwise_fn(shift_amount_expr="32")
        self.assertTrue(ok["accepted"], ok)
        self.assertEqual(ok["evidence_kind"], "kernel_checked")

        oob_64 = verify_bv64_bitwise_fn(shift_amount_expr="64")
        self.assertFalse(oob_64["accepted"])
        self.assertEqual(oob_64["failed_obligation"], "vc_bitwise_shift_in_range")

        oob_dyn = verify_bv64_bitwise_fn(shift_amount_expr="dynamic_unchecked")
        self.assertFalse(oob_dyn["accepted"])
        self.assertEqual(oob_dyn["failed_obligation"], "vc_bitwise_shift_in_range")

        overlap = verify_bv64_bitwise_fn(shift_amount_expr="16")
        self.assertFalse(overlap["accepted"])
        self.assertEqual(overlap["failed_obligation"], "vc_bitwise_roundtrip")


if __name__ == "__main__":
    unittest.main()
