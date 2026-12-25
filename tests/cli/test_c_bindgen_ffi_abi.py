"""Regression tests for C struct string-field bindgen and repr(C) FFI ABI parity."""

import os
from pathlib import Path
import shlex
import shutil
import subprocess

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]


def _c_compiler():
    configured = os.environ.get("KOVA_TEST_CC")
    if configured:
        return [configured]
    if os.environ.get("CC"):
        return shlex.split(os.environ["CC"], posix=os.name != "nt")
    compiler = shutil.which("cc") or shutil.which("clang") or shutil.which("gcc") or shutil.which("cl")
    if not compiler:
        pytest.skip("no C compiler available in PATH")
    return [compiler]


def _compile_c_object(c_source: Path, output_obj: Path, cwd: Path) -> None:
    cc = _c_compiler()
    if Path(cc[0]).stem.lower() in {"cl", "clang-cl"}:
        cmd = [*cc, "/nologo", "/std:c11", "/c", str(c_source), f"/Fo{output_obj}"]
    else:
        cmd = [*cc, "-std=c11", "-c", str(c_source), "-o", str(output_obj)]
    subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, timeout=60)


def _check_c_header_syntax(c_source: Path, cwd: Path) -> None:
    cc = _c_compiler()
    if Path(cc[0]).stem.lower() in {"cl", "clang-cl"}:
        cmd = [*cc, "/nologo", "/std:c11", "/Zs", str(c_source)]
    else:
        cmd = [*cc, "-std=c11", "-fsyntax-only", str(c_source)]
    subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, timeout=60)


def _stage_driver_c_bindgen(kova) -> None:
    """Stage compiler/driver_c_bindgen.kova with minimal stubs for direct execution."""
    compiler_dir = REPO_ROOT / "compiler"
    shutil.copy2(compiler_dir / "driver_c_bindgen.kova", kova.directory / "driver_c_bindgen.kova")

    stage1_dir = kova.directory / "stage1"
    storage_dir = stage1_dir / "storage"
    pir_dir = stage1_dir / "pir"
    storage_dir.mkdir(parents=True, exist_ok=True)
    pir_dir.mkdir(parents=True, exist_ok=True)

    shutil.copy2(compiler_dir / "abi_flags.kova", stage1_dir / "abi_flags.kova")
    for src in (compiler_dir / "storage").glob("*.kova"):
        shutil.copy2(src, storage_dir / src.name)

    kova.source("driver_cli.kova", """\
package kova_stage1

import std.text.{byte_at, byte_len}

pub fn driver_unsigned(text: String) -> Option[u64] {
    if text == "" { return None }
    let mut value: u64 = 0
    for i in 0..byte_len(text) {
        let ch = byte_at(text, i)
        if ch < 48 || ch > 57 { return None }
        let digit = builtin.bitcast[u64](ch - 48)
        if value > (18446744073709551615 - digit) / 10 { return None }
        value = value * 10 + digit
    }
    return Some(value)
}
""")

    kova.source("kova_hir_pool.kova", """\
package kova_stage1

import stage1.storage.vec.{DomainVec}

pub struct PkgFuncExport {
    pub name: String,
    pub cbpir_flags: u32,
}

pub struct PkgExports {
    pub funcs: DomainVec[PkgFuncExport],
}
""")

    (pir_dir / "cbpir_format.kova").write_text("""\
package cbpir_format

import stage1.storage.bytes.{DomainBytes}

pub struct CbpirHeader { pub version: u32, }
pub struct CbpirSectionDir { pub count: u64, }
pub struct CbpirFuncDesc { pub flags: u32, pub pod_index: u32, pub export_sym: u32, }

pub fn cbpir_validate_blob(_blob: DomainBytes) -> Result[CbpirHeader, String] {
    return Ok(CbpirHeader { version: 0 })
}

pub fn cbpir_read_section_dir(_blob: DomainBytes, _sec: i64) -> Result[CbpirSectionDir, String] {
    return Ok(CbpirSectionDir { count: 0 })
}

pub fn cbpir_read_func(_blob: DomainBytes, _idx: u32) -> Result[CbpirFuncDesc, String] {
    return Ok(CbpirFuncDesc { flags: 0, pod_index: 0, export_sym: 0 })
}

pub fn cbpir_read_sym_str(_blob: DomainBytes, _sym: u32) -> Result[String, String] {
    return Ok("")
}
""", encoding="utf-8")


