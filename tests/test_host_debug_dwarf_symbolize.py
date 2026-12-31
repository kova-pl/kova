#!/usr/bin/env python3
"""Regression tests for DWARF lexical-nesting and CU-level range pruning."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
KOVA_BIN = Path(os.environ.get("KOVA_BIN", shutil.which("kova") or "kova"))

HOST_PLATFORM_STUB = r"""package kova_stage1
fn host_path_dirname(path: String) -> String { return "." }
fn host_path_basename(path: String) -> String { return path }
fn host_path_join(a: String, b: String) -> String { return a + "/" + b }
fn has_drive_root(path: String) -> bool { return false }
fn host_os() -> String { return "linux" }
"""

BUILD_CAS_STUB = r"""package kova_stage1
import stage1.storage.bytes.{DomainBytes}
struct BuildCacheFs { handle: i64 = 0, }
impl BuildCacheFs {
    fn open(path: String) -> Result[BuildCacheFs, String] { return Err("stub") }
    fn destroy(self) {}
    fn read_bytes(self, name: String, limit: i64) -> Result[DomainBytes, String] { return Err("stub") }
    fn is_file(self, name: String) -> bool { return false }
}
"""

HOST_DEBUG_FORMAT_STUB = r"""package kova_stage1

import stage1.storage.bytes.{DomainBytes}
import stage1.storage.vec.{DomainVec}
import std.text.{byte_at, byte_len, byte_slice, starts_with}

const HDD_HEX = "0123456789abcdef"
const HDD_INVALID_OBJECT = "symbol_file_invalid"
const HDD_INVALID_DWARF = "symbolization_failed"

struct HddSection {
    name: String = "",
    start: i64 = 0,
    end: i64 = 0,
    compression: u64 = 0,
    raw_size: u64 = 0,
}

struct HddObject {
    bytes: DomainBytes,
    big_endian: bool,
    address_size: i64,
    sections: DomainVec[HddSection],
    symbols: DomainVec[HddSymbolTable],
    build_id: String,
}

struct HddSymbolTable {
    entries: HddSection,
    strings: HddSection,
    stride: i64,
    macho: bool,
}

fn hdd_byte(bytes: DomainBytes, offset: i64) -> i64 {
    return builtin.to[i64](bytes.at(offset) ?? 0)
}

fn hdd_load(bytes: DomainBytes, offset: i64, width: i64, big_endian: bool) -> u64 {
    let mut value: u64 = 0
    for i in 0..width {
        let at = if big_endian { i } else { width - i - 1 }
        value = (value << 8) | builtin.to[u64](bytes.at(offset + at) ?? 0)
    }
    return value
}

fn hdd_cstr_end(bytes: DomainBytes, start: i64, limit: i64) -> i64 {
    let mut end = start
    while end < limit && hdd_byte(bytes, end) != 0 { end += 1 }
    return end
}

fn hdd_bytes_text(bytes: DomainBytes, start: i64, end: i64) -> String {
    if start >= end { return "" }
    let tmp = DomainBytes.new()
    defer tmp.drop()
    for i in start..end {
        let _ = tmp.push_byte(builtin.lossy_to[u8](hdd_byte(bytes, i)))
    }
    return tmp.to_str() catch { return "" }
}

fn hdd_cstr(bytes: DomainBytes, start: i64, limit: i64) -> String {
    return hdd_bytes_text(bytes, start, hdd_cstr_end(bytes, start, limit))
}

fn hdd_hex(bytes: DomainBytes, start: i64, end: i64) -> String {
    let tmp = DomainBytes.new()
    defer tmp.drop()
    for i in start..end {
        let byte = hdd_byte(bytes, i)
        let _ = tmp.push_byte(builtin.lossy_to[u8](byte_at(HDD_HEX, byte / 16)))
        let _ = tmp.push_byte(builtin.lossy_to[u8](byte_at(HDD_HEX, byte % 16)))
    }
    return tmp.to_str() catch { return "" }
}

fn hdd_normalized_id(id: String) -> String { return id }

fn hdd_section(name: String, start: u64, size: u64, limit: i64) -> Result[HddSection, String] {
    let length = builtin.lossy_to[u64](limit)
    if start > length || size > length - start { return Err(HDD_INVALID_OBJECT) }
    return Ok(HddSection { name: name, start: builtin.lossy_to[i64](start), end: builtin.lossy_to[i64](start + size) })
}

