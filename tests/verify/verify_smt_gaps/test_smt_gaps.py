"""Run with python3 tests/verify/verify_smt_gaps/test_smt_gaps.py."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
KOVA = os.environ.get("KOVA_BIN", HERE.parents[2] / "build-mac-rel/kova")


class SmtGaps(unittest.TestCase):
    def verify(self, fixture, failures=(), timeout_ms=10000, proved=()):
        with tempfile.TemporaryDirectory() as directory:
            run = subprocess.run(
                [KOVA, "verify", "--timeout-ms", str(timeout_ms), "--emit-smt2",
                 directory, HERE / (fixture + ".kova")],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                encoding="utf-8", timeout=240, check=False,
            )
            report = run.stdout
            self.assertEqual(run.returncode == 0, not failures, report)
            self.assertIn("kova verify: " + ("FAILED" if failures else "PROVED"), report)
            self.assertNotRegex(report, r"\[(TIMEOUT|UNKNOWN|UNSUPPORTED|NOT_CHECKED)\]")
            self.assertCountEqual(re.findall(r"\[FAILED\] (\S+)", report), failures, report)
            self.assertEqual(report.count("counterexample:"), len(failures), report)
            for goal in proved:
                self.assertIn("[PROVED] " + goal + " ", report)
            return {p.name: p.read_text(encoding="utf-8")
                    for p in Path(directory).glob("*.smt2")}

    def test_inductive_exits(self):
        scripts = self.verify("loop_exits")
        self.assertTrue(scripts)
        for script in scripts.values():
            self.assertIn("(set-logic QF_BV)", script)
        self.verify("loop_mutants", [
            "wrong_return::ensures_2", "wrong_break::ensures_1",
            "wrong_continue::loop_invariant_step", "wrong_deep_return::ensures_1",
        ])

    def test_inline_option(self):
        self.verify("inline_option", failures=["wrong_fallback::ensures_1"], proved=[
            "unwrap_choice::ensures_1", "unwrap_choice::ensures_2", "unwrap_choice::ensures_3",
        ])

    def test_bounded_ranges(self):
        scripts = self.verify("ranges")
        logics = set()
        for script in scripts.values():
            logic = re.search(r"\(set-logic (\w+)\)", script).group(1)
            quantified = "(forall " in script or "(exists " in script
            self.assertEqual(logic == "AUFBV", quantified, script)
            logics.add(logic)
        self.assertIn("AUFBV", logics)
        self.assertIn("QF_ABV", logics)
        self.verify("range_mutants", [
            "strictly_increasing::ensures_1", "missing_witness::ensures_1",
            "past_end::wd_index_bounds", "wrong_prefix::loop_invariant_step",
        ])

    def test_stride(self):
        self.verify("stride", timeout_ms=2500)
        self.verify("stride_mutants", [
            "off_by_one::ensures_1", "overflow::wd_overflow_mul",
            "wrapped::ensures_1", "different_dividend::ensures_1",
        ])


if __name__ == "__main__":
    unittest.main()