def test_bindgen_struct_string_fields_stay_pointer_sized(kova):
    header = kova.source("string_record.h", """\
#include <stdint.h>
#include <stddef.h>

typedef struct {
    const char *label;
    char *scratch;
    uint32_t flags;
    int64_t count;
    const void *tag;
    const char *aliases[2];
} StringRecord;

struct QualifiedStrings {
    char const *title;
    char * const mutable_buf;
    int32_t tail;
};

_Static_assert(sizeof(StringRecord) >= 8, "StringRecord size // with (parens)");
static_assert(sizeof(struct QualifiedStrings) >= 8, "QualifiedStrings /* comment */");

int64_t inspect_by_value(StringRecord rec);
int64_t inspect_by_ptr(const StringRecord *rec);
void update_by_ptr(StringRecord *rec, const char *next_label);
const char *echo_top_level(const char *input);
char *mutable_top_level(char *buf);
int64_t count_argv(int32_t argc, const char **argv);
int64_t read_fixed_buf(const char buf[16]);
void write_fixed_buf(char buf[16]);
""")
    kova.run("bindgen", header, "-o", "bindings.kova")
    generated = (kova.directory / "bindings.kova").read_text(encoding="utf-8")

    # Struct fields must stay pointer-sized (*const u8 / *mut u8), never 24-byte String.
    assert "    pub label: *const u8\n" in generated, generated
    assert "    pub scratch: *mut u8\n" in generated, generated
    assert "    pub flags: u32\n" in generated, generated
    assert "    pub count: i64\n" in generated, generated
    assert "    pub tag: *const void\n" in generated, generated
    assert "    pub aliases: [2]*const u8\n" in generated, generated
    assert "    pub title: *const u8\n" in generated, generated
    assert "    pub mutable_buf: *mut u8\n" in generated, generated
    assert "    pub tail: i32\n" in generated, generated
    assert "pub label: String" not in generated, generated
    assert "pub scratch: String" not in generated, generated
    assert "[2]String" not in generated, generated

    # By-value and by-pointer struct passing.
    assert 'pub extern "C" fn inspect_by_value(rec: StringRecord) -> i64' in generated, generated
    assert 'pub extern "C" fn inspect_by_ptr(rec: *const StringRecord) -> i64' in generated, generated
    assert 'pub extern "C" fn update_by_ptr(rec: *mut StringRecord, next_label: String) -> void' in generated, generated

    # Top-level const char* stays bridged to String; mutable char*, char**, and fixed arrays stay pointers.
    assert 'pub extern "C" fn echo_top_level(input: String) -> String' in generated, generated
    assert 'pub extern "C" fn mutable_top_level(buf: *mut u8) -> *mut u8' in generated, generated
    assert 'pub extern "C" fn count_argv(argc: i32, argv: *mut *const u8) -> i64' in generated, generated
    assert 'pub extern "C" fn read_fixed_buf(buf: *const u8) -> i64' in generated, generated
    assert 'pub extern "C" fn write_fixed_buf(buf: *mut u8) -> void' in generated, generated

    kova.run("check", "bindings.kova")


