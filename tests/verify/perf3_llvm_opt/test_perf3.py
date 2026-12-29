"""Run with KOVA_BIN=build-perf3/kova python3 -B tests/verify/perf3_llvm_opt/test_perf3.py."""

import os
from pathlib import Path
import re
import subprocess
import sys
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
        self.env = dict(os.environ, KOVA_NO_CACHE="1", KEEL_CGU_CACHE="0", KOVA_CGU_CACHE="0")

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

    def test_cleanup(self):
        ir = self.check_fixture("cleanup")
        for name, count in (("choose", 2), ("cycle", 1), ("checked", 2)):
            fn = body(ir, name)
            self.assertEqual(len(re.findall(r"^defer\.tail\d*:", fn, re.M)), count)
            self.assertEqual(fn.count("call void @kova_fn_record"), count)
            self.assertEqual(fn.count("call void @keel_cancel_shield_leave"), 1)
        self.assertIn("phi i1", body(ir, "cycle"))
        self.assertEqual(body(ir, "choose").count("ret i64"), 1)

    def test_slice(self):
        ir = self.check_fixture("slice")
        window = body(ir, "window")
        self.assertEqual(window.count("call void @keel_trap_with_kind"), 2)
        self.assertRegex(window, r"load i64, ptr %\d+, align 8")
        array = body(ir, "indexed")
        self.assertRegex(array, r"store i64 %\d+, ptr %\d+, align 8")
        self.assertRegex(array, r"load i64, ptr %\d+, align 8")

        pir = self.exe.with_suffix(".pir")
        self.build("slice", "--emit-llvm", f"--emit-cbpir={pir}")
        helper = self.exe.with_name("subslice")
        include = Path(__file__).resolve().parents[3] / "compiler/backend/llvm/bridge"
        lib = "libkova_llvm_bridge." + ("dylib" if sys.platform == "darwin" else "so")
        bridge = Path(os.environ.get("KOVA_LLVM_BRIDGE_PATH", KOVA.parent / lib))
        subprocess.run([os.environ.get("CXX", "c++"), "-std=c++20", "-I", include,
                        Path(__file__).with_name("subslice.cpp"), bridge,
                        f"-Wl,-rpath,{bridge.parent}", "-o", helper], check=True, timeout=240)
        subprocess.run([helper, pir, self.exe], check=True, timeout=240)
        proven = body(self.exe.read_text(), "window")
        self.assertNotIn("icmp ugt", proven)
        self.assertEqual(proven.count("call void @keel_trap_with_kind"), 1)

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
