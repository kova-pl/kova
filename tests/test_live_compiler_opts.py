"""Exercise optimization modules through the public compiler driver."""

import json
import os
import platform
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


KOVA = Path(sys.argv.pop(1)).resolve()
ROOT = Path(__file__).resolve().parents[1]


class CompilerOpts(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.source = self.root / "main.keel"

    def kova(self, *args, env=None):
        standard_library = str(ROOT / "std")
        compile_env = {**os.environ, "KEEL_STD_DIR": standard_library, "KOVA_STD_DIR": standard_library}
        if env is not None:
            compile_env.update(env)
        result = subprocess.run([KOVA, *args], cwd=self.root, capture_output=True,
                                text=True, timeout=120, env=compile_env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_native_scalar_and_wasm_pointer_layout(self):
        triple = {
            ("Darwin", "arm64"): "arm64-apple-darwin",
            ("Linux", "aarch64"): "aarch64-unknown-linux-gnu",
            ("Linux", "x86_64"): "x86_64-unknown-linux-gnu",
            ("Windows", "AMD64"): "x86_64-pc-windows-msvc",
        }.get((platform.system(), platform.machine()))
        if triple is None:
            self.skipTest("native ABI outside the scalar layout table")
        source = """
comptime fn verify() -> Result[i64, String] {
    if std.meta.align_of[u64]() != 8 || std.meta.size_of[usize]() != WORD_BYTES {
        return Err("unexpected scalar layout")
    }
    return Ok(WORD_BYTES)
}
const VERIFIED = comptime verify()
fn main() {
    assert_eq(VERIFIED, WORD_BYTES)
    assert_eq(alignof[u16](), 2)
}
"""
        self.source.write_text(source.replace("WORD_BYTES", "8"))
        self.kova("check", self.source, "--target=" + triple)
        output = self.root / ("app.exe" if platform.system() == "Windows" else "app")
        self.kova("build", self.source, "--target=" + triple, "-o", output)
        subprocess.run([output], check=True, timeout=30)
        self.source.write_text(source.replace("WORD_BYTES", "4"))
        self.kova("check", self.source, "--target=wasm32-unknown-unknown")

    def test_outline_projects_implicit_prelude_with_attributes(self):
        std = self.root / "std"
        prelude = std / "io" / "io.keel"
        prelude.parent.mkdir(parents=True)
        prelude.write_text("""
package std.io
import std.unused_dependency
@no_suspend
extern "C" fn keel_eprintln(message: String)
fn unrelated() { let braces = "{eprintln}" }
@inline(.never)
@no_suspend
pub fn eprintln(message: String) { unsafe { keel_eprintln(message) } }
""")
        self.source.write_text('fn main() { eprintln("outline prelude") }\n')
        env = {"KEEL_STD_DIR": str(std), "KOVA_STD_DIR": str(std)}
        ir = self.kova("check", self.source, "--emit-llvm", "--opt=0", env=env)
        declaration = next(line for line in ir.splitlines()
                           if line.startswith("define ") and '@"keel_fn_$export.std.io.eprintln"(' in line)
        attributes = declaration.split("#", 1)[1].split()[0]
        self.assertRegex(ir, rf"attributes #{attributes} = .*\bnoinline\b")
        self.assertNotIn("keel_fn_unrelated", ir)

    def test_hot_warm_cold_llvm_definition_order(self):
        self.source.write_text("""
@cold
fn slow(x: u32) -> u32 { return x ^ 3 }
fn middle(x: u32) -> u32 { return x ^ 2 }
@hot
fn fast(x: u32) -> u32 { return x ^ 1 }
fn main() { assert_eq(fast(middle(slow(42))), 42) }
""")
        ir = self.kova("check", self.source, "--emit-llvm", "--opt=2")
        definitions = [line for line in ir.splitlines() if line.startswith("define ")]
        positions = [next(i for i, line in enumerate(definitions) if f"@keel_fn_{name}(" in line)
                     for name in ("fast", "middle", "slow")]
        self.assertEqual(positions, sorted(positions))

    def test_modal_temporary_keeps_observable_manager_allocations(self):
        self.source.write_text("""
import std.mem.{MemManager, QuotaArenaMgr}
struct Point { x: i64 }
@inline(.never)
fn field_read(x: i64) -> i64 { return (new Point { x: x }).x }
@inline(.never)
fn reference_return(x: i64) -> ref Point { return new Point { x: x } }
fn main() {
    assert_eq(field_read(42), 42)
    assert_eq(reference_return(17).x, 17)
    let quota = QuotaArenaMgr.create(512)
    defer { unsafe { quota.destroy() } }
    with (mem: quota) { assert_eq(field_read(19), 19) }
    assert(quota.used_bytes() > 0)
}
""")
        ir = self.kova("check", self.source, "--emit-llvm", "--opt=2")
        temporary = next(part for part in ir.split("\ndefine ") if
                         "@keel_fn_field_read(" in part.splitlines()[0])
        escaping = next(part for part in ir.split("\ndefine ") if
                        "@keel_fn_reference_return(" in part.splitlines()[0])
        self.assertIn("@keel_mem_has_scoped_arena()", temporary)
        self.assertIn("@keel_arena_alloc(", temporary)
        self.assertIn("@keel_arena_alloc(", escaping)
        self.assertNotIn("@keel_mem_has_scoped_arena()", escaping)
        output = self.root / ("app.exe" if platform.system() == "Windows" else "app")
        self.kova("build", self.source, "--release", "-o", output)
        subprocess.run([output], check=True, timeout=30)

    @unittest.skipUnless(platform.system() in ("Darwin", "Linux"), "native release CGU cache")
    def test_stackless_spawn_uses_reusable_cgus(self):
        fixture = ROOT / "tests" / "fixtures" / "coro_stackless_demo.keel"
        self.source.write_text(fixture.read_text())
        output = self.root / "app"
        env = {"KEEL_CGU_COUNT": "4", "KEEL_CGU_CACHE": "1"}
        args = ["build", self.source, "--release", "--coro-mode=stackless", "--timings",
                "--json", "--global-cache-dir", self.root / "cache", "-o", output]
        cold = json.loads(self.kova(*args, env=env))
        self.assertGreater(cold["cgu_total"], 1)
        result = subprocess.run([output], check=True, capture_output=True, text=True, timeout=30)
        self.assertRegex(result.stderr, r"stackless spawned=[1-9]\d* suspends=[1-9]\d*")
        # Edit a non-coroutine function body. Unchanged shards can still link
        # against the edited object while keeping their transformed coroutines.
        self.source.write_text(self.source.read_text().replace('println("result="', 'println("sum="'))
        edited = json.loads(self.kova(*args, env=env))
        self.assertGreater(edited["cgu_hits"], 0)
        self.assertEqual(edited["cgu_misses"], 1)
        updated = subprocess.run([output], check=True, capture_output=True, text=True, timeout=30)
        self.assertEqual(updated.stdout, result.stdout.replace("result=", "sum="))

    def test_funnel_shift_intrinsics_and_rotation_results(self):
        self.source.write_text("""
fn left32(x: u32, k: u32) -> u32 { return builtin.rotl(x, k) }
fn right64(x: u64, k: u64) -> u64 { return x.rotr(k) }
fn left64(x: u64, k: u64) -> u64 { return (x << k) | (x >> (64 - k)) }
fn right32(x: u32, k: u32) -> u32 { return (x >> k) | (x << (32 - k)) }
fn fixed32(x: u32) -> u32 { return (x << 4) | (x >> 28) }
fn cast32(x: u32, k: i64) -> u32 { return (x >> (k as u32)) | (x << ((32 - k) as u32)) }
fn signed(x: i64, k: i64) -> i64 { return (x << k) | (x >> (64 - k)) }
comptime fn constant_rotate() -> u32 { return builtin.rotr(0x80000001 as u32, 33) }
const ROTATED = comptime constant_rotate()
fn main() {
    assert_eq(left32(0x80000001, 32), 0x80000001)
    assert_eq(right64(0x8000000000000001, 65), 0xc000000000000000)
    assert_eq(left64(0x8000000000000001, 1), 3)
    assert_eq(right32(0x80000001, 1), 0xc0000000)
    assert_eq(fixed32(0x80000001), 24)
    assert_eq(cast32(0x80000001, 4294967297), 0xc0000000)
    assert_eq(ROTATED, 0xc0000000)
}
""")
        ir = self.kova("check", self.source, "--emit-llvm", "--opt=0")
        for direction in ("fshl", "fshr"):
            for width in (32, 64):
                intrinsic = rf"@llvm\.{direction}\.i{width}\("
                self.assertEqual(len(re.findall(rf"(?m)^declare i{width} {intrinsic}", ir)), 1)
                self.assertRegex(ir, rf"call i{width} {intrinsic}")
        signed = re.search(r"^define [^\n]* @keel_fn_signed\(.*?^}", ir, re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(signed)
        self.assertIn("ashr", signed[0].split("@keel_fn_signed(", 1)[1])
        output = self.root / ("app.exe" if platform.system() == "Windows" else "app")
        self.kova("build", self.source, "--release", "-o", output)
        subprocess.run([output], check=True, timeout=30)

    def test_shift_or_still_traps_at_zero_width_and_narrowing_overflow(self):
        self.source.write_text("""
extern "C" fn keel_argc() -> i64
@inline(.never)
fn direct(x: u64, k: u64) -> u64 { return (x << k) | (x >> (64 - k)) }
@inline(.never)
fn narrow(x: u32, k: i64) -> u32 { return (x >> (k as u32)) | (x << ((32 - k) as u32)) }
fn main() {
    let argc = unsafe { keel_argc() }
    if argc == 1 { assert_eq(direct(42, 0), 0) }
    else if argc == 2 { assert_eq(direct(42, 64), 0) }
    else { assert_eq(narrow(42, -9223372036854775807), 0) }
}
""")
        output = self.root / ("app.exe" if platform.system() == "Windows" else "app")
        self.kova("build", self.source, "--release", "-o", output)
        for args, diagnostic in (([], "shift count out of bounds"),
                                 (["width"], "shift count out of bounds"),
                                 (["narrow", "overflow"], "arithmetic overflow")):
            trapped = subprocess.run([output, *args], capture_output=True, text=True, timeout=30)
            self.assertNotEqual(trapped.returncode, 0)
            self.assertIn(diagnostic, trapped.stderr)


if __name__ == "__main__":
    unittest.main()
