"""Exercise optimization modules through the public compiler driver."""

import json
import os
import platform
from pathlib import Path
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
                           if line.startswith("define ") and "@keel_fn_eprintln(" in line)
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


if __name__ == "__main__":
    unittest.main()
