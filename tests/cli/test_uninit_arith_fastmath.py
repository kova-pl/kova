"""Pillar 4 CLI/LLVM IR coverage for MaybeUninit, WriteBuf, std.math arith, and @fast_math."""

import json
import os
import platform
import re
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


LLVM_DEFINITION = re.compile(
    r"^define\b[^\n]*@[^\s(]*(?P<name>[^\s(]+)\([^\n]*\n.*?\n\}",
    re.MULTILINE | re.DOTALL,
)
PROHIBITED_FP_FLAGS = re.compile(r"\b(?:fast|reassoc|contract|nnan|ninf|nsz|arcp|afn)\b")
FUSED_FP = re.compile(r"llvm\.(?:fmuladd|fma)\.")


def format_ir_definitions(ir: str) -> str:
    return "\n".join(
        f"{match.group(0).split('(', 1)[0].rsplit('@', 1)[-1]}: " + " | ".join(
            line.strip() for line in match.group(0).splitlines()
            if any(op in line for op in (" fmul", " fadd", " call "))
        )
        for match in LLVM_DEFINITION.finditer(ir)
    )


def llvm_definitions(ir: str, name_fragment: str) -> list[str]:
    return [
        match.group(0) for match in LLVM_DEFINITION.finditer(ir)
        if name_fragment in match.group(0).split("(", 1)[0].rsplit("@", 1)[-1]
    ]


DIRECT_EMIT = re.compile(r"^kova cgu emit pkg=(?P<pkg>\S+) backend=(?P<backend>[\w-]+)", re.M)
DIRECT_STRICT_HOSTS = {
    ("Darwin", "arm64"), ("Darwin", "aarch64"),
    ("Linux", "aarch64"), ("Linux", "arm64"),
    ("Windows", "AMD64"), ("Windows", "x86_64"), ("Windows", "amd64"),
}


def direct_emissions(trace: str) -> dict[str, str]:
    return {match.group("pkg"): match.group("backend") for match in DIRECT_EMIT.finditer(trace)}


def direct_strict_supported() -> bool:
    return (platform.system(), platform.machine()) in DIRECT_STRICT_HOSTS


def extract_llvm_fn(ir: str, name_fragment: str) -> str:
    definitions = llvm_definitions(ir, name_fragment)
    if not definitions:
        raise AssertionError(f"LLVM function matching {name_fragment!r} not found in IR")
    return definitions[0]