def test_bindgen_struct_string_fields_c_abi_roundtrip(kova):
    header = kova.source("ffi_abi.h", """\
#include <stdint.h>
#include <stddef.h>

typedef struct {
    const char *label;
    char *scratch;
    uint32_t flags;
    int64_t count;
    const int64_t *extra;
    const char *aliases[2];
    _Alignas(16) uint32_t aligned_flag;
} StringRecord;

int64_t c_sizeof_record(void);
int64_t c_alignof_record(void);
int64_t c_offset_label(void);
int64_t c_offset_scratch(void);
int64_t c_offset_flags(void);
int64_t c_offset_count(void);
int64_t c_offset_extra(void);
int64_t c_offset_aliases(void);
int64_t c_offset_aligned_flag(void);
int64_t c_inspect_by_value(StringRecord rec);
int64_t c_inspect_by_ptr(const StringRecord *rec);
void c_mutate_by_ptr(StringRecord *rec, int64_t delta);
const char *c_echo_top_level(const char *input);
""")

    c_source = kova.directory / "ffi_abi.c"
    c_source.write_text("""\
#include "ffi_abi.h"

#if UINTPTR_MAX == UINT64_MAX
_Static_assert(sizeof(StringRecord) == 80, "StringRecord size must be 80 on 64-bit");
_Static_assert(_Alignof(StringRecord) == 16, "StringRecord align must be 16 on 64-bit");
_Static_assert(offsetof(StringRecord, label) == 0, "label offset");
_Static_assert(offsetof(StringRecord, scratch) == 8, "scratch offset");
_Static_assert(offsetof(StringRecord, flags) == 16, "flags offset");
_Static_assert(offsetof(StringRecord, count) == 24, "count offset");
_Static_assert(offsetof(StringRecord, extra) == 32, "extra offset");
_Static_assert(offsetof(StringRecord, aliases) == 40, "aliases offset");
_Static_assert(offsetof(StringRecord, aligned_flag) == 64, "aligned_flag offset");
#endif

int64_t c_sizeof_record(void) { return (int64_t)sizeof(StringRecord); }
int64_t c_alignof_record(void) { return (int64_t)_Alignof(StringRecord); }
int64_t c_offset_label(void) { return (int64_t)offsetof(StringRecord, label); }
int64_t c_offset_scratch(void) { return (int64_t)offsetof(StringRecord, scratch); }
int64_t c_offset_flags(void) { return (int64_t)offsetof(StringRecord, flags); }
int64_t c_offset_count(void) { return (int64_t)offsetof(StringRecord, count); }
int64_t c_offset_extra(void) { return (int64_t)offsetof(StringRecord, extra); }
int64_t c_offset_aliases(void) { return (int64_t)offsetof(StringRecord, aliases); }
int64_t c_offset_aligned_flag(void) { return (int64_t)offsetof(StringRecord, aligned_flag); }

int64_t c_inspect_by_value(StringRecord rec) {
    if (!rec.label || !rec.scratch || !rec.extra || !rec.aliases[0] || !rec.aliases[1]) return -1;
    return (int64_t)(unsigned char)rec.label[0] * 1000000
        + (int64_t)(unsigned char)rec.scratch[0] * 10000
        + (int64_t)rec.flags * 100
        + rec.count
        + (*rec.extra)
        + (int64_t)(unsigned char)rec.aliases[0][0] * 10
        + (int64_t)(unsigned char)rec.aliases[1][0]
        + (int64_t)rec.aligned_flag * 1000;
}

int64_t c_inspect_by_ptr(const StringRecord *rec) {
    if (!rec) return -2;
    return c_inspect_by_value(*rec);
}

void c_mutate_by_ptr(StringRecord *rec, int64_t delta) {
    if (!rec || !rec->scratch) return;
    rec->scratch[0] = 'Z';
    rec->count += delta;
    rec->aligned_flag += 5;
}

const char *c_echo_top_level(const char *input) {
    return input;
}
""", encoding="utf-8")

    obj = kova.directory / "ffi_abi.o"
    _compile_c_object(c_source, obj, kova.directory)

    kova.run("bindgen", header, "-o", "ffi_bindings.kova")
    bindings = (kova.directory / "ffi_bindings.kova").read_text(encoding="utf-8")
    assert "    pub label: *const u8\n" in bindings, bindings
    assert "    pub scratch: *mut u8\n" in bindings, bindings
    assert "    pub aliases: [2]*const u8\n" in bindings, bindings
    assert "    @repr(align: 16)\n    pub aligned_flag: u32\n" in bindings, bindings
    assert 'pub extern "C" fn c_echo_top_level(input: String) -> String' in bindings, bindings

    driver = kova.source("main.kova", bindings + """\
fn main() -> i64 {
    assert_eq(builtin.size_of[StringRecord](), unsafe { c_sizeof_record() })
    assert_eq(builtin.align_of[StringRecord](), unsafe { c_alignof_record() })
    assert_eq(unsafe { c_offset_label() }, 0)
    assert_eq(unsafe { c_offset_scratch() }, 8)
    assert_eq(unsafe { c_offset_flags() }, 16)
    assert_eq(unsafe { c_offset_count() }, 24)
    assert_eq(unsafe { c_offset_extra() }, 32)
    assert_eq(unsafe { c_offset_aliases() }, 40)
    assert_eq(unsafe { c_offset_aligned_flag() }, 64)

    assert_eq(unsafe { c_echo_top_level("hello") }, "hello")

    let label_bytes: [6]u8 = [104, 101, 108, 108, 111, 0]
    let mut scratch_bytes: [4]u8 = [65, 66, 67, 0]
    let extra_slot: [1]i64 = [99]
    let alias0_bytes: [3]u8 = [88, 48, 0]
    let alias1_bytes: [3]u8 = [89, 49, 0]
    let label_view = label_bytes[0..6]
    let mut scratch_view = scratch_bytes[0..4]
    let extra_view = extra_slot[0..1]
    let alias0_view = alias0_bytes[0..3]
    let alias1_view = alias1_bytes[0..3]
    let rec = StringRecord {
        label: label_view.as_ptr(),
        scratch: unsafe { ptr.from_addr[*mut u8](builtin.addr(scratch_view.as_ptr())) },
        flags: 7,
        count: 42,
        extra: extra_view.as_ptr(),
        aliases: [alias0_view.as_ptr(), alias1_view.as_ptr()],
        aligned_flag: 3,
    }
    let expected: i64 = 104 * 1000000 + 65 * 10000 + 7 * 100 + 42 + 99 + 88 * 10 + 89 + 3 * 1000
    assert_eq(unsafe { c_inspect_by_value(rec) }, expected)

    let mut slot: [1]StringRecord = [rec]
    let slot_view = slot[0..1]
    assert_eq(unsafe { c_inspect_by_ptr(slot_view.as_ptr()) }, expected)

    unsafe { c_mutate_by_ptr(ptr.from_addr[*mut StringRecord](builtin.addr(slot_view.as_ptr())), 11) }
    assert_eq(slot[0].count, 53)
    assert_eq(slot[0].aligned_flag, 8)
    assert_eq(scratch_bytes[0], 90)
    let updated: i64 = 104 * 1000000 + 90 * 10000 + 7 * 100 + 53 + 99 + 88 * 10 + 89 + 8 * 1000
    assert_eq(unsafe { c_inspect_by_value(slot[0]) }, updated)
    assert_eq(unsafe { c_inspect_by_ptr(slot_view.as_ptr()) }, updated)
    return 0
}
""")
    kova.run("run", driver, f"--link-lib={obj.name}")


