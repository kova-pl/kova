"""Run with python3 tests/verify/verify_smt_gaps/test_smt_gaps.py."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
KOVA = os.environ.get("KOVA", HERE.parents[2] / "build-mac-rel/kova")


class SmtGaps(unittest.TestCase):
    def verify(self, fixture, failures=(), timeout_ms=10000):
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
            return {p.name: p.read_text(encoding="utf-8")
                    for p in Path(directory).glob("*.smt2")}

    def test_inductive_exits(self):
        scripts = self.verify("loop_exits")
        self.assertTrue(scripts)
        for script in scripts.values():
            self.assertIn("(set-logic QF_BV)", script)
        self.verify("loop_mutants", [
            "wrong_return::ensures_2", "wrong_break::ensures_1",
            "wrong_continue::loop_invariant_step",
        ])


if __name__ == "__main__":
    unittest.main()
