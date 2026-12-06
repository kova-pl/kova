#!/usr/bin/env python3
"""Unit & Lean 4.14.0 kernel verification suite for FV2-07 (KOV-897): Compact ABI TV."""

from __future__ import annotations

import unittest

from tools.fv_verify.abi_compact_tv import verify_compact_abi_suite


class TestFv2CompactAbiTv(unittest.TestCase):
    def test_compact_abi_bv192_and_lean4_kernel_checked(self) -> None:
        res = verify_compact_abi_suite(scenario="valid")
        self.assertTrue(res["accepted"], res)
        self.assertEqual(res["evidence_kind"], "kernel_checked")
        self.assertTrue(res["bv192_german_string_verified"])

    def test_compact_abi_historical_miscompilations_caught(self) -> None:
        b15 = verify_compact_abi_suite(scenario="german_str_tag_at_byte_15")
        self.assertFalse(b15["accepted"])
        self.assertNotEqual(b15["counterexample"]["actual_str_len"], b15["counterexample"]["decoded_str_len"])

        obo = verify_compact_abi_suite(scenario="german_str_off_by_one_len_23")
        self.assertFalse(obo["accepted"])
        self.assertEqual(obo["counterexample"]["actual_str_len"], 23)

        nullable = verify_compact_abi_suite(scenario="opt_ref_on_nullable_raw_ptr")
        self.assertFalse(nullable["accepted"])
        self.assertTrue(nullable["counterexample"]["is_some"])
        self.assertEqual(nullable["counterexample"]["ptr64"], 0)

        inv_res = verify_compact_abi_suite(scenario="result_inverted_zero_is_ok")
        self.assertFalse(inv_res["accepted"])
        self.assertNotEqual(inv_res["counterexample"]["abs_is_ok"], inv_res["counterexample"]["lowered_takes_ok"])


if __name__ == "__main__":
    unittest.main()
