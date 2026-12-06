#!/usr/bin/env python3
"""Unit & Lean 4.14.0 kernel verification suite for FV3-03 (KOV-908)."""

from __future__ import annotations

import unittest

from tools.fv_verify.backend_ir_wasm_tv import verify_three_way_backend_equivalence


class TestFv3BackendIrWasmTv(unittest.TestCase):
    def test_three_way_hir_llvm_ir_and_binary_wasm32_equivalent(self) -> None:
        res = verify_three_way_backend_equivalence(scenario="valid")
        self.assertTrue(res["accepted"], res)
        self.assertEqual(res["evidence_kind"], "kernel_checked")
        self.assertGreater(res["wasm_binary_bytes"], 20)

    def test_llvm_nsw_poison_and_wasm_stack_miscompilations_caught(self) -> None:
        p = verify_three_way_backend_equivalence(scenario="llvm_bogus_sub_nsw_poison")
        self.assertFalse(p["accepted"])
        self.assertTrue(p["counterexample"]["llvm_poison"])

        rev = verify_three_way_backend_equivalence(scenario="wasm_reversed_stack_operands")
        self.assertFalse(rev["accepted"])
        self.assertNotEqual(rev["counterexample"]["hir_val"], rev["counterexample"]["wasm_val"])

        ult = verify_three_way_backend_equivalence(scenario="wasm_unsigned_lt_u_bug")
        self.assertFalse(ult["accepted"])
        self.assertNotEqual(ult["counterexample"]["hir_val"], ult["counterexample"]["wasm_val"])


if __name__ == "__main__":
    unittest.main()
