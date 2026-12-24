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


from migrated_l3.compiler_sidecar import stage_distribution_compiler


KOVA = Path(sys.argv.pop(1)).resolve()
ROOT = Path(__file__).resolve().parents[1]


class CompilerOpts(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.source = self.root / "main.kova"

    def kova(self, *args, env=None, compiler=KOVA):
        standard_library = str(ROOT / "std")
        compile_env = {**os.environ, "KEEL_STD_DIR": standard_library, "KOVA_STD_DIR": standard_library}
        if env is not None:
            compile_env.update(env)
        result = subprocess.run([compiler, *args], cwd=self.root, capture_output=True,
                                text=True, timeout=120, env=compile_env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def function_ir(self, ir, name):
        definition = re.search(rf"^define [^\n]* @kova_fn_{name}\(.*?^}}", ir, re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(definition, name)
        return definition[0]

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
    assert_eq(builtin.align_of[u16](), 2)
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
        distribution = self.root / "distribution"
        compiler = stage_distribution_compiler(KOVA, distribution)
        std = distribution / "std"
        prelude = std / "io" / "io.kova"
        prelude.parent.mkdir(parents=True)
        prelude.write_text("""
package std.io
import std.unused_dependency
@no_suspend
extern "C" fn keel_eprintln(message: String)
fn unrelated() { let braces = "{eprintln}" }
@inline(.never)
@no_suspend
@io
pub fn eprintln(message: String) { unsafe { keel_eprintln(message) } }
""")
        self.source.write_text('fn main() { eprintln("outline prelude") }\n')
        env = {"KEEL_STD_DIR": str(std), "KOVA_STD_DIR": str(std)}
        ir = self.kova("check", self.source, "--emit-llvm", "--opt=0", env=env, compiler=compiler)
        declaration = next(line for line in ir.splitlines()
                           if line.startswith("define ") and '@"kova_fn_$export.std.io.eprintln"(' in line)
        attributes = declaration.split("#", 1)[1].split()[0]
        self.assertRegex(ir, rf"attributes #{attributes} = .*\bnoinline\b")
        self.assertNotIn("kova_fn_unrelated", ir)

    def test_hot_warm_cold_llvm_definition_order(self):
        distribution = self.root / "distribution"
        compiler = stage_distribution_compiler(KOVA, distribution)
        std = distribution / "std"
        std.mkdir()
        source = std / "order.kova"
        source.write_text("""
@cold
fn slow(x: u32) -> u32 { return x ^ 3 }
fn middle(x: u32) -> u32 { return x ^ 2 }
@hot
fn fast(x: u32) -> u32 { return x ^ 1 }
fn main() { assert_eq(fast(middle(slow(42))), 42) }
""")
        env = {"KEEL_STD_DIR": str(std), "KOVA_STD_DIR": str(std)}
        ir = self.kova("check", source, "--emit-llvm", "--opt=2", env=env, compiler=compiler)
        definitions = [line for line in ir.splitlines() if line.startswith("define ")]
        positions = [next(i for i, line in enumerate(definitions) if f"@kova_fn_{name}(" in line)
                     for name in ("fast", "middle", "slow")]
        self.assertEqual(positions, sorted(positions))

    def test_modal_temporary_keeps_observable_manager_allocations(self):
        self.source.write_text("""
import std.mem.{ByteSize, MemManager, QuotaArenaMgr}
@repr(align: 32)
struct Point { x: i64 }
fn field_read(x: i64) -> i64 { return (new Point { x: x }).x }
fn reference_return(x: i64) -> ref Point { return new Point { x: x } }
fn main() {
    assert_eq(field_read(42), 42)
    assert_eq(reference_return(17).x, 17)
    let quota = QuotaArenaMgr.create(ByteSize.b(512))
    defer { unsafe { quota.destroy() } }
    with (mem: quota) { assert_eq(field_read(19), 19) }
    assert(quota.used_bytes() > 0)
}
""")
        ir = self.kova("check", self.source, "--emit-llvm", "--opt=2")
        temporary = next(part for part in ir.split("\ndefine ") if
                         "@kova_fn_field_read(" in part.splitlines()[0])
        escaping = next(part for part in ir.split("\ndefine ") if
                        "@kova_fn_reference_return(" in part.splitlines()[0])
        self.assertIn("@keel_mem_has_scoped_arena()", temporary)
        self.assertIn("@keel_arena_alloc(", temporary)
        self.assertIn("@keel_arena_alloc(", escaping)
        self.assertNotIn("@keel_mem_has_scoped_arena()", escaping)
        output = self.root / ("app.exe" if platform.system() == "Windows" else "app")
        self.kova("build", self.source, "--release", "-o", output)
        subprocess.run([output], check=True, timeout=30)

    @unittest.skipUnless(platform.system() in ("Darwin", "Linux"), "native release CGU cache")
    def test_stackless_spawn_uses_reusable_cgus(self):
        fixture = ROOT / "tests" / "fixtures" / "coro_stackless_demo.kova"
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
fn cast32(x: u32, k: i64) -> u32 { return (x >> builtin.lossy_to[u32](k)) | (x << builtin.lossy_to[u32](32 - k)) }
fn signed(x: i64, k: i64) -> i64 { return (x << k) | (x >> (64 - k)) }
comptime fn constant_rotate() -> u32 { let value: u32 = 0x80000001; return builtin.rotr(value, 33) }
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
        self.assertIn("ashr", self.function_ir(ir, "signed"))
        output = self.root / ("app.exe" if platform.system() == "Windows" else "app")
        self.kova("build", self.source, "--release", "-o", output)
        subprocess.run([output], check=True, timeout=30)

    def test_shift_or_still_traps_at_zero_width_and_narrowing_overflow(self):
        self.source.write_text("""
extern "C" fn keel_argc() -> i64
fn direct(x: u64, k: u64) -> u64 { return (x << k) | (x >> (64 - k)) }
fn narrow(x: u32, k: i64) -> u32 { return (x >> builtin.lossy_to[u32](k)) | (x << builtin.lossy_to[u32](32 - k)) }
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

    def test_mixed_shift_counts(self):
        self.source.write_text("""
extern "C" fn keel_argc() -> i64
fn left(count: u64) -> u8 { return 1u8 << count }
fn right(count: i64) -> u8 { return 128u8 >> count }
fn main() {
    let argc = unsafe { keel_argc() }
    if argc == 1 { assert_eq(left(256u64), 1u8) }
    else { assert_eq(right(-256), 128u8) }
}
""")
        output = self.root / ("app.exe" if platform.system() == "Windows" else "app")
        self.kova("build", self.source, "--release", "-o", output)
        for args in ([], ["negative"]):
            trapped = subprocess.run([output, *args], capture_output=True, text=True, timeout=30)
            self.assertNotEqual(trapped.returncode, 0)
            self.assertIn("shift count out of bounds", trapped.stderr)

    def test_integer_literal_diagnostics(self):
        for expr in ("256u8", "128i8", "-129i8", "0x10000000000000000u64", "0x80000000000000000000000000000000i128"):
            with self.subTest(expr=expr):
                self.source.write_text(f"fn main() {{ let n = {expr} }}\n")
                result = subprocess.run([KOVA, "check", self.source], cwd=self.root,
                                        capture_output=True, text=True, timeout=120)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("integer literal out of range", result.stdout + result.stderr)

    def test_integer_pattern_diagnostics(self):
        for pattern, diagnostic in (
            ("3u7", "invalid integer suffix `u7`"),
            ("-3i7", "invalid integer suffix `i7`"),
            ("256u8", "integer literal out of range"),
            ("-129i8", "integer literal out of range"),
            ("-1u8", "integer literal out of range"),
        ):
            with self.subTest(pattern=pattern):
                self.source.write_text(
                    f"fn main() {{ let n = match 3 {{ {pattern} => 1, _ => 0 }} }}\n"
                )
                result = subprocess.run([KOVA, "check", self.source], cwd=self.root,
                                        capture_output=True, text=True, timeout=120)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(diagnostic, result.stdout + result.stderr)

    def test_contextual_integer_diagnostics(self):
        for expr in ("255 + 1", "(255 + 1) - 1", "0 + (255 + 1)"):
            with self.subTest(expr=expr):
                self.source.write_text(f"const X: u8 = {expr}\nfn main() {{}}\n")
                result = subprocess.run([KOVA, "check", self.source], cwd=self.root,
                                        capture_output=True, text=True, timeout=120)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("integer overflow in constant addition", result.stdout + result.stderr)

    def test_boolean_complement_diagnostics(self):
        for operand in ("true", "false", "(1 == 1)", "!false", "FLAG"):
            for body in ("fn main() { let x = ~%s }", "const X = ~%s\nfn main() {}",
                         "fn main() { let a: [(~%s & 3u8)]i64 = [1, 2] }"):
                with self.subTest(operand=operand, body=body):
                    self.source.write_text("const FLAG = true\n" + body % operand + "\n")
                    result = subprocess.run([KOVA, "check", self.source], cwd=self.root,
                                            capture_output=True, text=True, timeout=120)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("bitwise complement requires an integer operand", result.stdout + result.stderr)

    def test_constant_integer_diagnostics(self):
        for expr, diagnostic in (
            ("(255u8 + 1u8) - 255u8", "integer overflow in constant addition"),
            ("(0u8 - 1u8) + 2u8", "integer overflow in constant subtraction"),
            ("(64i8 * 2i8) - 127i8", "integer overflow in constant multiplication"),
            ("(-128i8 / -1i8) - 127i8", "integer overflow in constant division"),
            ("256u8", "integer literal out of range"),
            ("128i8", "integer literal out of range"),
            ("(1u8 + 2u16)", "incompatible integer types"),
            ("(1u8 & 1u16)", "incompatible integer types"),
            ("(1i8 == 1u8)", "incompatible integer types"),
            ("3u7", "invalid integer suffix `u7`"),
            ("(3u7)", "invalid integer suffix `u7`"),
        ):
            with self.subTest(expr=expr):
                self.source.write_text(f"fn main() {{ let a: [{expr}]i64 = [1] }}\n")
                result = subprocess.run([KOVA, "check", self.source], cwd=self.root,
                                        capture_output=True, text=True, timeout=120)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(diagnostic, result.stdout + result.stderr)

    def test_counted_loops_elide_checks_for_fixed_arrays_and_slices(self):
        self.source.write_text("""
fn fixed(data: [4]u64) -> u64 {
    let mut total: u64 = 0
    for i in 0..4 { total = total.wrapping_add(data[i]) }
    return total
}
fn range(data: []u64) -> u64 {
    let mut total: u64 = 0
    let n = data.len()
    for i in 0..n { total = total.wrapping_add(data[i]) }
    return total
}
fn counted(data: []u64) -> u64 {
    let mut i: i64 = 0
    let mut total: u64 = 0
    while i < data.len() {
        total = total.wrapping_add(data[i])
        i += 1
    }
    return total
}
fn main() {
    let data: [4]u64 = [3, 5, 7, 11]
    assert_eq(fixed(data), 26)
    assert_eq(range(data[0..4]), 26)
    assert_eq(counted(data[0..4]), 26)
    assert_eq(range(data[0..0]), 0)
    assert_eq(counted(data[0..0]), 0)
}
""")
        ir = self.kova("check", self.source, "--emit-llvm", "--opt=0")
        for name in ("fixed", "range", "counted"):
            body = self.function_ir(ir, name)
            self.assertIn("getelementptr inbounds", body)
            self.assertIn("add nsw i64", body)
            self.assertNotIn("@keel_trap_with_kind", body)
        output = self.root / ("app.exe" if platform.system() == "Windows" else "app")
        self.kova("build", self.source, "--release", "-o", output)
        subprocess.run([output], check=True, timeout=30)

    def test_bounds_checks_survive_unproven_loops(self):
        cases = [
            ("negative", "let mut i = -1; while i < data.len() { return data[i] }; return 0"),
            ("shortened", """
                let mut slice = data
                let n = slice.len()
                for i in 0..n { slice = data[0..0]; return slice[i] }
                return 0
            """),
            ("step", """
                let mut i = 0
                while i < data.len() { i += 2; return data[i] }
                return 0
            """),
            ("nonmonotone", """
                let mut i = 0
                while i < data.len() { i -= 1; return data[i] }
                return 0
            """),
            ("unrelated_bound", "for i in 0..n { if i > 0 { return data[i] } }; return 0"),
            ("out_of_range_constant", "for i in 0..data.len() { return data[1] }; return 0"),
        ]
        definitions = [f"fn {name}(data: []i64, n: i64) -> i64 {{ {body} }}" for name, body in cases]
        dispatch = [f"if argc == {i + 1} {{ return {name}(data, 2) }}"
                    for i, (name, _) in enumerate(cases)]
        self.source.write_text("\n".join([
            'extern "C" fn keel_argc() -> i64',
            *definitions,
            "fn main() -> i64 {",
            "let data: []i64 = [17]",
            "let argc = unsafe { keel_argc() }",
            *dispatch,
            "return 0",
            "}",
        ]))
        ir = self.kova("check", self.source, "--emit-llvm", "--opt=0")
        for name, _ in cases:
            self.assertIn("@keel_trap_with_kind(i32 2", self.function_ir(ir, name))
        output = self.root / ("app.exe" if platform.system() == "Windows" else "app")
        self.kova("build", self.source, "--release", "-o", output)
        for i, (name, _) in enumerate(cases):
            with self.subTest(name=name):
                trapped = subprocess.run([output, *(["extra"] * i)], capture_output=True, text=True, timeout=30)
                self.assertNotEqual(trapped.returncode, 0)
                self.assertIn("slice index out of bounds", trapped.stderr)


if __name__ == "__main__":
    unittest.main()
