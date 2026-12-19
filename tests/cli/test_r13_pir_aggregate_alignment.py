"""Regression tests for offset-aware alignment in LLVM PIR large-aggregate rewrites."""

import os
import re
import unittest

from test_direct_x86_64_pir_diff import CompilerTest


PIR_MODULE = "kova llvm input: pir-module"

SOURCE = """\
package r13_pir_aggregate_alignment

@repr(.packed, align: 8)
struct BigOff0 {
    val: i64,
    p0: i64, p1: i64, p2: i64, p3: i64,
    p4: i64, p5: i64, p6: i64, p7: i64,
}

@repr(.packed, align: 8)
struct BigOff1 {
    b0: u8,
    val: i64,
    p0: i64, p1: i64, p2: i64, p3: i64,
    p4: i64, p5: i64, p6: i64, p7: i64,
}

@repr(.packed, align: 8)
struct BigOff2 {
    b0: u16,
    val: i64,
    p0: i64, p1: i64, p2: i64, p3: i64,
    p4: i64, p5: i64, p6: i64, p7: i64,
}

@repr(.packed, align: 8)
struct BigOff4 {
    b0: u32,
    val: i64,
    p0: i64, p1: i64, p2: i64, p3: i64,
    p4: i64, p5: i64, p6: i64, p7: i64,
}

@repr(.packed, align: 8)
struct BigOff8 {
    b0: u64,
    val: i64,
    p0: i64, p1: i64, p2: i64, p3: i64,
    p4: i64, p5: i64, p6: i64, p7: i64,
}

@repr(.packed)
struct InnerPacked {
    tag: u8,
    val: i64,
}

@repr(.packed, align: 8)
struct BigNestedOff2 {
    lead: u8,
    inner: InnerPacked,
    p0: i64, p1: i64, p2: i64, p3: i64,
    p4: i64, p5: i64, p6: i64, p7: i64,
}

@repr(.c)
struct NaturalBig {
    a: i64,
    b: i64,
    c: i32,
    p0: i64, p1: i64, p2: i64, p3: i64,
    p4: i64, p5: i64, p6: i64, p7: i64,
}

@repr(.packed, align: 8)
struct BigNestedCopyOff1 {
    pad: u8,
    inner: NaturalBig,
}

fn read_off0(s: BigOff0) -> i64 { return s.val }
fn read_off1(s: BigOff1) -> i64 { return s.val }
fn read_off2(s: BigOff2) -> i64 { return s.val }
fn read_off4(s: BigOff4) -> i64 { return s.val }
fn read_off8(s: BigOff8) -> i64 { return s.val }
fn read_nested_off2(s: BigNestedOff2) -> i64 { return s.inner.val }
fn read_natural_c(s: NaturalBig) -> i32 { return s.c }

fn build_off0(v: i64) -> BigOff0 {
    let local = BigOff0 { val: v, p0: 1, p1: 2, p2: 3, p3: 4, p4: 5, p5: 6, p6: 7, p7: 8 }
    return local
}

fn build_off1(v: i64) -> BigOff1 {
    let local = BigOff1 { b0: 1, val: v, p0: 1, p1: 2, p2: 3, p3: 4, p4: 5, p5: 6, p6: 7, p7: 8 }
    return local
}

fn build_off2(v: i64) -> BigOff2 {
    let local = BigOff2 { b0: 2, val: v, p0: 1, p1: 2, p2: 3, p3: 4, p4: 5, p5: 6, p6: 7, p7: 8 }
    return local
}

fn build_off4(v: i64) -> BigOff4 {
    let local = BigOff4 { b0: 4, val: v, p0: 1, p1: 2, p2: 3, p3: 4, p4: 5, p5: 6, p6: 7, p7: 8 }
    return local
}

fn build_off8(v: i64) -> BigOff8 {
    let local = BigOff8 { b0: 8, val: v, p0: 1, p1: 2, p2: 3, p3: 4, p4: 5, p5: 6, p6: 7, p7: 8 }
    return local
}

fn build_nested_copy_off1(inner: NaturalBig) -> BigNestedCopyOff1 {
    let local = BigNestedCopyOff1 { pad: 7, inner: inner }
    return local
}

fn build_natural(a: i64, b: i64, c: i32) -> NaturalBig {
    let local = NaturalBig { a: a, b: b, c: c, p0: 1, p1: 2, p2: 3, p3: 4, p4: 5, p5: 6, p6: 7, p7: 8 }
    return local
}

fn main() -> i64 {
    assert_eq(read_off0(build_off0(100)), 100)
    assert_eq(read_off1(build_off1(101)), 101)
    assert_eq(read_off2(build_off2(102)), 102)
    assert_eq(read_off4(build_off4(104)), 104)
    assert_eq(read_off8(build_off8(108)), 108)
    let nested = BigNestedOff2 {
        lead: 1,
        inner: InnerPacked { tag: 2, val: 202 },
        p0: 1, p1: 2, p2: 3, p3: 4, p4: 5, p5: 6, p6: 7, p7: 8,
    }
    assert_eq(read_nested_off2(nested), 202)
    let nat = build_natural(10, 20, 30)
    assert_eq(read_natural_c(nat), 30)
    let copied = build_nested_copy_off1(nat)
    assert_eq(copied.inner.b, 20)
    assert_eq(copied.inner.c, 30)
    return 0
}
"""


