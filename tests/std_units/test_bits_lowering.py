"""Check scalar lowering before LLVM can recognize or fold bit patterns."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = os.environ.get("KOVA_BIN") or ROOT / "build/kova"


def emit_ir(package):
    source = ROOT / "std" / package / f"{package}.kova"
    with tempfile.TemporaryDirectory() as cache:
        result = subprocess.run(
            [COMPILER, "check", source, "--backend=llvm", "--opt=0",
             "--emit-llvm", "--verify-llvm", f"--global-cache-dir={cache}"],
            cwd=ROOT, capture_output=True, text=True, timeout=300,
        )
    if result.returncode:
        raise AssertionError(result.stderr[-4000:])
    return result.stdout


def function_body(ir, name):
    match = re.search(rf'(?ms)^define [^\n]*@[^\n(]*__{name}"?\([^\n]*\n(.*?)^}}', ir)
    if not match:
        raise AssertionError(f"Missing IR definition for {name}")
    return match[1]


class ScalarLowering(unittest.TestCase):
    def test_unsigned_intrinsics(self):
        ir = emit_ir("bits")
        operations = {
            "count_ones": "ctpop",
            "leading_zeros": "ctlz",
            "trailing_zeros": "cttz",
            "rotate_left": "fshl",
            "rotate_right": "fshr",
            "byte_swap": "bswap",
        }
        for width in (8, 16, 32, 64):
            for operation, intrinsic in operations.items():
                with self.subTest(width=width, operation=operation):
                    body = function_body(ir, f"{operation}_u{width}")
                    if intrinsic == "bswap" and width == 8:
                        self.assertNotIn("call ", body)
                        continue
                    call = rf"call i{width} @llvm\.{intrinsic}\.i{width}\("
                    if intrinsic in ("ctlz", "cttz"):
                        call += r"[^\n]*, i1 false\)"
                    self.assertRegex(body, call)

    def test_unaligned_window(self):
        body = function_body(emit_ir("bytes"), "bytes_read_u64_window")
        self.assertRegex(body, r"load i64, ptr [^,\n]+, align 1\b")


if __name__ == "__main__":
    unittest.main()
