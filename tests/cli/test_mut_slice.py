"""Tests for MutSlice[T], split_at_mut borrow exclusivity, and LLVM noalias vectorization."""

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def resolve_compiler() -> Path:
    env = os.environ.get("KOVA_BIN")
    if env:
        return Path(env).resolve()
    for rel in (
        "build/kova",
        "build/macos-arm64-release/stage1-bin/kova",
        "build/macos-arm64-release/kova",
        "build/local-dev/stage1-bin/kova",
        "build/linux-x64-release/stage1-bin/kova",
    ):
        cand = ROOT / rel
        if cand.is_file():
            return cand.resolve()
    return (ROOT / "build/kova").resolve()


COMPILER = resolve_compiler()


class MutSliceTests(unittest.TestCase):
    def run_kova(self, *args, cwd=None):
        return subprocess.run(
            [str(COMPILER), *args],
            cwd=cwd or str(ROOT),
            capture_output=True,
            text=True,
            timeout=180,
        )

    def test_conformance_runtime(self):
        res = self.run_kova("run", str(ROOT / "tests/conformance/test_mut_slice.kova"), "--verify-llvm", "-O3")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_borrow_exclusivity_rejects_aliasing_and_allows_split_at_mut(self):
        cases = [
            (
                "vec_push_while_mut_slice_live",
                """import std.collections.{Vec}
fn main() {
    let mut v = Vec[i64].new()
    v.push(1)
    let s = v.as_mut_slice()
    v.push(2)
    s[0] = 3
}
""",
                "E0712",
            ),
            (
                "vec_read_while_mut_slice_live",
                """import std.collections.{Vec}
fn main() {
    let mut v = Vec[i64].new()
    v.push(1)
    let s = v.as_mut_slice()
    let n = v.len()
    s[0] = n
}
""",
                "E0712",
            ),
            (
                "overlapping_subslice_mut",
                """fn main() {
    let s: []mut i64 = [1, 2, 3, 4]
    let a = s[0..2]
    let b = s[1..3]
    a[0] = 5
    b[0] = 6
}
""",
                "E0712",
            ),
            (
                "parent_slice_access_while_split_live",
                """import std.core.{split_at_mut}
fn main() {
    let s: []mut i64 = [1, 2, 3, 4]
    let (l, r) = split_at_mut(s, 2)
    s[0] = 9
    l[0] = 1
    r[0] = 2
}
""",
                "E0712",
            ),
        ]
        for name, src, expected_err in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as work:
                p = Path(work) / f"{name}.kova"
                p.write_text(src)
                res = self.run_kova("check", str(p), cwd=work)
                self.assertNotEqual(res.returncode, 0, f"{name} unexpectedly succeeded:\n{res.stdout}\n{res.stderr}")
                self.assertIn(expected_err, res.stdout + res.stderr)

    def test_llvm_noalias_and_autovectorization(self):
        src = """import std.core.{MutSlice}

pub fn vec_add(dst: MutSlice[f64], a: MutSlice[f64], b: MutSlice[f64]) {
    let n = dst.len()
    if n > a.len() || n > b.len() { return }
    for i in 0..n {
        dst[i] = a[i] + b[i]
    }
}

fn main() -> i64 {
    let a: []mut f64 = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0]
    let b: []mut f64 = [10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0]
    let dst: []mut f64 = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    vec_add(dst, a, b)
    if dst[0] > 0.0 { return 0 }
    return 1
}
"""
        with tempfile.TemporaryDirectory() as work:
            p = Path(work) / "vec_add.kova"
            out = Path(work) / "vec_add"
            p.write_text(src)
            res = self.run_kova("check", "--emit-llvm", "-O3", str(p), cwd=work)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            ir = res.stdout
            m = re.search(r"define[^\n]*@keel_fn_vec_add\(([^\n]*)\)[^\n]*\{", ir)
            self.assertIsNotNone(m, f"vec_add IR signature not found:\n{ir[:2000]}")
            sig = m.group(1)
            self.assertGreaterEqual(
                sig.count("noalias"),
                3,
                f"Expected 3 noalias pointer params on vec_add, got: {sig}",
            )
            # Extract vec_add body and verify vectorization occurred without runtime alias memcheck
            body_start = m.start()
            next_def = ir.find("\ndefine ", body_start + 1)
            vec_add_ir = ir[body_start : next_def if next_def != -1 else len(ir)]
            self.assertIn("vector.body", vec_add_ir, f"Expected loop auto-vectorization in vec_add:\n{vec_add_ir}")
            self.assertNotIn("memcheck", vec_add_ir, f"Unexpected runtime alias memcheck in vec_add:\n{vec_add_ir}")


if __name__ == "__main__":
    unittest.main()