def test_emit_header_rejects_string_in_repr_c_record(kova):
    _stage_driver_c_bindgen(kova)
    harness = kova.source("emit_reject_harness.kova", """\
package kova_stage1

import driver_c_bindgen.{CHeaderExport, CHeaderField, CHeaderRecord, driver_emit_c_header}
import stage1.storage.vec.{DomainVec}
import std.text.{contains}

fn expect_err(res: Result[String, String], needle1: String, needle2: String) {
    match res {
        Ok(hdr) => {
            assert_msg(false, "expected error, got header: " + hdr)
        }
        Err(msg) => {
            assert_msg(contains(msg, needle1), "missing '" + needle1 + "' in: " + msg)
            assert_msg(contains(msg, needle2), "missing '" + needle2 + "' in: " + msg)
        }
    }
}

fn main() -> i64 {
    // 1. Direct String field in repr(C) record
    let direct_fields = DomainVec[CHeaderField].new()
    direct_fields.push(CHeaderField { name: "label", type_name: "String" })
    direct_fields.push(CHeaderField { name: "count", type_name: "i64" })
    let direct_records = DomainVec[CHeaderRecord].new()
    direct_records.push(CHeaderRecord { name: "BadRecord", fields: direct_fields, repr_c: true })
    let empty_exports = DomainVec[CHeaderExport].new()
    expect_err(driver_emit_c_header(direct_records, empty_exports, false), "BadRecord.label", "*const u8")

    // 2. Nested [2]String field in repr(C) record
    let nested_fields = DomainVec[CHeaderField].new()
    nested_fields.push(CHeaderField { name: "labels", type_name: "[2]String" })
    nested_fields.push(CHeaderField { name: "count", type_name: "i64" })
    let nested_records = DomainVec[CHeaderRecord].new()
    nested_records.push(CHeaderRecord { name: "BadNestedRecord", fields: nested_fields, repr_c: true })
    expect_err(driver_emit_c_header(nested_records, empty_exports, false), "BadNestedRecord.labels", "String")

    // 3. Pointer-to-String in record field and function parameter
    let ptr_fields = DomainVec[CHeaderField].new()
    ptr_fields.push(CHeaderField { name: "label_ptr", type_name: "*const String" })
    let ptr_records = DomainVec[CHeaderRecord].new()
    ptr_records.push(CHeaderRecord { name: "BadPtrRecord", fields: ptr_fields, repr_c: true })
    expect_err(driver_emit_c_header(ptr_records, empty_exports, false), "BadPtrRecord.label_ptr", "String")

    let empty_records = DomainVec[CHeaderRecord].new()
    let bad_params = DomainVec[CHeaderField].new()
    bad_params.push(CHeaderField { name: "p", type_name: "*String" })
    let bad_exports = DomainVec[CHeaderExport].new()
    bad_exports.push(CHeaderExport { symbol: "bad_fn", result: "void", params: bad_params })
    expect_err(driver_emit_c_header(empty_records, bad_exports, false), "String", "*const u8")

    // 4. Invalid non-power-of-two / out-of-range alignments
    for bad_align in [-4, 3, 6, 8192] {
        let align_fields = DomainVec[CHeaderField].new()
        align_fields.push(CHeaderField { name: "x", type_name: "u32", alignment: bad_align })
        let align_records = DomainVec[CHeaderRecord].new()
        align_records.push(CHeaderRecord { name: "BadAlign", fields: align_fields, repr_c: true })
        expect_err(driver_emit_c_header(align_records, empty_exports, true), "alignment", "power of two")
    }

    return 0
}
""")
    kova.run("run", harness)