class UninitArithFastMathTests(unittest.TestCase):
    def run_kova(self, work, *args, status=0):
        result = subprocess.run(
            [str(KOVA), *map(str, args)],
            cwd=work,
            capture_output=True,
            text=True,
            timeout=300,
        )
        if status is not None:
            self.assertEqual(
                result.returncode,
                status,
                f"command failed ({result.returncode})\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}",
            )
        return result

    def test_maybe_uninit_emits_zero_memset(self):
        source = r'''
import std.mem.maybe_uninit.{array_as_mut_slice, uninit, uninit_array, write, assume_init, slice_assume_init}
import std.io.{WriteBuf}

fn make_uninit_slot(v: u64) -> u64 {
    let mut slot = uninit[u64]()
    let _ = write[u64](mut slot, v)
    return assume_init[u64](slot)
}

fn make_uninit_array(v: u8) -> u8 {
    let mut buf = uninit_array[u8, 1024]()
    let _ = buf[0].write(v)
    return unsafe { buf[0].assume_init() }
}

fn make_repeat_array(v: u8) -> u8 {
    let mut buf: [1024]MaybeUninit[u8] = [uninit[u8](); 1024]
    let _ = buf[7].write(v)
    return unsafe { buf[7].assume_init() }
}

fn use_write_buf_uninit(b: u8) -> u8 {
    let mut buf = uninit_array[u8, 2048]()
    let mut wb = WriteBuf.uninit(array_as_mut_slice[u8, 2048](mut buf))
    let _ = wb.put_byte(b)
    return wb.filled()[0]
}

fn main() -> i64 {
    assert(make_uninit_slot(7) == 7)
    assert(make_uninit_array(9) == 9)
    assert(make_repeat_array(11) == 11)
    assert(use_write_buf_uninit(13) == 13)
    return 0
}
'''
        with tempfile.TemporaryDirectory(prefix="kova-p4-uninit-") as directory:
            work = Path(directory)
            entry = work / "main.kova"
            entry.write_text(source, encoding="utf-8")
            for opt in ("--opt=0", "--opt=2"):
                with self.subTest(opt=opt):
                    ir = self.run_kova(work, "check", opt, "--emit-llvm", entry).stdout
                    for fn_name in (
                        "make_uninit_slot",
                        "make_uninit_array",
                        "make_repeat_array",
                        "use_write_buf_uninit",
                    ):
                        fn_ir = extract_llvm_fn(ir, fn_name)
                        self.assertNotIn("llvm.memset", fn_ir, f"unexpected memset in {fn_name} ({opt}):\n{fn_ir}")
                        self.assertNotIn("@memset", fn_ir, f"unexpected @memset in {fn_name} ({opt}):\n{fn_ir}")

    def test_maybe_uninit_assume_init_requires_unsafe(self):
        source = r'''
import std.mem.maybe_uninit.{uninit}

fn main() -> i64 {
    let mut slot = uninit[i64]()
    let _ = slot.write(5)
    return slot.assume_init()
}
'''
        with tempfile.TemporaryDirectory(prefix="kova-p4-uninit-unsafe-") as directory:
            work = Path(directory)
            entry = work / "main.kova"
            entry.write_text(source, encoding="utf-8")
            result = self.run_kova(work, "check", entry, status=None)
            self.assertNotEqual(result.returncode, 0, "assume_init outside unsafe should be rejected")
            combined = result.stdout + result.stderr
            self.assertIn("E0224", combined)

    def test_maybe_uninit_assume_init_unsafe_boundaries(self):
        # assume_init inside unsafe(mem) is allowed
        mem_source = r'''
import std.mem.maybe_uninit.{uninit}

fn main() -> i64 {
    let mut slot = uninit[i64]()
    let _ = slot.write(5)
    let v = unsafe(mem) { slot.assume_init() }
    assert(v == 5)
    return 0
}
'''
        with tempfile.TemporaryDirectory(prefix="kova-p4-uninit-unsafe-mem-") as directory:
            work = Path(directory)
            entry = work / "main.kova"
            entry.write_text(mem_source, encoding="utf-8")
            self.run_kova(work, "check", entry, status=0)

        # assume_init inside unsafe(ffi) or inside a closure within unsafe is rejected with E0224
        rejected_cases = {
            "unsafe_ffi": r'''
import std.mem.maybe_uninit.{uninit}

fn main() -> i64 {
    let mut slot = uninit[i64]()
    let _ = slot.write(5)
    return unsafe(ffi) { slot.assume_init() }
}
''',
            "closure_in_unsafe": r'''
import std.mem.maybe_uninit.{uninit}

fn main() -> i64 {
    return unsafe {
        let f = || -> i64 {
            let mut slot = uninit[i64]()
            let _ = slot.write(5)
            return slot.assume_init()
        }
        f()
    }
}
''',
        }
        for name, source in rejected_cases.items():
            with self.subTest(case=name):
                with tempfile.TemporaryDirectory(prefix=f"kova-p4-uninit-{name}-") as directory:
                    work = Path(directory)
                    entry = work / "main.kova"
                    entry.write_text(source, encoding="utf-8")
                    result = self.run_kova(work, "check", entry, status=None)
                    self.assertNotEqual(result.returncode, 0, f"{name} should be rejected")
                    combined = result.stdout + result.stderr
                    self.assertIn("E0224", combined, f"expected E0224 for {name}:\n{combined}")

    def test_maybe_uninit_immutable_mutating_methods_rejected(self):
        cases = {
            "immutable_write": r'''
import std.mem.maybe_uninit.{uninit}

fn main() -> i64 {
    let slot = uninit[i64]()
    let _ = slot.write(42)
    return 0
}
''',
            "immutable_as_mut_ptr": r'''
import std.mem.maybe_uninit.{uninit}

fn main() -> i64 {
    let slot = uninit[i64]()
    let _ = slot.as_mut_ptr()
    return 0
}
''',
            "temporary_write": r'''
import std.mem.maybe_uninit.{uninit}

fn main() -> i64 {
    let _ = uninit[i64]().write(42)
    return 0
}
''',
            "temporary_as_mut_ptr": r'''
import std.mem.maybe_uninit.{uninit}

fn main() -> i64 {
    let _ = uninit[i64]().as_mut_ptr()
    return 0
}
''',
        }
        for name, source in cases.items():
            with self.subTest(case=name):
                with tempfile.TemporaryDirectory(prefix=f"kova-p4-uninit-mut-{name}-") as directory:
                    work = Path(directory)
                    entry = work / "main.kova"
                    entry.write_text(source, encoding="utf-8")
                    result = self.run_kova(work, "check", entry, status=None)
                    self.assertNotEqual(result.returncode, 0, f"{name} should be rejected")
                    combined = result.stdout + result.stderr
                    self.assertIn("E0203", combined, f"expected E0203 for {name}:\n{combined}")

    def test_maybe_uninit_wrong_arity_rejected(self):
        cases = {
            "as_ptr_extra": r'''
import std.mem.maybe_uninit.{uninit}

fn main() -> i64 {
    let mut slot = uninit[i64]()
    let _ = slot.as_ptr(1)
    return 0
}
''',
            "as_mut_ptr_extra": r'''
import std.mem.maybe_uninit.{uninit}

fn main() -> i64 {
    let mut slot = uninit[i64]()
    let _ = slot.as_mut_ptr(1)
    return 0
}
''',
            "write_missing": r'''
import std.mem.maybe_uninit.{uninit}

fn main() -> i64 {
    let mut slot = uninit[i64]()
    let _ = slot.write()
    return 0
}
''',
            "write_extra": r'''
import std.mem.maybe_uninit.{uninit}

fn main() -> i64 {
    let mut slot = uninit[i64]()
    let _ = slot.write(1, 2)
    return 0
}
''',
            "assume_init_extra": r'''
import std.mem.maybe_uninit.{uninit}

fn main() -> i64 {
    let mut slot = uninit[i64]()
    let _ = slot.write(5)
    let _ = unsafe { slot.assume_init(1) }
    return 0
}
''',
        }
        for name, source in cases.items():
            with self.subTest(case=name):
                with tempfile.TemporaryDirectory(prefix=f"kova-p4-uninit-arity-{name}-") as directory:
                    work = Path(directory)
                    entry = work / "main.kova"
                    entry.write_text(source, encoding="utf-8")
                    result = self.run_kova(work, "check", entry, status=None)
                    self.assertNotEqual(result.returncode, 0, f"{name} should be rejected")
                    combined = result.stdout + result.stderr
                    self.assertIn("E0202", combined, f"expected E0202 for {name}:\n{combined}")

    def test_write_buf_oob_advance_and_set_init_trap(self):
        cases = {
            "advance_oob": (
                r'''
import std.io.{WriteBuf}
import std.mem.maybe_uninit.{array_as_mut_slice, uninit_array}

fn main() -> i64 {
    let mut raw = uninit_array[u8, 4]()
    let mut wb = WriteBuf.uninit(array_as_mut_slice[u8, 4](mut raw))
    wb.advance(5)
    return 0
}
''',
                "WriteBuf.advance exceeds remaining capacity",
            ),
            "set_init_oob": (
                r'''
import std.io.{WriteBuf}
import std.mem.maybe_uninit.{array_as_mut_slice, uninit_array}

fn main() -> i64 {
    let mut raw = uninit_array[u8, 4]()
    let mut wb = WriteBuf.uninit(array_as_mut_slice[u8, 4](mut raw))
    wb.set_init(5)
    return 0
}
''',
                "WriteBuf.set_init exceeds capacity",
            ),
            "zero_cap_advance_oob": (
                r'''
import std.io.{WriteBuf}
import std.mem.maybe_uninit.{array_as_mut_slice, uninit_array}

fn main() -> i64 {
    let mut raw = uninit_array[u8, 1]()
    let mut wb = WriteBuf.uninit(array_as_mut_slice[u8, 1](mut raw)[0..0])
    wb.advance(1)
    return 0
}
''',
                "WriteBuf.advance exceeds remaining capacity",
            ),
            "zero_cap_set_init_oob": (
                r'''
import std.io.{WriteBuf}
import std.mem.maybe_uninit.{array_as_mut_slice, uninit_array}

fn main() -> i64 {
    let mut raw = uninit_array[u8, 1]()
    let mut wb = WriteBuf.uninit(array_as_mut_slice[u8, 1](mut raw)[0..0])
    wb.set_init(1)
    return 0
}
''',
                "WriteBuf.set_init exceeds capacity",
            ),
        }
        for name, (source, expected_msg) in cases.items():
            with self.subTest(case=name):
                with tempfile.TemporaryDirectory(prefix=f"kova-p4-wb-{name}-") as directory:
                    work = Path(directory)
                    entry = work / "main.kova"
                    entry.write_text(source, encoding="utf-8")
                    result = self.run_kova(work, "run", entry, status=None)
                    self.assertNotEqual(result.returncode, 0, f"{name} should trap at runtime")
                    combined = result.stdout + result.stderr
                    self.assertIn(expected_msg, combined, f"expected {expected_msg!r} for {name}:\n{combined}")

    def test_arith_llvm_intrinsics_and_no_nsw_nuw_for_wrapping(self):
        source = r'''
import std.math.{
    wrapping_add,
    wrapping_sub,
    wrapping_mul,
    saturating_add,
    saturating_sub,
    checked_add,
    checked_sub,
    checked_mul,
}

fn wrap_u32(a: u32, b: u32) -> u32 {
    let s = wrapping_add[u32](a, b)
    let d = wrapping_sub[u32](s, b)
    return wrapping_mul[u32](d, a)
}

fn wrap_i64(a: i64, b: i64) -> i64 {
    let s = wrapping_add[i64](a, b)
    let d = wrapping_sub[i64](s, b)
    return wrapping_mul[i64](d, a)
}

fn sat_u32(a: u32, b: u32) -> u32 {
    return saturating_sub[u32](saturating_add[u32](a, b), b)
}

fn sat_i64(a: i64, b: i64) -> i64 {
    return saturating_sub[i64](saturating_add[i64](a, b), b)
}

fn chk_u32(a: u32, b: u32) -> u32 {
    let x = checked_add[u32](a, b) ?? 0
    let y = checked_sub[u32](x, b) ?? 0
    return checked_mul[u32](y, a) ?? 0
}

fn chk_i64(a: i64, b: i64) -> i64 {
    let x = checked_add[i64](a, b) ?? 0
    let y = checked_sub[i64](x, b) ?? 0
    return checked_mul[i64](y, a) ?? 0
}

fn main() -> i64 {
    assert(wrap_u32(4294967295, 1) == 0)
    assert(wrap_i64(9223372036854775807, 1) != 0)
    assert(sat_u32(4294967295, 10) == 4294967285)
    assert(sat_i64(9223372036854775807, 10) == 9223372036854775797)
    assert(chk_u32(10, 5) == 100)
    assert(chk_i64(10, 5) == 100)
    return 0
}
'''
        with tempfile.TemporaryDirectory(prefix="kova-p4-arith-") as directory:
            work = Path(directory)
            entry = work / "main.kova"
            entry.write_text(source, encoding="utf-8")
            ir = self.run_kova(work, "check", "--opt=0", "--emit-llvm", entry).stdout

            # Saturating intrinsics
            self.assertIn("llvm.uadd.sat.i32", ir)
            self.assertIn("llvm.usub.sat.i32", ir)
            self.assertIn("llvm.sadd.sat.i64", ir)
            self.assertIn("llvm.ssub.sat.i64", ir)

            # Checked overflow intrinsics
            self.assertIn("llvm.uadd.with.overflow.i32", ir)
            self.assertIn("llvm.usub.with.overflow.i32", ir)
            self.assertIn("llvm.umul.with.overflow.i32", ir)
            self.assertIn("llvm.sadd.with.overflow.i64", ir)
            self.assertIn("llvm.ssub.with.overflow.i64", ir)
            self.assertIn("llvm.smul.with.overflow.i64", ir)

            # Wrapping arithmetic must lower without nsw/nuw flags
            for op_name, llvm_op in (
                ("wrapping_add", "add"),
                ("wrapping_sub", "sub"),
                ("wrapping_mul", "mul"),
            ):
                fn_ir = extract_llvm_fn(ir, op_name)
                self.assertRegex(fn_ir, rf"\b{llvm_op}\s+i(32|64)\b", f"missing plain {llvm_op} in {op_name}:\n{fn_ir}")
                self.assertNotIn(f"{llvm_op} nsw", fn_ir, f"unexpected nsw on {op_name}:\n{fn_ir}")
                self.assertNotIn(f"{llvm_op} nuw", fn_ir, f"unexpected nuw on {op_name}:\n{fn_ir}")

    def test_strict_fp_neighbors_and_methods(self):
        source = r'''
struct VecMath {
    bias: f32,
}

impl VecMath {
    fn fast_mix_f32(self, a: f32, b: f32, c: f32) -> f32 {
        return (a * b - c) / (self.bias + 1.0)
    }

    fn strict_mix_f32(self, a: f32, b: f32, c: f32) -> f32 {
        return (a * b - c) / (self.bias + 1.0)
    }
}

fn fast_sub_div_f64(a: f64, b: f64, c: f64) -> f64 {
    return (a - b) / c
}

fn strict_sub_div_f64(a: f64, b: f64, c: f64) -> f64 {
    return (a - b) / c
}

fn main() -> i64 {
    let vm = VecMath { bias: 1.0 }
    let r1 = vm.fast_mix_f32(3.0, 4.0, 2.0)
    let r2 = vm.strict_mix_f32(3.0, 4.0, 2.0)
    let d1 = fast_sub_div_f64(10.0, 4.0, 2.0)
    let d2 = strict_sub_div_f64(10.0, 4.0, 2.0)
    assert(r1 > 4.99 && r1 < 5.01)
    assert(r2 > 4.99 && r2 < 5.01)
    assert(d1 == 3.0 && d2 == 3.0)
    return 0
}
'''
        with tempfile.TemporaryDirectory(prefix="kova-p4-fastmath-impl-") as directory:
            work = Path(directory)
            entry = work / "main.kova"
            entry.write_text(source, encoding="utf-8")
            ir = self.run_kova(work, "check", "--opt=0", "--emit-llvm", entry).stdout

            fast_f32_ir = extract_llvm_fn(ir, "fast_mix_f32")
            self.assertIn("fmul float", fast_f32_ir)
            self.assertIn("fsub float", fast_f32_ir)
            self.assertIn("fadd float", fast_f32_ir)
            self.assertIn("fdiv float", fast_f32_ir)

            strict_f32_ir = extract_llvm_fn(ir, "strict_mix_f32")
            self.assertIn("fmul float", strict_f32_ir)
            self.assertIn("fsub float", strict_f32_ir)
            self.assertIn("fadd float", strict_f32_ir)
            self.assertIn("fdiv float", strict_f32_ir)
            self.assertNotIn("reassoc", strict_f32_ir)
            self.assertNotIn("contract", strict_f32_ir)

            fast_f64_ir = extract_llvm_fn(ir, "fast_sub_div_f64")
            self.assertIn("fsub double", fast_f64_ir)
            self.assertIn("fdiv double", fast_f64_ir)

            strict_f64_ir = extract_llvm_fn(ir, "strict_sub_div_f64")
            self.assertIn("fsub double", strict_f64_ir)
            self.assertIn("fdiv double", strict_f64_ir)
            self.assertNotIn("reassoc", strict_f64_ir)
            self.assertNotIn("contract", strict_f64_ir)

    def test_removed_fast_math_diagnostic(self):
        cases = (
            "@fast_math\nfn f() -> i64 { return 0 }",
            "@fast_math(1)\nfn f() -> i64 { return 0 }",
            "@inline(never)\n@fast_math\nfn f[T](x: T) -> T { return x }",
            "struct S { x: i64 }\nimpl S { @fast_math fn f(self) -> i64 { return self.x } }",
            "trait T { @fast_math fn f(self) -> i64 }",
        )
        for source in cases:
            with self.subTest(source=source), tempfile.TemporaryDirectory(prefix="kov2040-retired-") as directory:
                entry = Path(directory) / "main.kova"
                entry.write_text(source + "\nfn main() -> i64 { return 0 }\n", encoding="utf-8")
                result = self.run_kova(directory, "check", entry, status=None)
                combined = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("E0920", combined)
                self.assertIn("@fast_math", combined)
                self.assertIn("std.math.fast.dot", combined)
                self.assertNotIn("W0801", combined)
                structured = self.run_kova(directory, "check", "--format=json", entry, status=None)
                diagnostics = json.loads(structured.stdout)["targets"][0]["diagnostics"]
                retired = [item for item in diagnostics if item["code"] == "E0920"]
                self.assertEqual(len(retired), 1, diagnostics)
                prefix = source[:source.index("@fast_math")]
                self.assertEqual(retired[0]["line"], prefix.count("\n") + 1)
                self.assertEqual(retired[0]["col"], len(prefix.rsplit("\n", 1)[-1]) + 1)
                self.assertFalse({item["code"] for item in diagnostics} & {"E0201", "E0801", "W0801"})

    def test_fast_math_rejected_on_non_function_items(self):
        cases = {
            "package": "@fast_math\npackage bad_pkg\nfn main() -> i64 { return 0 }\n",
            "struct": "@fast_math\nstruct Bad { x: f64 }\nfn main() -> i64 { return 0 }\n",
            "enum": "@fast_math\nenum Bad { A, B }\nfn main() -> i64 { return 0 }\n",
            "trait": "@fast_math\ntrait Bad { fn f(self) -> f64 }\nfn main() -> i64 { return 0 }\n",
            "type_alias": "@fast_math\ntype Bad = f64\nfn main() -> i64 { return 0 }\n",
            "const": "@fast_math\nconst BAD: f64 = 1.0\nfn main() -> i64 { return 0 }\n",
            "field": "struct S {\n    @fast_math\n    x: f64,\n}\nfn main() -> i64 { return 0 }\n",
            "variant": "enum E {\n    @fast_math\n    A,\n}\nfn main() -> i64 { return 0 }\n",
            "impl": "struct S { x: f64 }\n@fast_math\nimpl S {\n    fn get(self) -> f64 { return self.x }\n}\nfn main() -> i64 { return 0 }\n",
        }
        for name, source in cases.items():
            with self.subTest(item=name):
                with tempfile.TemporaryDirectory(prefix=f"kova-p4-fastmath-neg-{name}-") as directory:
                    work = Path(directory)
                    entry = work / "main.kova"
                    entry.write_text(source, encoding="utf-8")
                    result = self.run_kova(work, "check", entry, status=None)
                    self.assertNotEqual(result.returncode, 0, f"@fast_math on {name} should be rejected")
                    combined = result.stdout + result.stderr
                    self.assertIn("E0920", combined, f"expected E0920 for @fast_math on {name}:\n{combined}")
                    self.assertIn("std.math.fast.dot", combined)
                    self.assertNotIn("W0801", combined)

    def test_unrelated_annotations_unchanged(self):
        valid_prefix = "@inline(never)\n@hot\n@no_alloc\n@no_suspend\n"
        declared = "@annotation(targets: [.fn])\nstruct audit_tag { pub note: String = \"\" }\n"
        cases = (
            ("built-ins", "", valid_prefix, False),
            ("declared custom", declared, "@audit_tag(note: \"ok\")\n", False),
            ("qualified custom", "import provider.{audit_tag}\n", "@provider.audit_tag(note: \"ok\")\n", False),
            ("unknown custom control", "", "@audit_tag(note: \"ok\")\n", True),
            ("unknown name control", "", "@fast_math_helper\n", True),
            ("qualified control", "", "@custom.fast_math\n", True),
        )
        for name, declarations, annotation, unknown in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory(prefix="kov2040-other-ann-") as directory:
                if name == "qualified custom":
                    provider = Path(directory) / "provider"
                    provider.mkdir()
                    (provider / "lib.kova").write_text(
                        "package provider\n"
                        "@annotation(targets: [.fn])\n"
                        "pub struct audit_tag { pub note: String = \"\" }\n"
                        "pub fn identity() -> i64 { return 1 }\n", encoding="utf-8")
                entry = Path(directory) / "main.kova"
                entry.write_text(
                    declarations + valid_prefix + annotation + "fn f() -> i64 { return 1 }\n"
                    "fn main() -> i64 { return f() - 1 }\n", encoding="utf-8")
                result = self.run_kova(directory, "check", "--format=json", entry, status=None)
                diagnostics = json.loads(result.stdout)["targets"][0]["diagnostics"]
                codes = {item["code"] for item in diagnostics}
                errors = [item for item in diagnostics if item["severity"] == "error"]
                self.assertNotIn("E0920", codes, diagnostics)
                self.assertEqual("W0801" in codes, unknown, diagnostics)
                self.assertEqual(result.returncode, 0, diagnostics)
                self.assertEqual(errors, [], diagnostics)

    def test_inlined_dot_caller_is_strict(self):
        source = r"""
import std.math.fast.{dot}
@inline(always)
fn dot_wrapper(xs: []f64, ys: []f64) -> f64 { return dot(xs, ys) }
@inline(never)
pub fn neighbor(x: f64, y: f64) -> f64 { return x * y }
@export("kov2040_caller")
pub fn caller(x: f64, y: f64) -> f64 {
    let xs: [4]f64 = [x, y, x, y]
    let ys: [4]f64 = [y, x, y, x]
    return dot_wrapper(xs[0..4], ys[0..4])
}
fn main() -> i64 {
    assert(caller(2.0, 3.0) == 24.0)
    assert(neighbor(2.0, 3.0) == 6.0)
    return 0
}
"""
        with tempfile.TemporaryDirectory(prefix="kov2040-inline-") as directory:
            entry = Path(directory) / "main.kova"
            entry.write_text(source, encoding="utf-8")
            for opt in ("--opt=0", "--opt=2", "--opt=3", "--release"):
                with self.subTest(opt=opt):
                    ir_dir = Path(directory) / ("ir" + opt.removeprefix("--"))
                    result = subprocess.run(
                        [str(KOVA), "check", opt, "--emit-llvm", str(entry)],
                        cwd=directory, capture_output=True, text=True, timeout=300,
                        env=dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"),
                                 KOVA_EMIT_LLVM_DIR=str(ir_dir)),
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    package_ir = "\n".join(
                        path.read_text(encoding="utf-8") for path in sorted(ir_dir.glob("*.ll")))
                    ir = result.stdout + "\n" + package_ir
                    dot_definitions = llvm_definitions(ir, "std_math_fast__dot")
                    if opt == "--opt=0":
                        self.assertEqual(len(dot_definitions), 1, ir)
                        self.assertIn("fmul", dot_definitions[0])
                        self.assertIn("fadd", dot_definitions[0])
                        self.assertNotRegex(dot_definitions[0], PROHIBITED_FP_FLAGS)
                        self.assertNotRegex(dot_definitions[0], FUSED_FP)
                    elif dot_definitions:
                        self.assertTrue(all("fmul" in definition and "fadd" in definition
                                            for definition in dot_definitions), dot_definitions)
                        for definition in dot_definitions:
                            self.assertNotRegex(definition, PROHIBITED_FP_FLAGS)
                            self.assertNotRegex(definition, FUSED_FP)
                    try:
                        caller_ir = extract_llvm_fn(ir, "caller")
                    except AssertionError as error:
                        self.fail(f"{error}\n{format_ir_definitions(ir)}")
                    neighbor_ir = llvm_definitions(ir, "neighbor")
                    self.assertEqual(len(neighbor_ir), 1, ir)
                    self.assertRegex(neighbor_ir[0], r"fmul")
                    self.assertNotIn("fadd", neighbor_ir[0])
                    self.assertNotRegex(neighbor_ir[0], PROHIBITED_FP_FLAGS)
                    self.assertNotRegex(neighbor_ir[0], FUSED_FP)
                    caller_has_arith = re.search(r"\b(?:fmul|fadd|fsub|fdiv)\b", caller_ir)
                    wrapper_ir = llvm_definitions(ir, "dot_wrapper")
                    if caller_has_arith:
                        self.assertRegex(caller_ir, r"fmul")
                        self.assertRegex(caller_ir, r"fadd")
                    elif re.search(r"call[^\n]*std_math_fast__dot", caller_ir):
                        self.assertEqual(len(dot_definitions), 1, ir)
                        self.assertRegex(dot_definitions[0], r"fmul")
                        self.assertRegex(dot_definitions[0], r"fadd")
                        self.assertNotRegex(dot_definitions[0], PROHIBITED_FP_FLAGS)
                        self.assertNotRegex(dot_definitions[0], FUSED_FP)
                    elif re.search(r"call[^\n]*dot_wrapper", caller_ir):
                        self.assertEqual(len(wrapper_ir), 1, ir)
                        self.assertRegex(wrapper_ir[0], r"call[^\n]*std_math_fast__dot")
                        self.assertNotRegex(wrapper_ir[0], r"\b(?:fmul|fadd|fsub|fdiv)\b")
                        self.assertEqual(len(dot_definitions), 1, ir)
                        self.assertRegex(dot_definitions[0], r"fmul")
                        self.assertRegex(dot_definitions[0], r"fadd")
                        self.assertNotRegex(dot_definitions[0], PROHIBITED_FP_FLAGS)
                        self.assertNotRegex(dot_definitions[0], FUSED_FP)
                    else:
                        self.fail(f"caller neither contains dot arithmetic nor calls dot:\n{caller_ir}")
                    self.assertNotRegex(caller_ir, PROHIBITED_FP_FLAGS)
                    self.assertNotRegex(caller_ir, FUSED_FP)
                    self.assertNotRegex(caller_ir, r"call[^\n]*\bdot_wrapper\b")

    def test_fast_dot_length_mismatch(self):
        for left, right in ((0, 1), (1, 0), (1, 2), (2, 1)):
            with self.subTest(left=left, right=right), tempfile.TemporaryDirectory(prefix="kov2040-length-") as directory:
                entry = Path(directory) / "main.kova"
                entry.write_text(
                    "import std.math.fast.{dot}\n"
                    "fn main() -> i64 {\n"
                    "    let xs: [2]f64 = [1.0; 2]\n"
                    f"    let _ = dot(xs[0..{left}], xs[0..{right}])\n"
                    "    return 0\n}\n", encoding="utf-8")
                result = self.run_kova(directory, "run", entry, status=None)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("std.math.fast.dot requires equal-length slices", result.stdout + result.stderr)

    def test_fast_dot_backend_parity(self):
        fixture = ROOT / "tests/cli/fast_dot_backend_parity.kova"
        modes = [("llvm", "--opt=0"), ("llvm", "--opt=2"), ("llvm", "--release"),
                 ("direct", "--opt=0"), ("direct", "--opt=2"), ("direct", "--release"),
                 ("direct-strict", "--opt=0")]
        with tempfile.TemporaryDirectory(prefix="kov2040-backend-") as directory:
            for backend, opt in modes:
                with self.subTest(backend=backend, opt=opt):
                    exe = Path(directory) / (backend + opt.replace("=", "-"))
                    env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"),
                               KOVA_DIRECT_TRACE="1", KOVA_CGU_TIMINGS="1", KOVA_NO_CACHE="1")
                    build = subprocess.run(
                        [str(KOVA), "build", str(fixture), f"--backend={backend}", opt, "-o", str(exe)],
                        cwd=ROOT, env=env, capture_output=True, text=True, timeout=300,
                    )
                    trace = build.stdout + build.stderr
                    if backend == "direct-strict" and not direct_strict_supported():
                        reasons = ("CBPIR body lowering pending on target host",
                                   "direct-strict requires Debug (-O0), non-shared, supported direct target")
                        reason = next((item for item in reasons if item in trace), None)
                        self.assertIsNotNone(reason, trace)
                        self.assertNotEqual(build.returncode, 0, trace)
                        continue
                    self.assertEqual(build.returncode, 0, trace)
                    attributed = direct_emissions(trace)
                    self.assertTrue(attributed, trace)
                    kernels = {pkg: kind for pkg, kind in attributed.items() if pkg == "std.math.fast"}
                    self.assertEqual(kernels, {"std.math.fast": attributed["std.math.fast"]}, trace)
                    if backend == "llvm":
                        self.assertEqual(set(attributed.values()), {"llvm"}, trace)
                    elif backend == "direct":
                        native = ("direct-aarch64", "direct-x86_64")
                        if any(kind in native for kind in attributed.values()):
                            self.assertIn(kernels["std.math.fast"], native, trace)
                        else:
                            self.assertTrue(set(attributed.values()) <= {"llvm"}, trace)
                    elif backend == "direct-strict":
                        self.assertIn(
                            kernels["std.math.fast"], {"direct-aarch64", "direct-x86_64"}, trace)
                    run = subprocess.run([str(exe)], cwd=directory, env=env,
                                         capture_output=True, text=True, timeout=300)
                    self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                    self.assertEqual(run.stdout.split(), ["0", "0", "1"])

    def test_direct_emission_attribution(self):
        native = {"direct-aarch64", "direct-x86_64"}
        for trace, expected in (
            ("kova cgu emit pkg=main backend=llvm lower_us=1 opt_us=2 obj_us=3", {"main": "llvm"}),
            ("kova cgu emit pkg=std.math.fast backend=direct-aarch64 total_us=4", {"std.math.fast": "direct-aarch64"}),
            ("kova cgu emit pkg=left backend=direct-x86_64 total_us=5\nkova cgu emit pkg=right backend=llvm lower_us=6", {"left": "direct-x86_64", "right": "llvm"}),
        ):
            with self.subTest(trace=trace):
                attributed = direct_emissions(trace)
                self.assertEqual(attributed, expected)
                if "std.math.fast" in expected:
                    self.assertIn(attributed["std.math.fast"], native)

    def test_conformance_suites(self):
        for rel in (
            "tests/conformance/maybe_uninit_write_buf_test.kova",
            "tests/conformance/arith_wrapping_sat_checked_test.kova",
            "tests/conformance/fast_math_test.kova",
        ):
            with self.subTest(test=rel):
                self.run_kova(ROOT, "test", ROOT / rel)


if __name__ == "__main__":
    unittest.main()