fn hdd_find_section(image: HddObject, name: String) -> Option[HddSection] {
    for section in image.sections {
        if section.name == name { return Some(section) }
    }
    return None
}

fn hdd_align(value: i64, alignment: i64) -> i64 {
    return (value + alignment - 1) / alignment * alignment
}

fn hdd_regular_path(path: String) -> String { return path }

fn hdd_destroy_object(image: HddObject) {
    let sections = image.sections
    let symbols = image.symbols
    let bytes = image.bytes
    sections.drop()
    symbols.drop()
    bytes.drop()
}

fn hdd_debug_path(parent: String, name: String) -> String {
    if name == "" || parent == "" || starts_with(name, "/") || starts_with(name, "\\") {
        return name
    }
    return parent + "/" + name
}
"""

DWARF_TEST_KOVA = r"""package kova_stage1

import host_debug_format
import host_debug_dwarf
import host_debug_symbolize
import stage1.storage.bytes.{DomainBytes}
import stage1.storage.vec.{DomainVec}
import std.text.{byte_at, byte_len}

fn push_u8(b: DomainBytes, v: u64) { let _ = b.push_byte(builtin.lossy_to[u8](v & 0xff)) }
fn push_u16(b: DomainBytes, v: u64) { push_u8(b, v); push_u8(b, v >> 8) }
fn push_u32(b: DomainBytes, v: u64) { push_u16(b, v); push_u16(b, v >> 16) }
fn push_u64(b: DomainBytes, v: u64) { push_u32(b, v); push_u32(b, v >> 32) }
fn patch_u32(b: DomainBytes, at: i64, v: u64) {
    let _ = b.set(at, builtin.lossy_to[u8](v & 0xff))
    let _ = b.set(at + 1, builtin.lossy_to[u8]((v >> 8) & 0xff))
    let _ = b.set(at + 2, builtin.lossy_to[u8]((v >> 16) & 0xff))
    let _ = b.set(at + 3, builtin.lossy_to[u8]((v >> 24) & 0xff))
}
fn push_uleb(b: DomainBytes, v: u64) {
    let mut v = v
    while true {
        let mut byte = v & 0x7f
        v >>= 7
        if v != 0 { byte |= 0x80 }
        push_u8(b, byte)
        if v == 0 { break }
    }
}
fn push_sleb(b: DomainBytes, v: i64) {
    let mut v = v
    while true {
        let mut byte = v & 0x7f
        v >>= 7
        let done = (v == 0 && (byte & 0x40) == 0) || (v == -1 && (byte & 0x40) != 0)
        if !done { byte |= 0x80 }
        push_u8(b, builtin.lossy_to[u64](byte))
        if done { break }
    }
}
fn push_cstr(b: DomainBytes, s: String) {
    let n = byte_len(s)
    for i in 0..n { push_u8(b, builtin.lossy_to[u64](byte_at(s, i))) }
    push_u8(b, 0)
}

fn push_line_program_v4(blob: DomainBytes, filename: String, start_pc: u64, end_pc: u64, line_delta: i64) {
    let unit_start = blob.len()
    push_u32(blob, 0)
    push_u16(blob, 4)
    let hdr_len_pos = blob.len()
    push_u32(blob, 0)
    let hdr_start = blob.len()
    push_u8(blob, 1)
    push_u8(blob, 1)
    push_u8(blob, 1)
    push_u8(blob, 251)
    push_u8(blob, 14)
    push_u8(blob, 13)
    push_u8(blob, 0); push_u8(blob, 1); push_u8(blob, 1); push_u8(blob, 1)
    push_u8(blob, 1); push_u8(blob, 0); push_u8(blob, 0); push_u8(blob, 0)
    push_u8(blob, 1); push_u8(blob, 0); push_u8(blob, 0); push_u8(blob, 1)
    push_u8(blob, 0)
    push_cstr(blob, filename)
    push_uleb(blob, 0); push_uleb(blob, 0); push_uleb(blob, 0)
    push_u8(blob, 0)
    patch_u32(blob, hdr_len_pos, builtin.lossy_to[u64](blob.len() - hdr_start))

    push_u8(blob, 0); push_uleb(blob, 9); push_u8(blob, 2); push_u64(blob, start_pc)
    push_u8(blob, 3); push_sleb(blob, line_delta)
    push_u8(blob, 1)
    push_u8(blob, 0); push_uleb(blob, 9); push_u8(blob, 2); push_u64(blob, end_pc)
    push_u8(blob, 0); push_uleb(blob, 1); push_u8(blob, 1)
    patch_u32(blob, unit_start, builtin.lossy_to[u64](blob.len() - unit_start - 4))
}

