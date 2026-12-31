"""Regression tests for 0.5.2 Formal Verification / SMT fixes (M4-BUG-1, 2, 3, 4, 5, 7, 8).

Run with: python3 tests/verify/verify_fh_m4/test_fh_m4.py
"""

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
KOVA = os.environ.get("KOVA_BIN", HERE.parents[2] / "build-mac-rel/kova")


class FhM4VerifyRegressions(unittest.TestCase):
    def verify(self, fixture, extra_args=(), timeout_ms=10000):
        with tempfile.TemporaryDirectory() as directory:
            cmd = [
                str(KOVA), "verify",
                "--timeout-ms", str(timeout_ms),
                "--emit-smt2", directory,
                *extra_args,
                str(HERE / (fixture + ".kova")),
            ]
            run = subprocess.run(
                cmd,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                encoding="utf-8", timeout=240, check=False,
            )
            scripts = {
                p.name: p.read_text(encoding="utf-8")
                for p in Path(directory).glob("*.smt2")
            }
            return run.returncode, run.stdout, scripts

    def test_m4_bug1_char_codepoints(self):
        rc, report, _ = self.verify("char_codepoints")
        self.assertNotEqual(rc, 0, report)
        self.assertNotRegex(report, r"\[(TIMEOUT|UNKNOWN|UNSUPPORTED|NOT_CHECKED)\]")
        self.assertIn("[PROVED] char_distinct::ensures_1 ", report)
        self.assertIn("[PROVED] char_order::ensures_1 ", report)
        self.assertIn("[PROVED] char_param_unicode_scalar::ensures_1 ", report)
        self.assertIn("[PROVED] char_array_unicode_scalar::ensures_1 ", report)
        self.assertIn("[PROVED] char_slice_unicode_scalar::ensures_1 ", report)
        self.assertCountEqual(
            re.findall(r"\[FAILED\] (\S+)", report),
            [
                "char_eq_false::ensures_1",
                "char_param_must_allow_above_surrogate::ensures_1",
                "char_slice_must_allow_above_surrogate::ensures_1",
            ],
            report,
        )

        # Verify 32-bit wasm32 char slice axiom zero-extends index to 64 bits instead of truncating len.
        rc32, report32, scripts32 = self.verify(
            "char_codepoints",
            extra_args=("--target", "wasm32-unknown-unknown"),
        )
        self.assertNotEqual(rc32, 0, report32)
        self.assertNotRegex(report32, r"\[(TIMEOUT|UNKNOWN|UNSUPPORTED|NOT_CHECKED)\]")
        self.assertIn("[PROVED] char_slice_unicode_scalar::ensures_1 ", report32)
        self.assertIn("[FAILED] char_slice_must_allow_above_surrogate::ensures_1 ", report32)
        slice_scripts32 = [s for name, s in scripts32.items() if "char_slice_unicode_scalar" in name]
        self.assertTrue(slice_scripts32, scripts32.keys())
        self.assertTrue(
            any("(_ zero_extend 32)" in s for s in slice_scripts32),
            slice_scripts32,
        )

    def test_m4_bug2_nested_invariants(self):
        rc, report, _ = self.verify("nested_invariants")
        self.assertNotEqual(rc, 0, report)
        self.assertNotRegex(report, r"\[(TIMEOUT|UNKNOWN|UNSUPPORTED|NOT_CHECKED)\]")
        self.assertIn("[PROVED] nested_field_assign_ok::ensures_1 ", report)
        self.assertIn("[PROVED] nested_field_assign_bad::ensures_1 ", report)
        self.assertIn("[PROVED] frame_writeback_bad::ensures_1 ", report)
        self.assertIn("[PROVED] pos_rec_pred::ensures_1 ", report)
        failed = re.findall(r"\[FAILED\] (\S+)", report)
        self.assertCountEqual(
            failed,
            [
                "rec_arg_invariant_bad::call_arg_invariant_rec_arg_invariant_bad_1",
                "nested_field_assign_bad::update_edge_invariant_1",
                "frame_writeback_bad::update_edge_invariant_1",
                "rec_contract_arg_inv_bad::call_arg_invariant_pos_rec_pred_1",
            ],
            report,
        )

    def test_m4_bug3_const_globals(self):
        rc, report, _ = self.verify("const_globals")
        self.assertEqual(rc, 0, report)
        self.assertIn("kova verify: PROVED", report)
        self.assertNotRegex(report, r"\[(TIMEOUT|UNKNOWN|UNSUPPORTED|NOT_CHECKED)\]")
        self.assertIn("[PROVED] check_bool_const::ensures_1 ", report)
        self.assertIn("[PROVED] check_u64_hi_const::ensures_1 ", report)
        self.assertIn("[PROVED] check_i64_min_widen::ensures_1 ", report)

    def test_m4_bug4_target_ptr_width(self):
        rc64, report64, scripts64 = self.verify("target_ptr_width")
        self.assertNotEqual(rc64, 0, report64)
        self.assertNotRegex(report64, r"\[(TIMEOUT|UNKNOWN|UNSUPPORTED|NOT_CHECKED)\]")
        self.assertIn("[PROVED] ptr_width_add::ensures_1 ", report64)
        self.assertIn("[PROVED] usize_overflow_at_u32_max::ensures_1 ", report64)
        self.assertIn("[PROVED] offset_of_second_is_8::ensures_1 ", report64)
        self.assertIn("[FAILED] offset_of_second_is_4::ensures_1 ", report64)
        self.assertTrue(any("(_ BitVec 64)" in s for s in scripts64.values()), scripts64)

        rc32, report32, scripts32 = self.verify(
            "target_ptr_width",
            extra_args=("--target", "wasm32-unknown-unknown"),
        )
        self.assertNotEqual(rc32, 0, report32)
        self.assertNotRegex(report32, r"\[(TIMEOUT|UNKNOWN|UNSUPPORTED|NOT_CHECKED)\]")
        self.assertIn("[PROVED] ptr_width_add::ensures_1 ", report32)
        self.assertIn("[PROVED] offset_of_second_is_4::ensures_1 ", report32)
        self.assertIn("[FAILED] offset_of_second_is_8::ensures_1 ", report32)
        self.assertTrue(any("(_ BitVec 32)" in s for s in scripts32.values()), scripts32)
        failed32 = re.findall(r"\[FAILED\] (\S+)", report32)
        self.assertTrue(
            any(g.startswith("usize_overflow_at_u32_max::") for g in failed32),
            report32,
        )

        # Cross-target counterexample replay must stay symbolic-only (never host model_divergence).
        run_rp = subprocess.run(
            [
                str(KOVA), "verify",
                "--json",
                "--target", "wasm32-unknown-unknown",
                "--replay-counterexamples",
                "--fn", "usize_overflow_at_u32_max",
                str(HERE / "target_ptr_width.kova"),
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            encoding="utf-8", timeout=240, check=False,
        )
        self.assertNotEqual(run_rp.returncode, 0, (run_rp.stdout, run_rp.stderr))
        payload = json.loads(run_rp.stdout)
        failed_rows = [r for r in payload.get("results", []) if r.get("status") == "failed"]
        self.assertTrue(failed_rows, payload)
        for row in failed_rows:
            replay = row.get("replay", {})
            self.assertEqual(replay.get("status"), "symbolic_only", row)
            self.assertFalse(replay.get("model_divergence"), row)

    def test_m4_bug5_shift_oor_suppress(self):
        rc, report, scripts = self.verify("shift_oor_suppress")
        self.assertNotEqual(rc, 0, report)
        self.assertNotRegex(report, r"\[(TIMEOUT|UNKNOWN|UNSUPPORTED|NOT_CHECKED)\]")
        self.assertIn("[PROVED] shift_valid_control::ensures_1 ", report)
        self.assertIn("[PROVED] shift_quantified_mixed_width::ensures_1 ", report)
        self.assertIn("[PROVED] shift_quantified_suppress_independent::ensures_1 ", report)
        indep_scripts = [s for name, s in scripts.items() if "shift_quantified_suppress_independent" in name]
        self.assertTrue(indep_scripts, scripts.keys())
        uf_names = set(re.findall(r"\(declare-fun (shift_oor_uf_\d+)\b", "\n".join(indep_scripts)))
        self.assertGreaterEqual(len(uf_names), 2, indep_scripts)
        failed = re.findall(r"\[FAILED\] (\S+)", report)
        self.assertCountEqual(
            failed,
            [
                "shift_oor_runtime::shift_bounds_1",
                "shift_oor_in_loop_inv::wd_shift_bounds_1",
                "shift_unsigned_suppress_no_ub_proof::ensures_1",
            ],
            report,
        )

    def test_m4_bug7_old_after_rec(self):
        rc, report, _ = self.verify("old_after_rec")
        self.assertNotEqual(rc, 0, report)
        self.assertNotRegex(report, r"\[(TIMEOUT|UNKNOWN|UNSUPPORTED|NOT_CHECKED)\]")
        self.assertIn("[PROVED] rec_preserves_old::ensures_1 ", report)
        self.assertIn("[PROVED] rec_div_nonzero::ensures_1 ", report)
        self.assertIn("[PROVED] call_rec_div_guarded::ensures_1 ", report)
        self.assertCountEqual(
            re.findall(r"\[FAILED\] (\S+)", report),
            ["rec_old_mismatch::ensures_1"],
            report,
        )

    def test_m4_rec_contract_no_decreases_rejected(self):
        rc, report, _ = self.verify("rec_contract_no_decreases")
        self.assertNotEqual(rc, 0, report)
        self.assertIn("has no termination measure", report)

    def test_m4_bug8_dead_match_and_inclusive_for(self):
        rc, report, _ = self.verify("dead_match_and_inclusive_for")
        self.assertEqual(rc, 0, report)
        self.assertIn("kova verify: PROVED", report)
        self.assertNotRegex(report, r"\[(TIMEOUT|UNKNOWN|UNSUPPORTED|NOT_CHECKED)\]")
        self.assertIn("[PROVED] dead_branch_match::ensures_1 ", report)
        self.assertIn("[PROVED] inclusive_for_u8_max::ensures_1 ", report)


if __name__ == "__main__":
    unittest.main()
