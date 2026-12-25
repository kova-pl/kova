"""Regression tests for packed nested field access alignment in LLVM PIR lowering."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
EXE = ".exe" if os.name == "nt" else ""
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{EXE}")).resolve()


SOURCE = """\
package packed_field_alignment

@repr(.c)
struct InnerFieldAligned {
    prefix: u8,
    @repr(align: 16)
    val: i64,
}

@repr(.c, align: 16)
struct InnerTypeAligned {
    val: i64,
    extra: i64,
}

@repr(.c, .packed)
struct OuterPacked {
    tag: u8,
    field_inner: InnerFieldAligned,
    type_inner: InnerTypeAligned,
}

@repr(.packed, align: 8)
struct OuterPackedAlign8 {
    tag: u8,
    inner: InnerFieldAligned,
}

@repr(.c)
struct NormalOuter {
    tag: u8,
    inner: InnerFieldAligned,
}

pub fn read_packed_ptr(p: *OuterPacked) -> i64 {
    return p.field_inner.val
}

pub fn write_packed_ptr(p: *mut OuterPacked, v: i64) {
    p.field_inner.val = v
}

pub fn update_packed_ptr(p: *mut OuterPacked, delta: i64) {
    p.field_inner.val += delta
}

pub fn read_type_aligned_packed_ptr(p: *OuterPacked) -> i64 {
    return p.type_inner.val
}

pub fn write_type_aligned_packed_ptr(p: *mut OuterPacked, v: i64) {
    p.type_inner.val = v
}

pub fn read_write_inner_ptr(p: *mut InnerFieldAligned, v: i64) -> i64 {
    p.val = v
    return p.val
}

extern "C" fn malloc(size: i64) -> i64
extern "C" fn free(ptr: i64)

pub fn heap_packed_roundtrip(v: i64) -> i64 {
    let raw = unsafe { malloc(builtin.size_of[OuterPacked]()) }
    assert(raw != 0)
    let h = unsafe { ptr.from_addr[*mut OuterPacked](builtin.lossy_to[usize](raw)) }
    h.tag = 7
    h.field_inner.prefix = 3
    h.field_inner.val = v
    h.field_inner.val += 5
    h.type_inner.val = v + 10
    let sum = h.field_inner.val + h.type_inner.val
    unsafe { free(raw) }
    return sum
}

pub fn alloca_packed_roundtrip(v: i64) -> i64 {
    let mut s = OuterPacked {
        tag: 1,
        field_inner: InnerFieldAligned { prefix: 2, val: v },
        type_inner: InnerTypeAligned { val: v + 1, extra: 0 },
    }
    s.field_inner.val = v + 3
    s.type_inner.val = v + 4
    return s.field_inner.val + s.type_inner.val
}

pub fn alloca_packed_align8_roundtrip(v: i64) -> i64 {
    let mut s = OuterPackedAlign8 {
        tag: 1,
        inner: InnerFieldAligned { prefix: 2, val: v },
    }
    s.inner.val = v + 9
    return s.inner.val
}

pub fn alloca_normal_roundtrip(v: i64) -> i64 {
    let mut s = NormalOuter {
        tag: 1,
        inner: InnerFieldAligned { prefix: 2, val: v },
    }
    s.inner.val = v + 11
    return s.inner.val
}