@test("DWARF: lexically nested subprogram resets parent without dropping inlined children")
fn test_dwarf_nested_subprogram_and_inlined() {
    let blob = DomainBytes.new()
    let sections = DomainVec[HddSection].new()
    let symbols = DomainVec[HddSymbolTable].new()

    // .debug_abbrev:
    // 1: CU (children=1): stmt_list
    // 2: DW_TAG_subprogram (children=1): name, low_pc, high_pc(data4)
    // 3: DW_TAG_inlined_subroutine (children=0): name, low_pc, high_pc(data4), call_file(data1), call_line(data1)
    // 4: DW_TAG_inlined_subroutine (children=1): name, low_pc, high_pc(data4), call_file(data1), call_line(data1)
    let abbrev_start = blob.len()
    push_uleb(blob, 1); push_uleb(blob, 0x11); push_u8(blob, 1)
    push_uleb(blob, 0x10); push_uleb(blob, 0x17)
    push_u8(blob, 0); push_u8(blob, 0)

    push_uleb(blob, 2); push_uleb(blob, 0x2e); push_u8(blob, 1)
    push_uleb(blob, 0x03); push_uleb(blob, 0x08)
    push_uleb(blob, 0x11); push_uleb(blob, 0x01)
    push_uleb(blob, 0x12); push_uleb(blob, 0x06)
    push_u8(blob, 0); push_u8(blob, 0)

    push_uleb(blob, 3); push_uleb(blob, 0x1d); push_u8(blob, 0)
    push_uleb(blob, 0x03); push_uleb(blob, 0x08)
    push_uleb(blob, 0x11); push_uleb(blob, 0x01)
    push_uleb(blob, 0x12); push_uleb(blob, 0x06)
    push_uleb(blob, 0x58); push_uleb(blob, 0x0b)
    push_uleb(blob, 0x59); push_uleb(blob, 0x0b)
    push_u8(blob, 0); push_u8(blob, 0)

    push_uleb(blob, 4); push_uleb(blob, 0x1d); push_u8(blob, 1)
    push_uleb(blob, 0x03); push_uleb(blob, 0x08)
    push_uleb(blob, 0x11); push_uleb(blob, 0x01)
    push_uleb(blob, 0x12); push_uleb(blob, 0x06)
    push_uleb(blob, 0x58); push_uleb(blob, 0x0b)
    push_uleb(blob, 0x59); push_uleb(blob, 0x0b)
    push_u8(blob, 0); push_u8(blob, 0)
    push_u8(blob, 0)
    sections.push(HddSection { name: ".debug_abbrev", start: abbrev_start, end: blob.len() })

    let line_start = blob.len()
    push_line_program_v4(blob, "nested.kova", 0x1000, 0x2060, 10)
    sections.push(HddSection { name: ".debug_line", start: line_start, end: blob.len() })

    let info_start = blob.len()
    let cu_start = blob.len()
    push_u32(blob, 0); push_u16(blob, 4); push_u32(blob, 0); push_u8(blob, 8)
    push_uleb(blob, 1); push_u32(blob, 0)
    // outer [0x1000, 0x1040)
    push_uleb(blob, 2); push_cstr(blob, "outer"); push_u64(blob, 0x1000); push_u32(blob, 0x40)
    //   inner [0x2000, 0x2050) nested inside outer
    push_uleb(blob, 2); push_cstr(blob, "inner"); push_u64(blob, 0x2000); push_u32(blob, 0x50)
    //     inlined_helper [0x2010, 0x2020) nested inside inner (with 2-level nested inlined_leaf)
    push_uleb(blob, 4); push_cstr(blob, "inlined_helper"); push_u64(blob, 0x2010); push_u32(blob, 0x10)
    push_u8(blob, 1); push_u8(blob, 42)
    //       inlined_leaf [0x2012, 0x2018) nested inside inlined_helper
    push_uleb(blob, 3); push_cstr(blob, "inlined_leaf"); push_u64(blob, 0x2012); push_u32(blob, 0x06)
    push_u8(blob, 1); push_u8(blob, 77)
    push_u8(blob, 0) // end inlined_helper children
    push_u8(blob, 0) // end inner children
    //   inlined_after_inner [0x1020, 0x1030) sibling under outer after inner closes
    push_uleb(blob, 3); push_cstr(blob, "inlined_after_inner"); push_u64(blob, 0x1020); push_u32(blob, 0x10)
    push_u8(blob, 1); push_u8(blob, 99)
    push_u8(blob, 0) // end outer children
    push_u8(blob, 0) // end CU children
    patch_u32(blob, cu_start, builtin.lossy_to[u64](blob.len() - cu_start - 4))
    sections.push(HddSection { name: ".debug_info", start: info_start, end: blob.len() })

    let image = HddObject {
        bytes: blob, big_endian: false, address_size: 8,
        sections: sections, symbols: symbols, build_id: "",
    }
    defer hdd_destroy_object(image)

    // 0x2014 -> [inlined_leaf, inlined_helper, inner] and NOT outer (2-level nested inlined chain)
    let c0 = DomainVec[HddInlineFrame].new()
    defer c0.drop()
    let _ = hdd_symbolize(image, 0x2014, c0) catch { assert_msg(false, "0x2014 failed") }
    assert_eq(c0.len(), 3)
    assert_eq(c0.index_get(0).function_name, "inlined_leaf")
    assert_eq(c0.index_get(1).function_name, "inlined_helper")
    assert_eq(c0.index_get(1).line, 77)
    assert_eq(c0.index_get(2).function_name, "inner")
    assert_eq(c0.index_get(2).line, 42)

    // 0x201a -> [inlined_helper, inner] and NOT outer
    let c1 = DomainVec[HddInlineFrame].new()
    defer c1.drop()
    let _ = hdd_symbolize(image, 0x201a, c1) catch { assert_msg(false, "0x201a failed") }
    assert_eq(c1.len(), 2)
    assert_eq(c1.index_get(0).function_name, "inlined_helper")
    assert_eq(c1.index_get(1).function_name, "inner")
    assert_eq(c1.index_get(1).line, 42)

    // 0x2030 -> [inner]
    let c2 = DomainVec[HddInlineFrame].new()
    defer c2.drop()
    let _ = hdd_symbolize(image, 0x2030, c2) catch { assert_msg(false, "0x2030 failed") }
    assert_eq(c2.len(), 1)
    assert_eq(c2.index_get(0).function_name, "inner")

    // 0x1010 -> [outer]
    let c3 = DomainVec[HddInlineFrame].new()
    defer c3.drop()
    let _ = hdd_symbolize(image, 0x1010, c3) catch { assert_msg(false, "0x1010 failed") }
    assert_eq(c3.len(), 1)
    assert_eq(c3.index_get(0).function_name, "outer")

    // 0x1025 -> [inlined_after_inner, outer] (proves parents.pop() restored outer after inner closed)
    let c4 = DomainVec[HddInlineFrame].new()
    defer c4.drop()
    let _ = hdd_symbolize(image, 0x1025, c4) catch { assert_msg(false, "0x1025 failed") }
    assert_eq(c4.len(), 2)
    assert_eq(c4.index_get(0).function_name, "inlined_after_inner")
    assert_eq(c4.index_get(1).function_name, "outer")
    assert_eq(c4.index_get(1).line, 99)
}

