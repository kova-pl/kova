"""Run with KOVA_BIN=build-perf3/kova python3 -B tests/verify/perf3_llvm_opt/test_perf3.py."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


KOVA = Path(os.environ.get("KOVA_BIN", "build-perf3/kova")).resolve()


def body(ir, name):
    return re.search(rf"^define [^\n]*@kova_fn_{name}\(.*?^}}", ir, re.M | re.S)[0]


class Perf3(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.exe = Path(tmp.name) / "program"
        self.env = dict(os.environ, KEEL_CGU_CACHE="0", KOVA_CGU_CACHE="0")

    def build(self, name, *flags):
        source = Path(__file__).with_name(name + ".kova")
        subprocess.run([KOVA, "build", source, "--backend=llvm", "--verify-llvm", *flags,
                        "-o", self.exe], env=self.env, check=True, timeout=240)

    def check_fixture(self, name):
        for opt in ("-O0", "--release"):
            self.build(name, opt)
            subprocess.run([self.exe], check=True, timeout=240)
        self.build(name, "-O0", "--emit-llvm")
        return self.exe.read_text()

    def test_aggregate(self):
        ir = self.check_fixture("aggregate")
        make, forward, main = (body(ir, name) for name in ("make_large", "forward", "main"))
        for fn in (make, forward):
            self.assertIn("sret([10 x i64])", fn)
            self.assertNotIn("alloca [10 x i64]", fn)
        self.assertIn("getelementptr inbounds [10 x i64], ptr %__dps.out", make)
        self.assertRegex(forward, r"call void @kova_fn_make_large\(.*%__dps.out,")
        self.assertEqual(main.count("alloca [10 x i64]"), 1)
        self.assertNotRegex(make + forward + main, r"llvm\.mem(cpy|move)|load \[10 x i64\]")


if __name__ == "__main__":
    unittest.main()
