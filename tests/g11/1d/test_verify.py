#!/usr/bin/env python3
"""Run the currently implemented, explicitly scoped G11 proof checks."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
KOVA = os.environ.get("KOVA", "/private/tmp/wt-kova-052/052-preview/build-052-preview/kova")
ENV = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"))
MODEL = ROOT / "verify/g11"


def run(args, cwd, expected=0):
    with tempfile.TemporaryFile(mode="w+") as log:
        p = subprocess.run([str(x) for x in args], cwd=cwd, env=ENV,
                           stdout=log, stderr=subprocess.STDOUT, timeout=270)
        log.seek(0)
        output = log.read()
    if p.returncode != expected:
        raise AssertionError(f"{args}: exit {p.returncode}, expected {expected}\n" +
                             "\n".join(output.splitlines()[-80:]))
    return output


class ProofChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="g11-verification-")
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.work = Path(cls.tmp.name)
        cls.verifier = cls.work / "kova-verify"
        run([KOVA, "check", ROOT / "tests/g11/1d/skeleton.kova"], ROOT)
        run([KOVA, "build", "tools/kova_verify", "-o", cls.verifier], ROOT)

    def test_permit_arithmetic(self):
        output = run(["z3", MODEL / "permits-arithmetic.smt2"], ROOT)
        self.assertEqual(output.splitlines(), [item for label in (
            "reserve", "transfer", "failed-publication", "retire",
            "stale-settlement", "duplicate-release", "target-shrink")
            for item in (label, "unsat")])

    def test_native_permit_model(self):
        jar = os.environ.get("KOVA_TLC_JAR") or os.environ.get("TLC_JAR")
        if not jar or not Path(jar).is_file():
            self.skipTest("set KOVA_TLC_JAR or TLC_JAR to a TLA+ tools JAR")
        output = run([self.verifier, "check", MODEL / "g11-permits.verify.json",
                      "--out", "native-out"], self.work)
        receipt = json.loads(output)
        self.assertEqual(receipt["evidence_level"], "FINITE_MODEL_CHECKED")
        self.assertGreater(receipt["distinct_states"], 0)
        for filename in ("System.tla", "System.cfg"):
            self.assertEqual((self.work / "native-out" / filename).read_bytes(),
                             (MODEL / "permits" / filename).read_bytes())

    def test_fairness_and_starvation(self):
        jar = os.environ.get("KOVA_TLC_JAR") or os.environ.get("TLC_JAR")
        if not jar or not Path(jar).is_file():
            self.skipTest("set KOVA_TLC_JAR or TLC_JAR to a TLA+ tools JAR")
        folder = self.work / "fairness"
        shutil.copytree(MODEL / "fairness", folder)
        cmd = ["java", "-cp", jar, "tlc2.TLC", "-workers", "1", "-cleanup", "-config"]
        positive = run(cmd + ["fair.cfg", "Fairness.tla"], folder)
        self.assertIn("Model checking completed. No error has been found.", positive)
        negative = run(cmd + ["unfair.cfg", "Fairness.tla"], folder, expected=13)
        self.assertIn("Temporal property EventuallyServed was violated", negative)
        self.assertIn("Stuttering", negative)


if __name__ == "__main__":
    unittest.main(verbosity=2)
