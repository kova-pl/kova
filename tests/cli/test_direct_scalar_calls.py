"""AArch64 parallel scalar argument moves and immediate call results."""
import os
from pathlib import Path
import platform
import subprocess
import tempfile
import unittest


SOURCE = """
fn pair(a: i64, b: i64) -> i64 { return a * 10 + b }
fn triple(a: i64, b: i64, c: i64) -> i64 { return a * 100 + b * 10 + c }
fn diff(a: f64, b: f64) -> f64 { return a - b }
@export("swap_pair")
pub fn swap_pair(a: i64, b: i64) -> i64 { return pair(b, a) }
@export("rotate_three")
pub fn rotate_three(a: i64, b: i64, c: i64) -> i64 { return triple(c, a, b) }
@export("swap_float")
pub fn swap_float(a: f64, b: f64) -> f64 { return diff(b, a) }
fn repeat(a: i64, b: i64) -> i64 { return triple(b, a, b) }
fn live(a: i64, b: i64) -> i64 {
    let t = pair(b, a)
    return pair(t, pair(a, b)) + a
}
fn main() {
    print_i64(swap_pair(2, 7))
    print_i64(rotate_three(2, 7, 4))
    print_i64(repeat(2, 7))
    print_i64(live(2, 7))
    if swap_float(2.5, 9.0) == 6.5 { print_i64(1) }
}
"""


@unittest.skipUnless(platform.system() == "Darwin" and platform.machine() == "arm64",
                     "native Darwin arm64")
class ScalarCalls(unittest.TestCase):
    def test_permutations(self):
        compiler = os.environ.get("KOVA_BIN", "build/kova")
        with tempfile.TemporaryDirectory() as folder:
            src = Path(folder) / "cycles.kova"
            src.write_text(SOURCE)
            obj = src.with_suffix(".o")
            for backend in ("direct-strict", "llvm"):
                exe = src.with_name(backend)
                cmd = [compiler, "build", src, "--backend=" + backend, "-o", exe]
                if backend == "direct-strict":
                    cmd += ["--keep-obj", obj]
                subprocess.run(cmd, check=True, timeout=240)
                self.assertEqual(subprocess.check_output([exe], timeout=10), b"72\n427\n727\n749\n1\n")
            asm = subprocess.check_output(["otool", "-tv", obj], text=True)
            for name, scratch in (("swap_pair", "x17"), ("rotate_three", "x17"), ("swap_float", "d31")):
                body = asm.split("_" + name + ":\n", 1)[1].split("\tret", 1)[0]
                self.assertIn(scratch, body)
                self.assertIn("\tbl\t", body)
                self.assertNotRegex(body, r"\b(str|ldr|stur|ldur)\b")


if __name__ == "__main__":
    unittest.main()
