"""Verify bridge attributes before LLVM optimization and execute both ABI paths."""

import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
SOURCE = """package attrs
import rt.atomic.{atomic_load_u64, atomic_store_u64, atomic_fetch_add_u64}
import std.collections.{Vec}
extern "C" fn malloc(bytes: usize) -> *mut void
extern "C" fn free(memory: *mut void)
struct Triple { a: i64, b: i64, c: i64 }

@inline(never)
fn triple(x: i64) -> Triple { return Triple { a: x, b: 2, c: 3 } }
struct Big { a: i64, b: i64, c: i64, d: i64, e: i64, f: i64, g: i64, h: i64, i: i64 }

@inline(never)
pub fn make(x: i64) -> Big { return Big { a: x, b: 2, c: 3, d: 4, e: 5, f: 6, g: 7, h: 8, i: 9 } }

@inline(never)
pub fn take(v: Big) -> i64 { return v.a + v.f }

@inline(never)
pub fn bump(mut v: Big) { v.a += 1 }

@inline(never)
@no_alloc
pub fn identity(x: i64) -> i64 { return x }

@inline(never)
pub fn escape(p: *mut void) -> *mut void { return p }

@inline(never)
@no_alloc
pub fn release(p: *mut void) { unsafe { free(p) } }

@inline(never)
@no_suspend
pub fn sync(addr: usize) -> u64 {
    atomic_store_u64(addr, 40, .Release)
    return atomic_fetch_add_u64(addr, 2)
}

@inline(never)
pub fn count(n: i64) -> i64 {
    let mut i: i64 = 0
    while i < n { i += 1 }
    return i
}

@inline(never)
@no_alloc
pub fn dispose(move v: Vec[i64]) -> i64 { return v.len() }

fn main() -> i64 {
    let mut v = make(triple(identity(34)).a)
    bump(mut v)
    let p = unsafe { malloc(8) }
    assert(builtin.addr(p) != 0)
    let q = escape(p)
    assert(builtin.addr(q) == builtin.addr(p))
    assert(sync(builtin.addr(q)) == 40)
    assert(atomic_load_u64(builtin.addr(q), .Acquire) == 42)
    let mut values = Vec[i64].new()
    values.push(41)
    assert(dispose(move values) == 1)
    release(q)
    return take(v) + count(1)
}
"""


class LLVMAttrsEffects(unittest.TestCase):
    def function(self, ir, name):
        match = re.search(
            rf"^(define .*@kova_fn_attrs__{name}\(.* #(\d+).*\{{)\n([\s\S]*?)^\}}",
            ir, re.MULTILINE,
        )
        self.assertIsNotNone(match, name)
        header, group, body = match.groups()
        attrs = re.search(rf"^attributes #{group} = \{{ (.*) \}}", ir, re.MULTILINE)
        self.assertIsNotNone(attrs, header)
        return header, set(attrs[1].split()), body

    def check_slot(self, header, size, writable, aligned=True):
        self.assertRegex(header, r"captures\(none\)|\bnocapture\b")
        for attr in ("nonnull", f"dereferenceable({size})"):
            self.assertIn(attr, header)
        self.assertEqual("align 8" in header, aligned, header)
        self.assertEqual("writable" in header, writable, header)

    def check_unoptimized(self, ir):
        make, _, _ = self.function(ir, "make")
        self.assertIn("sret(", make)
        self.check_slot(make, 72, True, aligned=True)
        take, _, _ = self.function(ir, "take")
        self.assertIn("readonly", take)
        self.check_slot(take, 72, False, aligned=True)
        self.check_slot(self.function(ir, "bump")[0], 72, True, aligned=False)

        identity, effects, _ = self.function(ir, "identity")
        self.assertIn("returned", identity)
        self.assertTrue({"nofree", "nosync", "willreturn"} <= effects, effects)
        escape, _, _ = self.function(ir, "escape")
        self.assertIn("returned", escape)
        self.assertNotRegex(escape, r"captures\(none\)|nocapture|dereferenceable|writable")
        for name, operation in (("release", "@free("), ("dispose", "Vec.drop")):
            _, effects, body = self.function(ir, name)
            self.assertIn(operation, body)
            self.assertNotIn("nofree", effects)
        _, effects, body = self.function(ir, "sync")
        self.assertIn("atomicrmw add", body)
        self.assertNotIn("nosync", effects)
        self.assertNotIn("willreturn", self.function(ir, "count")[1])

    def test_attributes_and_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            src = Path(directory) / "attrs.kova"
            src.write_text(SOURCE, encoding="utf-8")
            for level in (0, 2):
                with self.subTest(level=level):
                    args = [src, "--backend=llvm", f"--opt={level}"]
                    result = subprocess.run([KOVA, "check", *args, "--emit-llvm"], cwd=ROOT,
                                            capture_output=True, encoding="utf-8", timeout=240)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    if level == 0:
                        self.check_unoptimized(result.stdout)
                    elif sys.platform != "win32":  # Native DPS is disabled on Windows.
                        triple, _, _ = self.function(result.stdout, "triple")
                        if "weak_odr" in triple:
                            # Package ABI keeps small aggregates direct across shards.
                            self.assertIn("%struct.Triple @kova_fn_attrs__triple(i64 ", triple)
                        else:
                            self.assertIn("sret(", triple)
                            self.check_slot(triple, 24, True)
                    exe = src.with_name(f"attrs{level}.exe")
                    subprocess.run([KOVA, "build", *args, "-o", exe], cwd=ROOT,
                                   check=True, encoding="utf-8", timeout=240)
                    run = subprocess.run([exe], capture_output=True, encoding="utf-8", timeout=240)
                    self.assertEqual((run.returncode, run.stdout, run.stderr), (42, "", ""))


if __name__ == "__main__":
    unittest.main()
