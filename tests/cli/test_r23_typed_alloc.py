"""LLVM backend regression tests for CBPIR_OP_TYPED_ALLOC signedness and pre-truncation bounds checks."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
TRAP_MSG = "typed allocation size out of range"

IR_FIXTURE = """pub fn alloc_u32_bytes(n: u32) -> i64 {
    return keel_typed_alloc_raw[u8](n)
}

pub fn alloc_u32_high_bit() -> i64 {
    return keel_typed_alloc_raw[u8](builtin.lossy_to[u32](2147483648))
}

pub fn alloc_i32_bytes(n: i32) -> i64 {
    return keel_typed_alloc_raw[u8](n)
}

pub fn alloc_u128_i64(n: u128) -> i64 {
    return keel_typed_alloc_raw[i64](n)
}

pub fn alloc_i128_i64(n: i128) -> i64 {
    return keel_typed_alloc_raw[i64](n)
}

pub fn alloc_i64_at_max() -> i64 {
    return keel_typed_alloc_raw[i64](1152921504606846975)
}

pub fn alloc_u8_at_max() -> i64 {
    return keel_typed_alloc_raw[u8](9223372036854775807)
}

pub fn alloc_i64_over_max() -> i64 {
    return keel_typed_alloc_raw[i64](1152921504606846976)
}

fn main() -> i64 {
    return 0
}
"""

TRAP_CASES = (
    (
        "u128_1_shl_64",
        """extern "C" fn keel_argc() -> i64
fn main() -> i64 {
    let one: u128 = builtin.lossy_to[u128](unsafe { keel_argc() })
    let count: u128 = one << 64
    return keel_typed_alloc_raw[u8](count)
}
""",
    ),
    (
        "i128_neg1",
        """extern "C" fn keel_argc() -> i64
fn main() -> i64 {
    let zero: i64 = unsafe { keel_argc() } - 1
    let count: i128 = builtin.lossy_to[i128](zero - 1)
    return keel_typed_alloc_raw[u8](count)
}
""",
    ),
    (
        "i128_neg_1_shl_64",
        """extern "C" fn keel_argc() -> i64
fn main() -> i64 {
    let one: i128 = builtin.lossy_to[i128](unsafe { keel_argc() })
    let zero: i128 = builtin.lossy_to[i128](0)
    let count: i128 = zero - (one << 64)
    return keel_typed_alloc_raw[u8](count)
}
""",
    ),
    (
        "i64_neg1",
        """extern "C" fn keel_argc() -> i64
fn main() -> i64 {
    let zero: i64 = unsafe { keel_argc() } - 1
    return keel_typed_alloc_raw[i64](zero - 1)
}
""",
    ),
    (
        "i32_neg1",
        """extern "C" fn keel_argc() -> i64
fn main() -> i64 {
    let zero: i64 = unsafe { keel_argc() } - 1
    let count: i32 = builtin.lossy_to[i32](zero - 1)
    return keel_typed_alloc_raw[u8](count)
}
""",
    ),
    (
        "i64_max_div_width_plus_1",
        """extern "C" fn keel_argc() -> i64
fn main() -> i64 {
    let zero: i64 = unsafe { keel_argc() } - 1
    return keel_typed_alloc_raw[i64](zero + 1152921504606846976)
}
""",
    ),
    (
        "u64_max_div_1_plus_1",
        """extern "C" fn keel_argc() -> i64
fn main() -> i64 {
    let one: u64 = builtin.lossy_to[u64](unsafe { keel_argc() })
    let count: u64 = one << 63
    return keel_typed_alloc_raw[u8](count)
}
""",
    ),
)

ZERO_COUNT_SOURCE = """extern "C" fn keel_argc() -> i64

