"""Run with LLVM tools on PATH or installed via Homebrew and KOVA_BIN pointing to the built compiler.

Use KOVA_THINLTO=1 KOVA_NO_CACHE=1 KOVA_CGU_COUNT=4 kova build --release
for native ThinLTO. The frontend caches do not yet distinguish LTO modes.
"""

import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


KOVA = Path(os.environ.get("KOVA_BIN", "build-perf3/kova")).resolve()


def llvm_tool(name):
    brew_bins = os.pathsep.join(("/opt/homebrew/opt/llvm/bin", "/usr/local/opt/llvm/bin"))
    return shutil.which(name) or shutil.which(name, path=brew_bins)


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

    def test_thin_lto(self):
        ar = llvm_tool("llvm-ar") or "ar"
        analyzer = llvm_tool("llvm-bcanalyzer") or "llvm-bcanalyzer"
        source = self.exe.with_suffix(".kova")
        source.write_text("fn f0(x: i64) -> i64 { return x }\n" + "".join(
            f"fn f{i}(x: i64) -> i64 {{ return f{i-1}(x) + 1 }}\n" for i in range(1, 65)
        ) + "fn main() -> i32 { if f64(3) != 67 { return 1 }; return 0 }\n")
        archive = self.exe.with_suffix(".a")
        for opt, enabled in (("-O0", "1"), ("--release", "0"), ("--release", "1")):
            env = dict(self.env, KOVA_THINLTO=enabled, KOVA_CGU_COUNT="4")
            subprocess.run([KOVA, "build", source, opt, "--backend=llvm", "--verify-llvm",
                            f"--keep-obj={archive}", "-o", self.exe], env=env, check=True, timeout=240)
            subprocess.run([self.exe], check=True, timeout=240)
            members = subprocess.check_output([ar, "t", archive], timeout=240).splitlines()
            # macOS ar also lists the archive's symbol table.
            members = [m for m in members if not m.startswith(b"__.SYMDEF")]
            self.assertGreaterEqual(len(members), 4)
            for member in members:
                obj = subprocess.check_output([ar, "p", archive, member], timeout=240)
                if opt == "--release" and enabled == "1":
                    dump = subprocess.check_output([analyzer, "-dump", "-"], input=obj, timeout=240)
                    self.assertIn(b"<GLOBALVAL_SUMMARY_BLOCK ", dump)
                else:
                    self.assertFalse(obj.startswith((b"BC\xc0\xde", b"\xde\xc0\x17\x0b")))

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
        for name, align in (("packed_slice", 1), ("aligned_slice", 8), ("window", 1)):
            with self.subTest(name=name):
                self.assertRegex(body(ir, name),
                                 r"(%\d+) = getelementptr inbounds i64, [^\n]+\n"
                                 rf"\s*%\d+ = load i64, ptr \1, align {align}\b")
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
        for fn in (make, forward, body(ir, "wrap"), body(ir, "build_big")):
            self.assertNotRegex(fn, r"llvm\.mem(cpy|move)|load \[10 x i64\]|alloca %struct.Big")
            self.assertNotIn("alloca [10 x i64]", fn)
        # Package ABI rewriting and direct DPS use different SSA names.
        # Follow the actual sret parameter through construction and forwarding.
        def destination(fn):
            slot = re.search(r"sret\(\[10 x i64\]\)[^,%\n]*(%[\w.]+),", fn.splitlines()[0])
            self.assertIsNotNone(slot)
            return slot[1]

        self.assertIn(f"getelementptr inbounds [10 x i64], ptr {destination(make)},", make)
        self.assertRegex(forward, rf"call void @kova_fn_make_large\(.*{re.escape(destination(forward))},")
        self.assertEqual(main.count("alloca [10 x i64]"), 1)
        self.assertNotRegex(main, r"llvm\.mem(cpy|move)|load \[10 x i64\]")


if __name__ == "__main__":
    unittest.main()
