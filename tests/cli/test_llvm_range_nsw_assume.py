# verify_cmd: cmake --build "${KOVA_BUILD_DIR:-build-t2}" --target kova && ctest --test-dir "${KOVA_BUILD_DIR:-build-t2}" -R '^kova_llvm_range_nsw_assume$' --no-tests=error --output-on-failure
"""Check the bridge's proof conditions before optimization and execute both modes."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


SOURCE = """
enum Shade { Red, Green, Blue }
@repr(.u8)
enum Code { Low = 5, High = 90 }
fn tags(b: bool) -> i64 {
    let s = Shade.Green
    let x: i64 = match s { Shade.Red => 1, Shade.Green => 2, Shade.Blue => 3 }
    let opt: Option[bool] = Some(b)
    let y: i64 = match opt { Some(v) => if v { 4 } else { 5 }, None => 6 }
    let c = Code.High
    let z: i64 = match c { Code.Low => 7, Code.High => 8 }
    let r: Result[i64, i64] = Ok(x + y + z)
    return match r { Ok(v) => v, Err(e) => e }
}
fn sum(s: []i64, start: i64, n: i64) -> i64 {
    let part = s[start..n]
    let mut a: i64 = 0
    for i in 0..part.len() { a += part[i] }
    return a
}
fn edges(lo: u8, hi: u8) -> i64 {
    let mut a: i64 = 0
    for i in lo..=hi { a += 1 }
    return a
}
fn absent() -> bool {
    let opt: Option[Shade] = None
    return opt.is_none()
}
fn incoming(s: Shade, v: Option[bool]) -> bool {
    return match s { Shade.Green => v.is_none(), _ => false }
}
fn signed_edges(lo: i8, hi: i8) -> i64 {
    let mut a: i64 = 0
    for i in lo..=hi { a += 1 }
    return a
}
fn arithmetic(x: u8) -> bool {
    let wrapped = x.wrapping_add(1u8)
    let checked: Option[u8] = builtin.checked_add(x, 1u8)
    return wrapped == 0u8 && checked.is_none()
}
fn repeated(n: i64) -> i64 {
    let a: [8]i64 = [n; 8]
    return a[7]
}
fn main() -> i64 {
    let s: []i64 = [1, 2, 3]
    if tags(true) != 14 || tags(false) != 15 { return 1 }
    if sum(s, 0, 3) != 6 || sum(s, 0, 0) != 0 || sum(s, 1, 3) != 5 { return 2 }
    if edges(0, 255) != 256 || edges(255, 254) != 0 { return 3 }
    if signed_edges(126, 127) != 2 { return 4 }
    if !arithmetic(255) || !incoming(Shade.Green, None) { return 5 }
    if repeated(7) != 7 || !absent() { return 6 }
    return 0
}
"""


class RangeLowering(unittest.TestCase):
    def test_ranges_and_steps(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "ranges.kova"
            src.write_text(SOURCE, encoding="utf-8")
            exe = Path(tmp) / ("ranges.exe" if os.name == "nt" else "ranges")

            def run(*args):
                proc = subprocess.run(args, cwd=tmp, encoding="utf-8", capture_output=True, timeout=240)
                self.assertEqual(proc.returncode, 0, f"{args}\n{proc.stderr}\n{proc.stdout}")
                return proc.stdout

            kova = Path(os.environ.get("KOVA_BIN", "build/kova")).resolve()
            ir = run(kova, "check", src, "--opt=0", "--emit-llvm", "--verify-llvm")

            def body(name):
                start = ir.index(f"@kova_fn_{name}(")
                return ir[start:ir.index("\n}", start)]

            tags = body("tags")
            self.assertIn("load %enum.Code,", tags)
            self.assertIn("load { i1, i64, i64 }", tags)
            self.assertNotRegex(ir, r"load i1,.*!range")
            self.assertNotIn("!range", body("incoming"))
            ranges = re.findall(r"load i8,.*!range (![0-9]+)", tags)
            self.assertEqual(len(ranges), 2, tags)
            for node in ranges:
                self.assertIn(node + " = !{i8 0, i8 3}", ir)
            niche = re.search(r"load i8,.*!range (![0-9]+)", body("absent"))
            self.assertIsNotNone(niche, body("absent"))
            self.assertIn(niche[1] + " = !{i8 0, i8 4}", ir)
            loop = body("sum")
            self.assertIn("add nsw i64", loop)
            self.assertIn("sub nuw nsw i64", loop)
            self.assertEqual(loop.count("call void @llvm.assume("), 1, loop)
            self.assertIn("add nuw i8", body("edges"))
            self.assertIn("add nsw i8", body("signed_edges"))
            self.assertRegex(body("repeated"), r"add nuw nsw i(?:32|64)")
            self.assertIn("add i8", body("arithmetic"))
            self.assertIn("@llvm.uadd.with.overflow.i8", body("arithmetic"))
            for opt in ("--opt=0", "--opt=2"):
                with self.subTest(opt=opt):
                    run(kova, "build", src, opt, "--verify-llvm", "-o", exe)
                    run(exe)


if __name__ == "__main__":
    unittest.main()