def extract_function_ir(ir: str, fn_suffix: str) -> str:
    pattern = rf'(?ms)^define [^\n]*@[^\n(]*{re.escape(fn_suffix)}"?\([^\n]*\n(.*?)^\}}'
    match = re.search(pattern, ir)
    if match is None:
        raise AssertionError(f"Could not find LLVM IR definition for function matching {fn_suffix!r}")
    return match.group(0)


def find_gep_names(fn_ir: str) -> list[str]:
    return re.findall(r"(?m)^\s*(%[^\s=]+)\s*=\s*getelementptr\s+inbounds\b", fn_ir)


# The query driver checks source without rendering LLVM IR. Use the same
# native bridge as the compiler to inspect the unoptimized PIR rewrites.
IR_DRIVER = """
import stage1.kova_hir_pool.{HirTargetLayout, PkgExports}
import stage1.kova_hir_borrow.{lower_source_to_hir}
import stage1.pir.hir_to_cbpir.{hir_emit_cbpir}
import stage1.llvm_ir_lower.{LilLowerOptions, LilTarget, lil_lower_pir_blob_to_ll}

extern "C" fn keel_read_file(path: String) -> String

fn main() {
    let path = "r13_pir_aggregate_alignment.kova"
    let source = unsafe { keel_read_file(path) }
    let exports = PkgExports.empty()
    defer exports.destroy()
    let hir = lower_source_to_hir(source, path, 1, exports, HirTargetLayout.host_default())
    defer hir.destroy()
    assert_msg(hir.error_count() == 0, "failed to lower alignment fixture")
    let blob = hir_emit_cbpir(hir, false) catch err { assert_msg(false, err); return }
    defer blob.drop()
    let result = lil_lower_pir_blob_to_ll(blob, LilLowerOptions {
        target: LilTarget { kind: 1, triple: "", data_layout: "" },
        entry: true, line_tables: false, optimized: false, split_dwarf_name: "",
    })
    assert_msg(result.diagnostic == "", result.diagnostic)
    println(result.ll)
}
"""


