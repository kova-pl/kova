#!/usr/bin/env python3
"""Unit & integration test suite for FV2-03 (KOV-892): Typed-HIR Bridge & `kova verify`."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tools.fv_verify.kova_verify_cli import run_kova_verify_on_file
from tools.fv_verify.typed_hir_bridge import export_typed_hir_unit, verify_from_typed_hir_payload


class TestFv2TypedHirAndDriverVerify(unittest.TestCase):
    def test_typed_hir_direct_loop_and_scalar_proof_and_tamper_rejection(self) -> None:
        loop_kova = """
        @requires(n >= 0 && n <= 50000)
        @ensures(result == n * 3)
        pub fn triple_acc(n: i64) -> i64 {
            let mut k: i64 = 0
            let mut sum: i64 = 0
            @loop_invariant(0 <= k && k <= n)
            @loop_invariant(sum == k * 3)
            @decreases(n - k)
            while k < n {
                k += 1
                sum += 3
            }
            return sum
        }
        """
        hir = export_typed_hir_unit(loop_kova, package="demo", source_file="demo.kova")
        res = verify_from_typed_hir_payload(hir)
        self.assertTrue(res["accepted"], res)
        self.assertEqual(res["evidence_kind"], "kernel_checked")

        # Tamper return bitwidth without updating type_table_sha256 -> rejected!
        bad_sha = dict(hir)
        bad_sha["type_table_sha256"] = "0" * 64
        r_sha = verify_from_typed_hir_payload(bad_sha)
        self.assertFalse(r_sha["accepted"])
        self.assertEqual(r_sha["reason"], "type_table_digest_tampered")

        # Tamper unmodeled unsafe/FFI effect without @trusted -> rejected!
        bad_eff = dict(hir)
        bad_eff["effects"] = {"has_while_loop": True, "has_unmodeled_unsafe_or_ffi": True, "is_trusted": False}
        r_eff = verify_from_typed_hir_payload(bad_eff)
        self.assertFalse(r_eff["accepted"])
        self.assertEqual(r_eff["reason"], "unmodeled_unsafe_or_ffi_effect")

    def test_kova_verify_cli_multi_function_module(self) -> None:
        module_src = """
        package math_verified

        @requires(x >= -1000 && x <= 1000)
        @ensures(result >= 0)
        pub fn abs_bounded(x: i64) -> i64 {
            if x < 0 { return -x }
            return x
        }

        @requires(limit >= 0 && limit <= 10000)
        @ensures(result == limit)
        pub fn count_to(limit: i64) -> i64 {
            let mut c: i64 = 0
            @loop_invariant(0 <= c && c <= limit)
            @decreases(limit - c)
            while c < limit {
                c += 1
            }
            return c
        }
        """
        with tempfile.TemporaryDirectory(dir="/tmp") as td:
            f = Path(td) / "math_verified.kova"
            f.write_text(module_src, encoding="utf-8")

            goals = run_kova_verify_on_file(f, mode="list-goals", worktree="wt-alpha")
            self.assertEqual(goals["exit_code"], 0)
            self.assertEqual(len(goals["goals"]), 2)

            ver = run_kova_verify_on_file(f, mode="verify", worktree="wt-alpha")
            self.assertEqual(ver["exit_code"], 0, ver)
            self.assertEqual(ver["goals_proved"], 2)
            for item in ver["results"]:
                self.assertEqual(item["evidence_kind"], "kernel_checked")


if __name__ == "__main__":
    unittest.main()