fn main() -> i64 {
    let zero: i64 = unsafe { keel_argc() } - 1
    let p_i64 = keel_typed_alloc_raw[i64](zero)
    let p_u32 = keel_typed_alloc_raw[u8](builtin.lossy_to[u32](zero))
    let p_u128 = keel_typed_alloc_raw[u8](builtin.lossy_to[u128](zero))
    let p_i128 = keel_typed_alloc_raw[i64](builtin.lossy_to[i128](zero))
    assert(p_i64 != 0)
    assert(p_u32 != 0)
    assert(p_u128 != 0)
    assert(p_i128 != 0)
    return 0
}
"""


def extract_function_ir(ir: str, fn_name: str) -> str:
    pattern = re.compile(
        rf"define[^\n]*@keel_fn_{re.escape(fn_name)}\b[^\n]*\{{.*?\n\}}",
        re.DOTALL,
    )
    match = pattern.search(ir)
    if not match:
        raise AssertionError(f"missing @keel_fn_{fn_name} in emitted LLVM IR")
    return match.group(0)


class CompilerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="kova-r23-typed-alloc-")
        cls.addClassCleanup(tmp.cleanup)
        cls.directory = Path(tmp.name).resolve()
        suffix = ".exe" if os.name == "nt" else ""
        default = ROOT / "build" / f"kova{suffix}"
        cls.compiler = Path(os.environ.get("KOVA_BIN", default)).resolve(strict=True)
        cls.env = dict(os.environ, KEEL_SOURCE_ROOT=str(ROOT), KOVA_NO_CACHE="1")

    @classmethod
    def command(cls, *args, env=None, read=False, status=0):
        log = cls.directory / "command.log"
        with log.open("wb") as output:
            result = subprocess.run(
                args, cwd=cls.directory, env=cls.env if env is None else env,
                stdout=output, stderr=subprocess.STDOUT, timeout=240, check=False,
            )
        if status is not None and result.returncode != status:
            tail = "\n".join(log.read_text(errors="replace").splitlines()[-80:])
            raise AssertionError(f"{args} exited {result.returncode}\n{tail}")
        text = log.read_text(errors="replace") if (read or status is None) else ""
        return (result.returncode, text) if status is None else text


class TypedAllocLlvmTests(CompilerTest):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ir_source = cls.directory / "typed_alloc_ir.kova"
        cls.ir_source.write_text(IR_FIXTURE, encoding="utf-8")
        cls.ir_o0 = cls.command(
            cls.compiler, "check", cls.ir_source, "--backend=llvm", "--emit-llvm", "--opt=0", read=True,
        )
        cls.ir_o2 = cls.command(
            cls.compiler, "check", cls.ir_source, "--backend=llvm", "--emit-llvm", "--opt=2", read=True,
        )

    def test_narrow_unsigned_zero_extends_and_signed_sign_extends(self):
        u32_ir = extract_function_ir(self.ir_o0, "alloc_u32_bytes")
        self.assertRegex(u32_ir, r"zext i32 [^\n]+ to i64")
        self.assertNotRegex(u32_ir, r"sext i32 [^\n]+ to i64")
        self.assertRegex(u32_ir, r"icmp ugt i64 [^\n]+, 9223372036854775807")
        self.assertRegex(u32_ir, r"call void @keel_trap_with_kind\(i32 2,")
        self.assertRegex(u32_ir, r"mul nuw nsw i64 [^\n]+, 1")
        self.assertIn("@keel_arena_alloc", u32_ir)

        # u32 0x80000000 with width=1 must zero-extend to 2147483648 and pass bounds check
        # without actually allocating 2 GiB at runtime.
        u32_high_o2 = extract_function_ir(self.ir_o2, "alloc_u32_high_bit")
        self.assertNotIn("@keel_trap_with_kind", u32_high_o2)
        self.assertRegex(u32_high_o2, r"call [^\n]*@keel_arena_alloc\(ptr null, i64 2147483648\)")

        i32_ir = extract_function_ir(self.ir_o0, "alloc_i32_bytes")
        self.assertRegex(i32_ir, r"sext i32 [^\n]+ to i64")
        self.assertNotRegex(i32_ir, r"zext i32 [^\n]+ to i64")
        self.assertRegex(i32_ir, r"call void @keel_trap_with_kind\(i32 2,")

    def test_wide_integers_checked_before_truncation(self):
        u128_ir = extract_function_ir(self.ir_o0, "alloc_u128_i64")
        cmp_match = re.search(r"icmp ugt i128 [^\n]+, 1152921504606846975", u128_ir)
        trunc_match = re.search(r"trunc i128 [^\n]+ to i64", u128_ir)
        self.assertIsNotNone(cmp_match, u128_ir)
        self.assertIsNotNone(trunc_match, u128_ir)
        self.assertLess(cmp_match.start(), trunc_match.start(), u128_ir)
        self.assertRegex(u128_ir, r"call void @keel_trap_with_kind\(i32 2,")

        i128_ir = extract_function_ir(self.ir_o0, "alloc_i128_i64")
        cmp_match = re.search(r"icmp ugt i128 [^\n]+, 1152921504606846975", i128_ir)
        neg_match = re.search(r"icmp slt i128 [^\n]+, 0", i128_ir)
        trunc_match = re.search(r"trunc i128 [^\n]+ to i64", i128_ir)
        self.assertIsNotNone(cmp_match, i128_ir)
        self.assertIsNotNone(neg_match, i128_ir)
        self.assertIsNotNone(trunc_match, i128_ir)
        self.assertLess(cmp_match.start(), trunc_match.start(), i128_ir)
        self.assertLess(neg_match.start(), trunc_match.start(), i128_ir)
        self.assertRegex(i128_ir, r"call void @keel_trap_with_kind\(i32 2,")

    def test_max_count_boundary_passes_and_over_max_traps_in_ir(self):
        at_max_i64 = extract_function_ir(self.ir_o2, "alloc_i64_at_max")
        self.assertNotIn("@keel_trap_with_kind", at_max_i64)
        self.assertRegex(at_max_i64, r"call [^\n]*@keel_arena_alloc\(ptr null, i64 9223372036854775800\)")

        at_max_u8 = extract_function_ir(self.ir_o2, "alloc_u8_at_max")
        self.assertNotIn("@keel_trap_with_kind", at_max_u8)
        self.assertRegex(at_max_u8, r"call [^\n]*@keel_arena_alloc\(ptr null, i64 9223372036854775807\)")

        over_max_i64 = extract_function_ir(self.ir_o2, "alloc_i64_over_max")
        self.assertRegex(over_max_i64, r"call void @keel_trap_with_kind\(i32 2,")
        self.assertNotIn("@keel_arena_alloc", over_max_i64)

    def test_runtime_out_of_range_counts_trap_kind_2(self):
        suffix = ".exe" if os.name == "nt" else ""
        for opt in (0, 2):
            for case_name, source_text in TRAP_CASES:
                with self.subTest(case=case_name, opt=opt):
                    src = self.directory / f"{case_name}.kova"
                    src.write_text(source_text, encoding="utf-8")
                    binary = self.directory / f"{case_name}_o{opt}{suffix}"
                    self.command(
                        self.compiler, "build", src, "--backend=llvm", f"--opt={opt}",
                        "--verify-llvm", "-o", binary,
                    )
                    rc, output = self.command(binary, status=None)
                    self.assertNotEqual(rc, 0, f"expected trap for {case_name} at -O{opt}, got exit 0")
                    self.assertIn(TRAP_MSG, output)

    def test_runtime_zero_count_preserves_existing_semantics(self):
        suffix = ".exe" if os.name == "nt" else ""
        src = self.directory / "zero_count.kova"
        src.write_text(ZERO_COUNT_SOURCE, encoding="utf-8")
        for opt in (0, 2):
            with self.subTest(opt=opt):
                binary = self.directory / f"zero_count_o{opt}{suffix}"
                self.command(
                    self.compiler, "build", src, "--backend=llvm", f"--opt={opt}",
                    "--verify-llvm", "-o", binary,
                )
                self.command(binary, status=0)


if __name__ == "__main__":
    unittest.main()