def test_emit_header_and_bindgen_layout_parity(kova):
    _stage_driver_c_bindgen(kova)
    harness = kova.source("emit_parity_harness.kova", """\
package kova_stage1

import driver_c_bindgen.{CHeaderExport, CHeaderField, CHeaderRecord, driver_emit_c_header}
import stage1.storage.vec.{DomainVec}
import std.io.{println}

fn main() -> i64 {
    let fields = DomainVec[CHeaderField].new()
    // alignment: 4 <= natural align 8 for pointer; must NOT emit illegal C11 _Alignas(4).
    fields.push(CHeaderField { name: "label", type_name: "*const u8", alignment: 4 })
    fields.push(CHeaderField { name: "scratch", type_name: "*mut u8", alignment: 0 })
    fields.push(CHeaderField { name: "flags", type_name: "u32", alignment: 0 })
    fields.push(CHeaderField { name: "count", type_name: "i64", alignment: 0 })
    fields.push(CHeaderField { name: "extra", type_name: "*const i64", alignment: 0 })
    fields.push(CHeaderField { name: "aliases", type_name: "[2]*const u8", alignment: 0 })
    // alignment: 16 > natural align 4 for u32; MUST emit _Alignas(16).
    fields.push(CHeaderField { name: "aligned_flag", type_name: "u32", alignment: 16 })

    let records = DomainVec[CHeaderRecord].new()
    records.push(CHeaderRecord { name: "GoodRecord", fields: fields, repr_c: true })

    let p_val = DomainVec[CHeaderField].new()
    p_val.push(CHeaderField { name: "rec", type_name: "GoodRecord" })

    let p_ptr = DomainVec[CHeaderField].new()
    p_ptr.push(CHeaderField { name: "rec", type_name: "*const GoodRecord" })

    let p_str = DomainVec[CHeaderField].new()
    p_str.push(CHeaderField { name: "name", type_name: "String" })

    let exports = DomainVec[CHeaderExport].new()
    exports.push(CHeaderExport { symbol: "inspect_value", result: "i64", params: p_val })
    exports.push(CHeaderExport { symbol: "inspect_ptr", result: "i64", params: p_ptr })
    exports.push(CHeaderExport { symbol: "top_level_str", result: "String", params: p_str })

    match driver_emit_c_header(records, exports, true) {
        Ok(header) => {
            println(header)
            return 0
        }
        Err(msg) => {
            assert_msg(false, "driver_emit_c_header failed: " + msg)
            return 1
        }
    }
}
""")
    res = kova.run("run", harness)
    header_with_asserts = res.stdout.decode("utf-8")
    header_path = kova.directory / "good_abi_asserts.h"
    header_path.write_text(header_with_asserts, encoding="utf-8")

    # C11 6.7.5p4: must NOT emit _Alignas(4) on 8-byte aligned pointer field.
    assert "_Alignas(4)" not in header_with_asserts, header_with_asserts
    for fragment in (
        "    const uint8_t *label;\n",
        "    uint8_t *scratch;\n",
        "    uint32_t flags;\n",
        "    int64_t count;\n",
        "    const int64_t *extra;\n",
        "    const uint8_t *aliases[2];\n",
        "    _Alignas(16) uint32_t aligned_flag;\n",
        "const char *top_level_str(const char *name);",
        '_Static_assert(sizeof(GoodRecord) == 80, "GoodRecord size");',
        '_Static_assert(_Alignof(GoodRecord) == 16, "GoodRecord align");',
        '_Static_assert(offsetof(GoodRecord, label) == 0, "GoodRecord.label offset");',
        '_Static_assert(offsetof(GoodRecord, scratch) == 8, "GoodRecord.scratch offset");',
        '_Static_assert(offsetof(GoodRecord, flags) == 16, "GoodRecord.flags offset");',
        '_Static_assert(offsetof(GoodRecord, count) == 24, "GoodRecord.count offset");',
        '_Static_assert(offsetof(GoodRecord, extra) == 32, "GoodRecord.extra offset");',
        '_Static_assert(offsetof(GoodRecord, aliases) == 40, "GoodRecord.aliases offset");',
        '_Static_assert(offsetof(GoodRecord, aligned_flag) == 64, "GoodRecord.aligned_flag offset");',
    ):
        assert fragment in header_with_asserts, header_with_asserts

    probe_c = kova.directory / "probe_layout.c"
    probe_c.write_text('#include "good_abi_asserts.h"\n', encoding="utf-8")
    _check_c_header_syntax(probe_c, kova.directory)

    # Round-trip the header WITH _Static_asserts directly through bindgen + check.
    kova.run("bindgen", header_path, "-o", "roundtrip.kova")
    roundtrip = (kova.directory / "roundtrip.kova").read_text(encoding="utf-8")
    assert "    pub label: *const u8\n" in roundtrip, roundtrip
    assert "    pub scratch: *mut u8\n" in roundtrip, roundtrip
    assert "    pub flags: u32\n" in roundtrip, roundtrip
    assert "    pub count: i64\n" in roundtrip, roundtrip
    assert "    pub extra: *const i64\n" in roundtrip, roundtrip
    assert "    pub aliases: [2]*const u8\n" in roundtrip, roundtrip
    assert "    @repr(align: 16)\n    pub aligned_flag: u32\n" in roundtrip, roundtrip
    assert 'pub extern "C" fn inspect_value(rec: GoodRecord) -> i64' in roundtrip, roundtrip
    assert 'pub extern "C" fn inspect_ptr(rec: *const GoodRecord) -> i64' in roundtrip, roundtrip
    assert 'pub extern "C" fn top_level_str(name: String) -> String' in roundtrip, roundtrip

    kova.run("check", "roundtrip.kova")
