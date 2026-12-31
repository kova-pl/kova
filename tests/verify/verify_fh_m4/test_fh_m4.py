"""Regression tests for 0.5.2 Formal Verification / SMT fixes (M4-BUG-1, 2, 3, 4, 5, 7, 8).

Run with: python3 tests/verify/verify_fh_m4/test_fh_m4.py
"""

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
        self.assertCountEqual(
            re.findall(r"\[FAILED\] (\S+)", report),
            ["char_eq_false::ensures_1"],
            report,
        )

    def test_m4_bug2_nested_invariants(self):
        rc, report, _ = self.verify("nested_invariants")
        self.assertNotEqual(rc, 0, report)
        self.assertNotRegex(report, r"\[(TIMEOUT|UNKNOWN|UNSUPPORTED|NOT_CHECKED)\]")
        self.assertIn("[PROVED] nested_field_assign_ok::ensures_1 ", report)
        failed = re.findall(r"\[FAILED\] (\S+)", report)
        self.assertTrue(any(g.startswith("rec_arg_invariant_bad::") for g in failed), report)
        self.assertTrue(any(g.startswith("nested_field_assign_bad::") for g in failed), report)
        self.assertTrue(any(g.startswith("frame_writeback_bad::") for g in failed), report)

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
        self.assertEqual(rc64, 0, report64)
        self.assertIn("kova verify: PROVED", report64)
        self.assertTrue(any("(_ BitVec 64)" in s for s in scripts64.values()), scripts64)

        rc32, report32, scripts32 = self.verify(
            "target_ptr_width",
            extra_args=("--target", "wasm32-unknown-unknown"),
        )
        self.assertNotEqual(rc32, 0, report32)
        self.assertIn("[PROVED] ptr_width_add::ensures_1 ", report32)
        self.assertTrue(any("(_ BitVec 32)" in s for s in scripts32.values()), scripts32)
        failed32 = re.findall(r"\[FAILED\] (\S+)", report32)
        self.assertTrue(
            any(g.startswith("usize_overflow_at_u32_max::") for g in failed32),
            report32,
        )

    def test_m4_bug5_shift_oor_suppress(self):
        rc, report, _ = self.verify("shift_oor_suppress")
        self.assertNotEqual(rc, 0, report)
        self.assertNotRegex(report, r"\[(TIMEOUT|UNKNOWN|UNSUPPORTED|NOT_CHECKED)\]")
        failed = re.findall(r"\[FAILED\] (\S+)", report)
        self.assertTrue(any(g.startswith("shift_oor_runtime::") for g in failed), report)
        self.assertTrue(any(g.startswith("shift_oor_in_loop_inv::") for g in failed), report)

    def test_m4_bug7_old_after_rec(self):
        rc, report, _ = self.verify("old_after_rec")
        self.assertNotEqual(rc, 0, report)
        self.assertNotRegex(report, r"\[(TIMEOUT|UNKNOWN|UNSUPPORTED|NOT_CHECKED)\]")
        self.assertIn("[PROVED] rec_preserves_old::ensures_1 ", report)
        self.assertIn("[FAILED] rec_old_mismatch::ensures_1 ", report)

    def test_m4_bug8_dead_match_and_inclusive_for(self):
        rc, report, _ = self.verify("dead_match_and_inclusive_for")
        self.assertEqual(rc, 0, report)
        self.assertIn("kova verify: PROVED", report)
        self.assertNotRegex(report, r"\[(TIMEOUT|UNKNOWN|UNSUPPORTED|NOT_CHECKED)\]")
        self.assertIn("[PROVED] dead_branch_match::ensures_1 ", report)
        self.assertIn("[PROVED] inclusive_for_u8_max::ensures_1 ", report)


if __name__ == "__main__":
    unittest.main()