fn main() -> i64 {
    let mut s = OuterPacked {
        tag: 5,
        field_inner: InnerFieldAligned { prefix: 1, val: 100 },
        type_inner: InnerTypeAligned { val: 200, extra: 300 },
    }
    let base_addr = builtin.lossy_to[i64](builtin.addr(&s))
    let field_inner_addr = builtin.lossy_to[i64](builtin.addr(&s.field_inner))
    let type_inner_addr = builtin.lossy_to[i64](builtin.addr(&s.type_inner))
    let val_addr = builtin.lossy_to[i64](builtin.addr(&s.field_inner.val))
    // Verify packed outer record preserves byte-packed field offsets.
    assert_eq(field_inner_addr - base_addr, 1)
    assert_eq(val_addr - base_addr, 17)
    assert_eq(type_inner_addr - base_addr, 1 + builtin.size_of[InnerFieldAligned]())

    let sp = unsafe { ptr.from_addr[*mut OuterPacked](builtin.addr(&s)) }
    let sip = unsafe { ptr.from_addr[*mut InnerFieldAligned](builtin.addr(&s.field_inner)) }
    write_packed_ptr(sp, 123)
    assert_eq(read_packed_ptr(&s), 123)
    update_packed_ptr(sp, 7)
    assert_eq(read_packed_ptr(&s), 130)

    write_type_aligned_packed_ptr(sp, 456)
    assert_eq(read_type_aligned_packed_ptr(&s), 456)

    assert_eq(read_write_inner_ptr(sip, 789), 789)
    assert_eq(read_packed_ptr(&s), 789)

    assert_eq(heap_packed_roundtrip(20), 55)
    assert_eq(alloca_packed_roundtrip(30), 67)
    assert_eq(alloca_packed_align8_roundtrip(40), 49)
    assert_eq(alloca_normal_roundtrip(50), 61)
    return 0
}
"""


def clean_env(work: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("KOVA_") or k == "KOVA_BACKEND_RSP"
    }
    env.update(
        KOVA_INSTALLED_ROOT=str(ROOT),
        KOVA_SOURCE_ROOT=str(ROOT),
        KOVA_STD_DIR=str(ROOT / "std"),
        KOVA_GLOBAL_CACHE_DIR=str(work / "global"),
        KOVA_LOCAL_CACHE_DIR=str(work / "local"),
        KOVA_BRIDGE_WORKER_CACHE_DIR=str(work / "bridge"),
        KOVA_FRONTEND_CACHE="0",
        KOVA_CGU_CACHE="0",
        KOVA_CGU_COUNT="1",
    )
    rsp = KOVA.with_name("kova_backend_libs.rsp")
    if rsp.is_file():
        env.setdefault("KOVA_BACKEND_RSP", str(rsp))
    return env


def extract_function_ir(ir: str, fn_suffix: str) -> str:
    pattern = rf'(?ms)^define [^\n]*@[^\n(]*{re.escape(fn_suffix)}"?\([^\n]*\n(.*?)^\}}'
    match = re.search(pattern, ir)
    if match is None:
        raise AssertionError(f"Could not find LLVM IR definition for function matching {fn_suffix!r}")
    return match.group(0)


def find_gep_access_aligns(fn_ir: str, struct_name: str, op: str, val_ty: str) -> list[int]:
    geps = re.findall(
        rf"(?m)^\s*(%[^\s=]+)\s*=\s*getelementptr\s+inbounds\s+%struct\.{re.escape(struct_name)}\b",
        fn_ir,
    )
    aligns: list[int] = []
    for gep in geps:
        if op == "load":
            matches = re.findall(rf"load\s+{re.escape(val_ty)},\s+ptr\s+{re.escape(gep)},\s+align\s+(\d+)", fn_ir)
        elif op == "store":
            matches = re.findall(rf"store\s+{re.escape(val_ty)}\s+[^,\n]+,\s+ptr\s+{re.escape(gep)},\s+align\s+(\d+)", fn_ir)
        else:
            raise ValueError(f"Unsupported op {op!r}")
        aligns.extend(int(m) for m in matches)
    return aligns


class PackedFieldAlignmentTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(KOVA.is_file(), f"Set KOVA_BIN to compiler binary: {KOVA}")

    def emit_o0_ir(self, work: Path, source: Path) -> str:
        res = subprocess.run(
            [str(KOVA), "check", str(source), "--emit-llvm", "--opt=0"],
            cwd=work,
            env=clean_env(work),
            capture_output=True,
            text=True,
            timeout=180,
        )
        if res.returncode != 0:
            raise AssertionError(f"check --emit-llvm failed ({res.returncode}):\n{res.stdout}\n{res.stderr}")
        return res.stdout

    def test_packed_nested_field_load_and_store_alignments_in_ir(self):
        with tempfile.TemporaryDirectory(prefix="kova-packed-align-ir-") as tmp:
            work = Path(tmp).resolve()
            source = work / "packed_field_alignment.kova"
            source.write_text(SOURCE, encoding="utf-8")
            ir = self.emit_o0_ir(work, source)

            # Pointer bases through packed outer structs must cap nested aligned fields to align 1.
            for fn_name, struct_name, op in (
                ("read_packed_ptr", "InnerFieldAligned", "load"),
                ("write_packed_ptr", "InnerFieldAligned", "store"),
                ("update_packed_ptr", "InnerFieldAligned", "load"),
                ("update_packed_ptr", "InnerFieldAligned", "store"),
                ("read_type_aligned_packed_ptr", "InnerTypeAligned", "load"),
                ("write_type_aligned_packed_ptr", "InnerTypeAligned", "store"),
                ("read_write_inner_ptr", "InnerFieldAligned", "load"),
                ("read_write_inner_ptr", "InnerFieldAligned", "store"),
            ):
                with self.subTest(fn=fn_name, op=op):
                    fn_ir = extract_function_ir(ir, fn_name)
                    aligns = find_gep_access_aligns(fn_ir, struct_name, op, "i64")
                    self.assertTrue(aligns, f"Expected {op} on {struct_name} GEP in {fn_name}:\n{fn_ir}")
                    self.assertEqual(aligns, [1] * len(aligns), f"Expected align 1 in {fn_name}:\n{fn_ir}")

            # Heap-allocated packed outer struct must cap nested loads and stores to align 1.
            heap_ir = extract_function_ir(ir, "heap_packed_roundtrip")
            for struct_name, op in (
                ("InnerFieldAligned", "load"),
                ("InnerFieldAligned", "store"),
                ("InnerTypeAligned", "load"),
                ("InnerTypeAligned", "store"),
            ):
                with self.subTest(fn="heap_packed_roundtrip", struct=struct_name, op=op):
                    aligns = find_gep_access_aligns(heap_ir, struct_name, op, "i64")
                    self.assertTrue(aligns, f"Expected {op} on {struct_name} GEP in heap_packed_roundtrip:\n{heap_ir}")
                    self.assertEqual(aligns, [1] * len(aligns), f"Expected align 1 in heap_packed_roundtrip:\n{heap_ir}")

            # Stack alloca of packed outer records (both align 1 and align 8 with odd nested offset)
            # must cap nested loads and stores to align 1.
            for fn_name, struct_name in (
                ("alloca_packed_roundtrip", "InnerFieldAligned"),
                ("alloca_packed_roundtrip", "InnerTypeAligned"),
                ("alloca_packed_align8_roundtrip", "InnerFieldAligned"),
            ):
                fn_ir = extract_function_ir(ir, fn_name)
                for op in ("load", "store"):
                    with self.subTest(fn=fn_name, struct=struct_name, op=op):
                        aligns = find_gep_access_aligns(fn_ir, struct_name, op, "i64")
                        self.assertTrue(aligns, f"Expected {op} on {struct_name} GEP in {fn_name}:\n{fn_ir}")
                        self.assertEqual(aligns, [1] * len(aligns), f"Expected align 1 in {fn_name}:\n{fn_ir}")

            # Normal (non-packed) alloca with provably aligned nested field retains align 8 optimization.
            normal_ir = extract_function_ir(ir, "alloca_normal_roundtrip")
            for op in ("load", "store"):
                with self.subTest(fn="alloca_normal_roundtrip", op=op):
                    aligns = find_gep_access_aligns(normal_ir, "InnerFieldAligned", op, "i64")
                    self.assertTrue(aligns, f"Expected {op} on InnerFieldAligned GEP in alloca_normal_roundtrip:\n{normal_ir}")
                    self.assertEqual(aligns, [8] * len(aligns), f"Expected align 8 in alloca_normal_roundtrip:\n{normal_ir}")

    def test_packed_nested_field_builds_verifies_and_runs(self):
        with tempfile.TemporaryDirectory(prefix="kova-packed-align-run-") as tmp:
            work = Path(tmp).resolve()
            source = work / "packed_field_alignment.kova"
            source.write_text(SOURCE, encoding="utf-8")
            env = clean_env(work)

            for profile, flags in (("debug", ("--verify-llvm", "--opt=0")), ("release", ("--release",))):
                with self.subTest(profile=profile):
                    binary = work / f"packed_align_{profile}{EXE}"
                    res = subprocess.run(
                        [str(KOVA), "build", str(source), "--backend=llvm", *flags, "-o", str(binary)],
                        cwd=work,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=180,
                    )
                    if res.returncode != 0:
                        raise AssertionError(f"build ({profile}) failed ({res.returncode}):\n{res.stdout}\n{res.stderr}")
                    run_res = subprocess.run(
                        [str(binary)],
                        cwd=work,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(
                        run_res.returncode,
                        0,
                        f"binary ({profile}) failed ({run_res.returncode}):\n{run_res.stdout}\n{run_res.stderr}",
                    )


if __name__ == "__main__":
    unittest.main()