@test("DWARF: CU range pruning skips >=100 non-matching CUs, supports DWARF4/5 ranges, asm CU, and line-tables-only")
fn test_dwarf_cu_range_pruning_and_fallbacks() {
    let blob = DomainBytes.new()
    let sections = DomainVec[HddSection].new()
    let symbols = DomainVec[HddSymbolTable].new()

    // .debug_abbrev:
    // 1: CU contiguous (children=1): low_pc, high_pc(data4), stmt_list
    // 2: Subprogram (children=0): name, low_pc, high_pc(data4)
    // 3: CU with ranges (children=1): ranges(sec_offset), stmt_list
    // 4: CU without ranges (asm, children=1): stmt_list
    // 5: CU line-tables-only (children=0): low_pc, high_pc(data4), stmt_list
    // 6: CU DWARF5 rnglistx (children=1): rnglists_base(sec_offset), ranges(rnglistx), stmt_list
    // 7: CU with DW_FORM_addr high_pc (children=1): low_pc(addr), high_pc(addr), stmt_list
    let abbrev_start = blob.len()
    push_uleb(blob, 1); push_uleb(blob, 0x11); push_u8(blob, 1)
    push_uleb(blob, 0x11); push_uleb(blob, 0x01)
    push_uleb(blob, 0x12); push_uleb(blob, 0x06)
    push_uleb(blob, 0x10); push_uleb(blob, 0x17)
    push_u8(blob, 0); push_u8(blob, 0)

    push_uleb(blob, 2); push_uleb(blob, 0x2e); push_u8(blob, 0)
    push_uleb(blob, 0x03); push_uleb(blob, 0x08)
    push_uleb(blob, 0x11); push_uleb(blob, 0x01)
    push_uleb(blob, 0x12); push_uleb(blob, 0x06)
    push_u8(blob, 0); push_u8(blob, 0)

    push_uleb(blob, 3); push_uleb(blob, 0x11); push_u8(blob, 1)
    push_uleb(blob, 0x55); push_uleb(blob, 0x17)
    push_uleb(blob, 0x10); push_uleb(blob, 0x17)
    push_u8(blob, 0); push_u8(blob, 0)

    push_uleb(blob, 4); push_uleb(blob, 0x11); push_u8(blob, 1)
    push_uleb(blob, 0x10); push_uleb(blob, 0x17)
    push_u8(blob, 0); push_u8(blob, 0)

    push_uleb(blob, 5); push_uleb(blob, 0x11); push_u8(blob, 0)
    push_uleb(blob, 0x11); push_uleb(blob, 0x01)
    push_uleb(blob, 0x12); push_uleb(blob, 0x06)
    push_uleb(blob, 0x10); push_uleb(blob, 0x17)
    push_u8(blob, 0); push_u8(blob, 0)

    push_uleb(blob, 6); push_uleb(blob, 0x11); push_u8(blob, 1)
    push_uleb(blob, 0x74); push_uleb(blob, 0x17)
    push_uleb(blob, 0x55); push_uleb(blob, 0x23)
    push_uleb(blob, 0x10); push_uleb(blob, 0x17)
    push_u8(blob, 0); push_u8(blob, 0)

    push_uleb(blob, 7); push_uleb(blob, 0x11); push_u8(blob, 1)
    push_uleb(blob, 0x11); push_uleb(blob, 0x01)
    push_uleb(blob, 0x12); push_uleb(blob, 0x01)
    push_uleb(blob, 0x10); push_uleb(blob, 0x17)
    push_u8(blob, 0); push_u8(blob, 0)

    push_u8(blob, 0)
    sections.push(HddSection { name: ".debug_abbrev", start: abbrev_start, end: blob.len() })

    // .debug_ranges (DWARF4): two disjoint ranges [0x3000, 0x3050) and [0x5000, 0x5050)
    let ranges_start = blob.len()
    push_u64(blob, 0x3000); push_u64(blob, 0x3050)
    push_u64(blob, 0x5000); push_u64(blob, 0x5050)
    push_u64(blob, 0); push_u64(blob, 0)
    sections.push(HddSection { name: ".debug_ranges", start: ranges_start, end: blob.len() })

    // .debug_rnglists (DWARF5):
    // offset 0: DW_RLE_start_length (0x07) for [0x6000, 0x6050) and [0x8000, 0x8050)
    // offset rnglists_base: 4-byte offset table entry [0] -> relative offset 4 (range [0xB000, 0xB050))
    let rnglists_start = blob.len()
    push_u8(blob, 0x07); push_u64(blob, 0x6000); push_uleb(blob, 0x50)
    push_u8(blob, 0x07); push_u64(blob, 0x8000); push_uleb(blob, 0x50)
    push_u8(blob, 0x00) // DW_RLE_end_of_list
    let rnglists_base = builtin.lossy_to[u64](blob.len() - rnglists_start)
    push_u32(blob, 4) // offset table entry 0 -> +4 from rnglists_base
    push_u8(blob, 0x07); push_u64(blob, 0xB000); push_uleb(blob, 0x50)
    push_u8(blob, 0x00)
    sections.push(HddSection { name: ".debug_rnglists", start: rnglists_start, end: blob.len() })

    // .debug_line programs
    let line_start = blob.len()
    let line_last_cu = builtin.lossy_to[u64](blob.len() - line_start)
    push_line_program_v4(blob, "cu_105.kova", 0x169000, 0x169100, 15)
    let line_d4 = builtin.lossy_to[u64](blob.len() - line_start)
    push_line_program_v4(blob, "d4_ranges.kova", 0x5000, 0x5050, 25)
    let line_d5 = builtin.lossy_to[u64](blob.len() - line_start)
    push_line_program_v4(blob, "d5_rnglists.kova", 0x8000, 0x8050, 35)
    let line_d5_idx = builtin.lossy_to[u64](blob.len() - line_start)
    push_line_program_v4(blob, "d5_rnglistx.kova", 0xB000, 0xB050, 55)
    let line_addr_hi = builtin.lossy_to[u64](blob.len() - line_start)
    push_line_program_v4(blob, "addr_highpc.kova", 0xC000, 0xC040, 65)
    let line_asm = builtin.lossy_to[u64](blob.len() - line_start)
    push_line_program_v4(blob, "asm_unit.s", 0x9000, 0x9040, 45)
    let line_only = builtin.lossy_to[u64](blob.len() - line_start)
    push_line_program_v4(blob, "line_only.kova", 0xA000, 0xA040, 20)
    sections.push(HddSection { name: ".debug_line", start: line_start, end: blob.len() })

    let info_start = blob.len()

    // 105 poisoned non-matching CUs: invalid child abbrev 99 + invalid stmt_list 0x7fffff00.
    // If ANY non-matching CU is not pruned at root attributes, symbolization errors immediately.
    for cu in 0..105 {
        let cu_start = blob.len()
        let base: u64 = 0x100000 + builtin.lossy_to[u64](cu) * 0x1000
        push_u32(blob, 0); push_u16(blob, 4); push_u32(blob, 0); push_u8(blob, 8)
        push_uleb(blob, 1); push_u64(blob, base); push_u32(blob, 0x100); push_u32(blob, 0x7fffff00)
        push_uleb(blob, 99) // poison child DIE: must never be read when CU is pruned
        push_u8(blob, 0)
        patch_u32(blob, cu_start, builtin.lossy_to[u64](blob.len() - cu_start - 4))
    }

    // CU #105: valid contiguous target CU
    let cu105 = blob.len()
    let base105: u64 = 0x169000
    push_u32(blob, 0); push_u16(blob, 4); push_u32(blob, 0); push_u8(blob, 8)
    push_uleb(blob, 1); push_u64(blob, base105); push_u32(blob, 0x100); push_u32(blob, line_last_cu)
    push_uleb(blob, 2); push_cstr(blob, "fn_cu_105"); push_u64(blob, base105); push_u32(blob, 0x80)
    push_u8(blob, 0)
    patch_u32(blob, cu105, builtin.lossy_to[u64](blob.len() - cu105 - 4))

    // DWARF4 non-contiguous .debug_ranges CU
    let cu_d4 = blob.len()
    push_u32(blob, 0); push_u16(blob, 4); push_u32(blob, 0); push_u8(blob, 8)
    push_uleb(blob, 3); push_u32(blob, 0); push_u32(blob, line_d4)
    push_uleb(blob, 2); push_cstr(blob, "fn_d4_noncontig"); push_u64(blob, 0x5000); push_u32(blob, 0x50)
    push_u8(blob, 0)
    patch_u32(blob, cu_d4, builtin.lossy_to[u64](blob.len() - cu_d4 - 4))

    // DWARF5 non-contiguous .debug_rnglists CU
    let cu_d5 = blob.len()
    push_u32(blob, 0); push_u16(blob, 5); push_u8(blob, 1); push_u8(blob, 8); push_u32(blob, 0)
    push_uleb(blob, 3); push_u32(blob, 0); push_u32(blob, line_d5)
    push_uleb(blob, 2); push_cstr(blob, "fn_d5_noncontig"); push_u64(blob, 0x8000); push_u32(blob, 0x50)
    push_u8(blob, 0)
    patch_u32(blob, cu_d5, builtin.lossy_to[u64](blob.len() - cu_d5 - 4))

    // DWARF5 DW_FORM_rnglistx + DW_AT_rnglists_base CU
    let cu_d5_idx = blob.len()
    push_u32(blob, 0); push_u16(blob, 5); push_u8(blob, 1); push_u8(blob, 8); push_u32(blob, 0)
    push_uleb(blob, 6); push_u32(blob, rnglists_base); push_uleb(blob, 0); push_u32(blob, line_d5_idx)
    push_uleb(blob, 2); push_cstr(blob, "fn_d5_rnglistx"); push_u64(blob, 0xB000); push_u32(blob, 0x50)
    push_u8(blob, 0)
    patch_u32(blob, cu_d5_idx, builtin.lossy_to[u64](blob.len() - cu_d5_idx - 4))

    // Contiguous CU with DW_FORM_addr DW_AT_high_pc
    let cu_addr_hi = blob.len()
    push_u32(blob, 0); push_u16(blob, 4); push_u32(blob, 0); push_u8(blob, 8)
    push_uleb(blob, 7); push_u64(blob, 0xC000); push_u64(blob, 0xC040); push_u32(blob, line_addr_hi)
    push_uleb(blob, 2); push_cstr(blob, "fn_addr_highpc"); push_u64(blob, 0xC000); push_u32(blob, 0x40)
    push_u8(blob, 0)
    patch_u32(blob, cu_addr_hi, builtin.lossy_to[u64](blob.len() - cu_addr_hi - 4))

    // -gline-tables-only CU: has CU [0xA000, 0xA040) and stmt_list, NO subprogram DIEs
    let cu_lo = blob.len()
    push_u32(blob, 0); push_u16(blob, 4); push_u32(blob, 0); push_u8(blob, 8)
    push_uleb(blob, 5); push_u64(blob, 0xA000); push_u32(blob, 0x40); push_u32(blob, line_only)
    patch_u32(blob, cu_lo, builtin.lossy_to[u64](blob.len() - cu_lo - 4))

    // Hand-written assembly CU: no CU-level range attrs at all
    let cu_asm = blob.len()
    push_u32(blob, 0); push_u16(blob, 4); push_u32(blob, 0); push_u8(blob, 8)
    push_uleb(blob, 4); push_u32(blob, line_asm)
    push_uleb(blob, 2); push_cstr(blob, "asm_stub"); push_u64(blob, 0x9000); push_u32(blob, 0x40)
    push_u8(blob, 0)
    patch_u32(blob, cu_asm, builtin.lossy_to[u64](blob.len() - cu_asm - 4))

    sections.push(HddSection { name: ".debug_info", start: info_start, end: blob.len() })

    let image = HddObject {
        bytes: blob, big_endian: false, address_size: 8,
        sections: sections, symbols: symbols, build_id: "",
    }
    defer hdd_destroy_object(image)

    // (a) 105 poisoned CUs skipped without touching child DIEs or .debug_line; CU #105 matched
    let c105 = DomainVec[HddInlineFrame].new()
    defer c105.drop()
    let _ = hdd_symbolize(image, base105 + 0x10, c105) catch { assert_msg(false, "CU 105 failed") }
    assert_eq(c105.len(), 1)
    assert_eq(c105.index_get(0).function_name, "fn_cu_105")
    assert_eq(c105.index_get(0).file, "cu_105.kova")

    // (b1) DWARF4 .debug_ranges non-contiguous CU
    let cd4 = DomainVec[HddInlineFrame].new()
    defer cd4.drop()
    let _ = hdd_symbolize(image, 0x5020, cd4) catch { assert_msg(false, "DWARF4 ranges failed") }
    assert_eq(cd4.len(), 1)
    assert_eq(cd4.index_get(0).function_name, "fn_d4_noncontig")
    assert_eq(cd4.index_get(0).file, "d4_ranges.kova")

    // (b2) DWARF5 .debug_rnglists non-contiguous CU
    let cd5 = DomainVec[HddInlineFrame].new()
    defer cd5.drop()
    let _ = hdd_symbolize(image, 0x8020, cd5) catch { assert_msg(false, "DWARF5 rnglists failed") }
    assert_eq(cd5.len(), 1)
    assert_eq(cd5.index_get(0).function_name, "fn_d5_noncontig")
    assert_eq(cd5.index_get(0).file, "d5_rnglists.kova")

    // (b3) DWARF5 DW_FORM_rnglistx + DW_AT_rnglists_base CU
    let cd5x = DomainVec[HddInlineFrame].new()
    defer cd5x.drop()
    let _ = hdd_symbolize(image, 0xB020, cd5x) catch { assert_msg(false, "DWARF5 rnglistx failed") }
    assert_eq(cd5x.len(), 1)
    assert_eq(cd5x.index_get(0).function_name, "fn_d5_rnglistx")
    assert_eq(cd5x.index_get(0).file, "d5_rnglistx.kova")

    // (b4) Contiguous CU with DW_FORM_addr DW_AT_high_pc
    let caddr = DomainVec[HddInlineFrame].new()
    defer caddr.drop()
    let _ = hdd_symbolize(image, 0xC020, caddr) catch { assert_msg(false, "DW_FORM_addr high_pc failed") }
    assert_eq(caddr.len(), 1)
    assert_eq(caddr.index_get(0).function_name, "fn_addr_highpc")
    assert_eq(caddr.index_get(0).file, "addr_highpc.kova")

    // (c) Assembly CU without CU-level ranges
    let casm = DomainVec[HddInlineFrame].new()
    defer casm.drop()
    let _ = hdd_symbolize(image, 0x9010, casm) catch { assert_msg(false, "asm CU failed") }
    assert_eq(casm.len(), 1)
    assert_eq(casm.index_get(0).function_name, "asm_stub")
    assert_eq(casm.index_get(0).file, "asm_unit.s")

    // (d) -gline-tables-only CU (has CU ranges, zero subprograms) falls back to .debug_line
    let clo = DomainVec[HddInlineFrame].new()
    defer clo.drop()
    let _ = hdd_symbolize(image, 0xA010, clo) catch { assert_msg(false, "line-tables-only failed") }
    assert_eq(clo.len(), 1)
    assert_eq(clo.index_get(0).file, "line_only.kova")
    assert_eq(clo.index_get(0).line, 21)
}
"""


class TestHostDebugDwarfSymbolize(unittest.TestCase):
    def test_dwarf_nested_and_cu_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pkg = Path(td)
            shutil.copy(ROOT / "compiler" / "host_debug_dwarf.kova", pkg / "host_debug_dwarf.kova")
            sym_src = (ROOT / "compiler" / "host_debug_symbolize.kova").read_text(encoding="utf-8")
            marker = "// rt_debug.h wire formats"
            self.assertIn(marker, sym_src)
            (pkg / "host_debug_symbolize.kova").write_text(sym_src.split(marker, 1)[0], encoding="utf-8")
            (pkg / "runtime_abi.kova").write_text("package kova_stage1\n", encoding="utf-8")
            (pkg / "host_platform.kova").write_text(HOST_PLATFORM_STUB, encoding="utf-8")
            (pkg / "build_cas.kova").write_text(BUILD_CAS_STUB, encoding="utf-8")
            (pkg / "host_debug_format.kova").write_text(HOST_DEBUG_FORMAT_STUB, encoding="utf-8")
            test_file = pkg / "test_dwarf_symbolize.kova"
            test_file.write_text(DWARF_TEST_KOVA, encoding="utf-8")

            env = os.environ.copy()
            env["KOVA_SOURCE_ROOT"] = str(ROOT)
            env["KOVA_NO_CACHE"] = "1"
            proc = subprocess.run(
                [str(KOVA_BIN), "test", "--sanitize=mem", str(test_file)],
                cwd=pkg,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
            self.assertIn("[PASS] test_dwarf_nested_subprogram_and_inlined", proc.stdout)
            self.assertIn("[PASS] test_dwarf_cu_range_pruning_and_fallbacks", proc.stdout)


if __name__ == "__main__":
    unittest.main()