class PirAggregateAlignmentTest(CompilerTest):
    def setUp(self):
        self.trace = dict(
            self.env,
            KOVA_LLVM_IR_TRACE="1",
            KEEL_FRONTEND_CACHE="0",
            KEEL_CGU_CACHE="0",
            KEEL_CGU_COUNT="1",
        )
        self.source = self.directory / "r13_pir_aggregate_alignment.kova"
        self.source.write_text(SOURCE, encoding="utf-8")

    def emit_o0_ir(self) -> str:
        driver = self.directory / "emit_ir.kova"
        binary = driver.with_suffix(".exe" if os.name == "nt" else "")
        if not binary.exists():
            driver.write_text(IR_DRIVER, encoding="utf-8")
            self.command(self.compiler, "build", driver, "--self-link", "-o", binary)
        ir = self.command(binary, env=self.trace, read=True)
        self.assertIn(PIR_MODULE, ir)
        return ir

    def test_phase_4a_extractvalue_load_alignment_respects_field_offset(self):
        ir = self.emit_o0_ir()
        cases = (
            ("read_off0", "i64", 8),
            ("read_off1", "i64", 1),
            ("read_off2", "i64", 2),
            ("read_off4", "i64", 4),
            ("read_off8", "i64", 8),
            ("read_nested_off2", "i64", 2),
            ("read_natural_c", "i32", 4),
        )
        for fn_name, load_ty, expected_align in cases:
            with self.subTest(fn=fn_name, expected_align=expected_align):
                fn_ir = extract_function_ir(ir, fn_name)
                # Check the final indirect argument and field access (indirect ptr arg + GEP + scalar load).
                self.assertRegex(fn_ir.splitlines()[0], r"ptr (?:noundef |nonnull )*readonly align 8\b", fn_ir)
                geps = find_gep_names(fn_ir)
                self.assertTrue(geps, f"Expected rewritten GEP in {fn_name}:\n{fn_ir}")
                self.assertNotIn("extractvalue", fn_ir, fn_ir)
                gep_loads = []
                for gep in geps:
                    gep_loads.extend(
                        int(m)
                        for m in re.findall(
                            rf"load {load_ty}, ptr {re.escape(gep)}, align (\d+)",
                            fn_ir,
                        )
                    )
                self.assertTrue(gep_loads, f"Expected rewritten {load_ty} load from GEP in {fn_name}:\n{fn_ir}")
                self.assertIn(
                    expected_align,
                    gep_loads,
                    f"Expected align {expected_align} for {fn_name}, got {gep_loads}:\n{fn_ir}",
                )
                for observed in gep_loads:
                    self.assertLessEqual(
                        observed,
                        expected_align,
                        f"Over-aligned load (align {observed} > {expected_align}) in {fn_name}:\n{fn_ir}",
                    )

    def test_phase_4b_insertvalue_store_and_memcpy_alignment_respect_field_offset(self):
        ir = self.emit_o0_ir()
        scalar_cases = (
            ("build_off0", 8),
            ("build_off1", 1),
            ("build_off2", 2),
            ("build_off4", 4),
            ("build_off8", 8),
        )
        for fn_name, expected_align in scalar_cases:
            with self.subTest(fn=fn_name, expected_align=expected_align):
                fn_ir = extract_function_ir(ir, fn_name)
                # Check GEP + scalar stores from direct lowering or Phase 4b.
                geps = find_gep_names(fn_ir)
                self.assertTrue(geps, f"Expected rewritten GEPs in {fn_name}:\n{fn_ir}")
                self.assertNotIn("insertvalue", fn_ir, fn_ir)
                gep_stores = []
                for gep in geps:
                    gep_stores.extend(
                        int(m)
                        for m in re.findall(
                            rf"store i64 [^,]+, ptr {re.escape(gep)}, align (\d+)",
                            fn_ir,
                        )
                    )
                self.assertTrue(gep_stores, f"Expected rewritten i64 stores to GEP in {fn_name}:\n{fn_ir}")
                self.assertIn(
                    expected_align,
                    gep_stores,
                    f"Expected align {expected_align} store in {fn_name}, got {gep_stores}:\n{fn_ir}",
                )
                for observed in gep_stores:
                    self.assertLessEqual(
                        observed,
                        expected_align,
                        f"Over-aligned store (align {observed} > {expected_align}) in {fn_name}:\n{fn_ir}",
                    )

        # Verify Phase 4b nested large-aggregate copy (memcpy/memmove) target alignment at offset 1.
        copy_ir = extract_function_ir(ir, "build_nested_copy_off1")
        geps = find_gep_names(copy_ir)
        self.assertTrue(geps, f"Expected rewritten GEPs in build_nested_copy_off1:\n{copy_ir}")
        self.assertNotIn("insertvalue", copy_ir, copy_ir)
        gep_memops = []
        for gep in geps:
            gep_memops.extend(
                int(m)
                for m in re.findall(
                    rf"call void @llvm\.mem(?:cpy|move|set)\.[a-z0-9.]+\(ptr align (\d+) {re.escape(gep)},",
                    copy_ir,
                )
            )
        self.assertTrue(gep_memops, f"Expected rewritten memcpy/memmove/memset to GEP in build_nested_copy_off1:\n{copy_ir}")
        self.assertIn(
            1,
            gep_memops,
            f"Expected dst align 1 on offset-1 nested aggregate copy, got {gep_memops}:\n{copy_ir}",
        )
        for observed in gep_memops:
            self.assertEqual(
                observed,
                1,
                f"Over-aligned nested aggregate copy (align {observed} != 1):\n{copy_ir}",
            )

    def test_large_aggregate_alignment_builds_and_runs_cleanly(self):
        for mode_name, opt_flags in (("debug", ("--verify-llvm", "-O0")), ("release", ("--release",))):
            with self.subTest(mode=mode_name):
                output = self.directory / f"r13_agg_{mode_name}{'.exe' if os.name == 'nt' else ''}"
                trace = self.command(
                    self.compiler, "build", self.source, "--backend=llvm", *opt_flags, "-o", output,
                    "--global-cache-dir", self.directory / f"cache_{mode_name}",
                    env=self.trace, read=True,
                )
                self.assertIn(PIR_MODULE, trace)
                self.command(output)


if __name__ == "__main__":
    unittest.main()
