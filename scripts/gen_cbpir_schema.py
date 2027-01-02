#!/usr/bin/env python3
"""Generate and verify CBPIR v1 wire schema constants, POD layouts, and Direct decoders.

Single declarative source of truth: compiler/pir/cbpir_schema.json
Generated marked sections:
  - compiler/pir/cbpir_format.kova
  - compiler/backend/llvm/bridge/cbpir_wire.h
  - compiler/direct_common/direct_cbpir.kova

Usage:
  python3 -B scripts/gen_cbpir_schema.py            # regenerate marked sections
  python3 -B scripts/gen_cbpir_schema.py --check    # verify zero drift (exit 1 on mismatch)
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SCHEMA = ROOT / "compiler/pir/cbpir_schema.json"
DEFAULT_KOVA = ROOT / "compiler/pir/cbpir_format.kova"
DEFAULT_CPP = ROOT / "compiler/backend/llvm/bridge/cbpir_wire.h"
DEFAULT_DIRECT = ROOT / "compiler/direct_common/direct_cbpir.kova"

KOVA_BEGIN = "// BEGIN GENERATED CBPIR SCHEMA"
KOVA_END = "// END GENERATED CBPIR SCHEMA"
CPP_BEGIN = "/* BEGIN GENERATED CBPIR SCHEMA */"
CPP_END = "/* END GENERATED CBPIR SCHEMA */"
DIRECT_BEGIN = "    // BEGIN GENERATED CBPIR DIRECT DECODERS"
DIRECT_END = "    // END GENERATED CBPIR DIRECT DECODERS"

INT_WIDTHS = {"u8": 8, "u16": 16, "u32": 32, "u64": 64}
CPP_TYPES = {"u8": "uint8_t", "u16": "uint16_t", "u32": "uint32_t", "u64": "uint64_t"}
CPP_LITERAL_SUFFIX = {"u8": "u", "u16": "u", "u32": "u", "u64": "ull"}
HEX_DIGITS = {"u8": 2, "u16": 4, "u32": 8, "u64": 16}

ARRAY_RE = re.compile(r"^\[(\d+)\](u8|u16|u32|u64)$")


def parse_field_type(ftype: str) -> tuple[str, int, int]:
    """Return (scalar_type, count, total_bytes)."""
    m = ARRAY_RE.match(ftype)
    if m:
        count = int(m.group(1))
        elem = m.group(2)
        return elem, count, count * (INT_WIDTHS[elem] // 8)
    if ftype in INT_WIDTHS:
        return ftype, 1, INT_WIDTHS[ftype] // 8
    raise ValueError(f"unsupported field type: {ftype!r}")


def compute_fingerprint(schema: dict) -> tuple[str, int]:
    """Return canonical SHA-256 hex digest and truncated 64-bit integer fingerprint."""
    canonical = json.dumps(schema, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()
    return digest, int(digest[:16], 16)


def validate_schema(schema: dict) -> list[str]:
    """Validate structural invariants of cbpir_schema.json."""
    errors: list[str] = []
    if schema.get("schema_version") != 1:
        errors.append(f"unsupported schema_version: {schema.get('schema_version')!r}")

    wf = schema.get("wire_format", {})
    if wf.get("endianness") != "little":
        errors.append(f"expected little-endian wire format, got {wf.get('endianness')!r}")
    align = wf.get("section_alignment", 0)
    if align <= 0 or (align & (align - 1)) != 0:
        errors.append(f"invalid section_alignment: {align!r}")

    header_size = wf.get("header_size", -1)
    dir_entry_size = wf.get("dir_entry_size", -1)
    section_count = wf.get("section_count", -1)
    payload_offset = wf.get("payload_offset", -1)
    if payload_offset != header_size + section_count * dir_entry_size:
        errors.append(
            f"payload_offset {payload_offset} != {header_size} + {section_count} * {dir_entry_size}"
        )

    blake3_off = wf.get("blake3_offset", -1)
    blake3_len = wf.get("blake3_len", -1)
    if blake3_off < 0 or blake3_len <= 0 or blake3_off + blake3_len > header_size:
        errors.append(f"invalid blake3 range [{blake3_off}, {blake3_off + blake3_len}) for header {header_size}")

    records = schema.get("records", [])
    rec_by_name: dict[str, dict] = {}
    for rec in records:
        rname = rec["name"]
        if rname in rec_by_name:
            errors.append(f"duplicate record name: {rname}")
            continue
        rec_by_name[rname] = rec
        size = rec["size"]
        ralign = rec["align"]
        if ralign <= 0 or (ralign & (ralign - 1)) != 0:
            errors.append(f"{rname}: align {ralign} must be a power of two")
        if size <= 0 or size % ralign != 0:
            errors.append(f"{rname}: size {size} must be positive multiple of align {ralign}")
        prev_end = 0
        max_field_align = 1
        seen_fields: set[str] = set()
        for f in rec.get("fields", []):
            fname = f["name"]
            if fname in seen_fields:
                errors.append(f"{rname}: duplicate field {fname}")
            seen_fields.add(fname)
            try:
                elem, _count, expected_sz = parse_field_type(f["type"])
            except ValueError as exc:
                errors.append(f"{rname}.{fname}: {exc}")
                continue
            ealign = INT_WIDTHS[elem] // 8
            max_field_align = max(max_field_align, ealign)
            foff = f["offset"]
            fsz = f["size"]
            if fsz != expected_sz:
                errors.append(f"{rname}.{fname}: size {fsz} != expected {expected_sz} for {f['type']}")
            if foff != prev_end:
                errors.append(f"{rname}.{fname}: offset {foff} != expected packed C offset {prev_end}")
            if foff % ealign != 0:
                errors.append(f"{rname}.{fname}: offset {foff} not aligned to {ealign}")
            prev_end = foff + fsz
        if prev_end != size:
            errors.append(f"{rname}: final field end {prev_end} != record size {size}")
        if max_field_align != ralign:
            errors.append(f"{rname}: natural align {max_field_align} != declared align {ralign}")

    if "CbpirHeader" in rec_by_name:
        hdr = rec_by_name["CbpirHeader"]
        if hdr["size"] != header_size:
            errors.append("CbpirHeader size mismatch with wire_format.header_size")
        hdr_fields = {f["name"]: f for f in hdr.get("fields", [])}
        b3 = hdr_fields.get("blake3")
        if b3 is None:
            errors.append("CbpirHeader missing blake3 field")
        else:
            if blake3_off != b3["offset"]:
                errors.append(
                    f"wire_format.blake3_offset {blake3_off} != CbpirHeader.blake3.offset {b3['offset']}"
                )
            if blake3_len != b3["size"]:
                errors.append(
                    f"wire_format.blake3_len {blake3_len} != CbpirHeader.blake3.size {b3['size']}"
                )
    if "CbpirSectionDir" in rec_by_name and rec_by_name["CbpirSectionDir"]["size"] != dir_entry_size:
        errors.append("CbpirSectionDir size mismatch with wire_format.dir_entry_size")

    sections = schema.get("sections", [])
    if len(sections) != section_count:
        errors.append(f"section count mismatch: {len(sections)} != {section_count}")
    for expected_id, sec in enumerate(sections, 1):
        if sec["id"] != expected_id:
            errors.append(f"section {sec['name']}: id {sec['id']} != expected {expected_id}")
        stride = sec["stride"]
        if stride <= 0:
            errors.append(f"section {sec['name']}: invalid stride {stride}")
        rec_name = sec.get("record")
        elem_type = sec.get("element_type")
        if rec_name is not None and elem_type is not None:
            errors.append(f"section {sec['name']}: must specify record or element_type, not both")
        elif rec_name is not None:
            if rec_name not in rec_by_name:
                errors.append(f"section {sec['name']}: unknown record {rec_name}")
            elif rec_by_name[rec_name]["size"] != stride:
                errors.append(
                    f"section {sec['name']}: stride {stride} != {rec_name}.size {rec_by_name[rec_name]['size']}"
                )
        elif elem_type is not None:
            if elem_type not in INT_WIDTHS:
                errors.append(f"section {sec['name']}: unknown element_type {elem_type!r}")
            else:
                elem_bytes = INT_WIDTHS[elem_type] // 8
                if stride != elem_bytes:
                    errors.append(
                        f"section {sec['name']}: stride {stride} != sizeof({elem_type}) {elem_bytes}"
                    )
        else:
            errors.append(f"section {sec['name']}: must specify either record or element_type")

    opcodes = schema.get("opcodes", [])
    op_count = schema.get("opcode_count", -1)
    if len(opcodes) != op_count:
        errors.append(f"opcode count mismatch: {len(opcodes)} != {op_count}")
    seen_op_names: set[str] = set()
    for expected_id, op in enumerate(opcodes):
        if op["id"] != expected_id:
            errors.append(f"opcode {op['name']}: id {op['id']} != expected {expected_id}")
        if op["name"] in seen_op_names:
            errors.append(f"duplicate opcode name: {op['name']}")
        seen_op_names.add(op["name"])
        if not isinstance(op.get("ops"), str) or not op["ops"].strip():
            errors.append(f"opcode {op['name']}: missing operand shape description")

    for ename, espec in schema.get("enums", {}).items():
        width = INT_WIDTHS[espec["type"]]
        max_val = (1 << width) - 1
        seen_vals: set[int] = set()
        seen_names: set[str] = set()
        for entry in espec["values"]:
            name, val = entry["name"], entry["value"]
            if name in seen_names:
                errors.append(f"enum {ename}: duplicate name {name}")
            seen_names.add(name)
            if val in seen_vals:
                errors.append(f"enum {ename}: duplicate value {val} ({name})")
            seen_vals.add(val)
            if not (0 <= val <= max_val):
                errors.append(f"enum {ename}.{name}: value {val} out of range for {espec['type']}")
        if "count" in espec and espec["count"] != len(espec["values"]):
            errors.append(f"enum {ename}: count {espec['count']} != len {len(espec['values'])}")

    for gname, gspec in schema.get("flags", {}).items():
        width = INT_WIDTHS[gspec["type"]]
        bits_by_target: dict[str, dict[int, str]] = {"kova": {}, "cpp": {}}
        all_values: dict[str, int] = {}
        for entry in gspec.get("bits", []):
            bit = entry["bit"]
            if not (0 <= bit < width):
                errors.append(f"flag {gname}.{entry['name']}: bit {bit} out of range [0, {width})")
            targets = entry.get("emit", ["kova", "cpp"])
            for tgt in targets:
                if bit in bits_by_target[tgt]:
                    errors.append(
                        f"flag {gname}: duplicate bit {bit} for {tgt} "
                        f"({bits_by_target[tgt][bit]} vs {entry['name']})"
                    )
                bits_by_target[tgt][bit] = entry["name"]
            all_values[entry["name"]] = 1 << bit
        for fentry in gspec.get("fields", []):
            fval = fentry["value"]
            if not (0 <= fval < (1 << width)):
                errors.append(f"flag {gname}.{fentry['name']}: value {fval} exceeds {gspec['type']}")
            all_values[fentry["name"]] = fval
        for dentry in gspec.get("derived_masks", []):
            if not (0 <= dentry["value"] < (1 << width)):
                errors.append(f"flag {gname}.{dentry['name']}: mask exceeds {gspec['type']}")
        for aentry in gspec.get("aliases", []):
            tgt = aentry["target"]
            if tgt not in all_values or all_values[tgt] != aentry["value"]:
                errors.append(f"flag {gname}.{aentry['name']}: alias target mismatch with {tgt}")

    return errors


def _fmt_hex(val: int, ftype: str) -> str:
    return f"0x{val:0{HEX_DIGITS[ftype]}x}"


def _flag_group_mask(gspec: dict) -> int:
    mask = 0
    for entry in gspec.get("bits", []):
        mask |= 1 << entry["bit"]
    for fentry in gspec.get("fields", []):
        if fentry["name"].endswith("_MASK"):
            mask |= fentry["value"]
    return mask


def render_kova(schema: dict, digest: str, fp64: int) -> str:
    wf = schema["wire_format"]
    sections = schema["sections"]
    strides_csv = ", ".join(str(s["stride"]) for s in sections)
    lines: list[str] = [
        KOVA_BEGIN,
        "// AUTO-GENERATED by scripts/gen_cbpir_schema.py from compiler/pir/cbpir_schema.json.",
        "// Do NOT edit by hand. Regenerate with: python3 -B scripts/gen_cbpir_schema.py",
        "",
        "// ---------------------------------------------------------------------------",
        "// Wire Constants & Schema ABI Fingerprint",
        "// ---------------------------------------------------------------------------",
        f'pub const CBPIR_SCHEMA_FINGERPRINT_HEX: String = "{digest}"',
        f"pub const CBPIR_SCHEMA_FINGERPRINT_U64: u64 = 0x{fp64:016x}",
        f'pub const CBPIR_MAGIC: u32 = {wf["magic_hex"]} // "CBPR" little-endian',
        f'pub const CBPIR_VERSION: u16 = {wf["version"]}',
        f'pub const CBPIR_HEADER_SIZE: u16 = {wf["header_size"]}',
        f'pub const CBPIR_SECTION_COUNT: u32 = {wf["section_count"]}',
        f'pub const CBPIR_DIR_ENTRY_SIZE: u32 = {wf["dir_entry_size"]}',
        f'pub const CBPIR_PAYLOAD_OFFSET: i64 = {wf["payload_offset"]} // {wf["header_size"]} + {wf["section_count"]} * {wf["dir_entry_size"]}',
        f'pub const CBPIR_NONE: u32 = 0x{wf["none_sentinel"]:08x}',
        f'pub const CBPIR_MAX_BYTES: i64 = {wf["max_bytes"]}',
        f'pub const CBPIR_BLAKE3_OFFSET: i64 = {wf["blake3_offset"]}',
        f'pub const CBPIR_BLAKE3_LEN: i64 = {wf["blake3_len"]}',
        f'pub const CBPIR_TYLAYOUT_MAGIC: u32 = {wf["tylayout_magic_hex"]} // "CLYT" little-endian',
        f'pub const CBPIR_TYLAYOUT_VERSION: u32 = {wf["tylayout_version"]}',
        f'pub const CBPIR_TYLAYOUT_FOOTER_WORDS: i64 = {wf["tylayout_footer_words"]}',
        "",
        "// Section Directory Kinds (1..14)",
    ]
    for sec in sections:
        lines.append(f'pub const {sec["name"]}: u32 = {sec["id"]}')
    lines.append("")
    lines.append(f'pub const CBPIR_SECTION_STRIDES: [{len(sections)}]i64 = [{strides_csv}]')
    lines.append("")
    by_stride: dict[int, list[int]] = {}
    for idx, sec in enumerate(sections):
        by_stride.setdefault(sec["stride"], []).append(idx)
    lines.append("pub fn cbpir_section_stride(idx: i64) -> i64 {")
    ordered = sorted(by_stride.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    for stride, idxs in ordered[:-1]:
        cond = " || ".join(f"idx == {i}" for i in idxs)
        lines.append(f"    if {cond} {{ return {stride} }}")
    lines.append(f"    return {ordered[-1][0]}")
    lines.append("}")
    lines.append("")

    flags = schema["flags"]
    gs = flags["module_flags"]
    lines.append("// Module Flags (CbpirHeader.module_flags)")
    for b in gs["bits"]:
        if "kova" in b.get("emit", ["kova", "cpp"]):
            lines.append(f'pub const {b["name"]}: {gs["type"]} = {_fmt_hex(1 << b["bit"], gs["type"])}')
    lines.append(f'pub const {gs["mask_name"]}: {gs["type"]} = {_fmt_hex(_flag_group_mask(gs), gs["type"])}')
    lines.append("")

    tk = schema["enums"]["type_kind"]
    lines.append(f'// Type Kinds (CbpirType.kind — {tk["type"]})')
    for e in tk["values"]:
        lines.append(f'pub const {e["name"]}: {tk["type"]} = {e["value"]}')
    lines.append(f'pub const {tk["count_name"]}: {tk["type"]} = {tk["count"]}')
    lines.append("")

    for gname, title in [
        ("type_flags", "Type Flags (CbpirType.flags — u8)"),
        ("field_flags", "Field Flags (CbpirField.flags)"),
    ]:
        gs = flags[gname]
        lines.append(f"// {title}")
        for b in gs["bits"]:
            if "comment" in b:
                lines.append(f'// {b["comment"]}')
            if "kova" in b.get("emit", ["kova", "cpp"]):
                lines.append(f'pub const {b["name"]}: {gs["type"]} = {_fmt_hex(1 << b["bit"], gs["type"])}')
        lines.append(f'pub const {gs["mask_name"]}: {gs["type"]} = {_fmt_hex(_flag_group_mask(gs), gs["type"])}')
        lines.append("")

    for gname, title in [
        ("type_layout_flags", "Type Layout Flags (CbpirTypeLayout.layout_flags)"),
        ("field_layout_flags", "Field Layout Flags (CbpirFieldLayout.flags)"),
    ]:
        if gname not in flags:
            continue
        gs = flags[gname]
        lines.append(f"// {title}")
        for b in gs["bits"]:
            lines.append(f'pub const {b["name"]}: {gs["type"]} = {_fmt_hex(1 << b["bit"], gs["type"])}')
        for fld in gs.get("fields", []):
            val_str = str(fld["value"]) if fld.get("decimal") else _fmt_hex(fld["value"], gs["type"])
            lines.append(f'pub const {fld["name"]}: {gs["type"]} = {val_str}')
        lines.append(f'pub const {gs["mask_name"]}: {gs["type"]} = {_fmt_hex(_flag_group_mask(gs), gs["type"])}')
        lines.append("")

    gk = schema["enums"]["global_kind"]
    lines.append("// Global Kinds & Flags")
    for e in gk["values"]:
        lines.append(f'pub const {e["name"]}: {gk["type"]} = {e["value"]}')
    lines.append("")
    gf = flags["global_flags"]
    for b in gf["bits"]:
        lines.append(f'pub const {b["name"]}: {gf["type"]} = {_fmt_hex(1 << b["bit"], gf["type"])}')
    lines.append(f'pub const {gf["mask_name"]}: {gf["type"]} = {_fmt_hex(_flag_group_mask(gf), gf["type"])}')
    lines.append("")

    ff = flags["func_flags"]
    lines.append("// Function Declaration Flags (CbpirFuncDecl.flags)")
    for b in ff["bits"]:
        if "kova" in b.get("emit", ["kova", "cpp"]):
            lines.append(f'pub const {b["name"]}: {ff["type"]} = {_fmt_hex(1 << b["bit"], ff["type"])}')
    for dm in ff.get("derived_masks", []):
        lines.append(f'pub const {dm["name"]}: {ff["type"]} = {_fmt_hex(dm["value"], ff["type"])}')
    lines.append(f'pub const {ff["mask_name"]}: {ff["type"]} = {_fmt_hex(_flag_group_mask(ff), ff["type"])}')
    fe = flags["func_effect_bits"]
    for b in fe["bits"]:
        if "kova" in b.get("emit", ["kova", "cpp"]):
            vis = "" if b.get("kova_private") else "pub "
            lines.append(f'{vis}const {b["name"]}: {fe["type"]} = {_fmt_hex(1 << b["bit"], fe["type"])}')
    for fld in fe.get("fields", []):
        val_str = str(fld["value"]) if fld["name"].endswith("_SHIFT") else _fmt_hex(fld["value"], fe["type"])
        lines.append(f'pub const {fld["name"]}: {fe["type"]} = {val_str}')
    slr = schema["enums"]["sl_role"]
    for e in slr["values"]:
        lines.append(f'pub const {e["name"]}: {slr["type"]} = {e["value"]}')
    lines.append("")

    bf = flags["block_flags"]
    lines.append("// Block Flags (CbpirBlock.flags)")
    for b in bf["bits"]:
        lines.append(f'pub const {b["name"]}: {bf["type"]} = {_fmt_hex(1 << b["bit"], bf["type"])}')
    lines.append(f'pub const {bf["mask_name"]}: {bf["type"]} = {_fmt_hex(_flag_group_mask(bf), bf["type"])}')
    lines.append("")

    lines.append("// ---------------------------------------------------------------------------")
    lines.append(f'// Dense Numeric Opcodes (0..{schema["opcode_count"] - 1} — ZERO string opcodes!)')
    lines.append("// ---------------------------------------------------------------------------")
    cur_group = None
    for op in schema["opcodes"]:
        if op["group"] != cur_group:
            if cur_group is not None:
                lines.append("")
            cur_group = op["group"]
            lines.append(f"// Group {cur_group}")
        lines.append(f'pub const {op["name"]}: u16 = {op["id"]}')
    lines.append(f'pub const {schema["opcode_count_name"]}: u16 = {schema["opcode_count"]}')
    lines.append("")
    simd = schema["enums"]["simd_op"]
    kova_simd = set(simd.get("kova_exports", []))
    for e in simd["values"]:
        if e["name"] in kova_simd:
            lines.append(f'pub const {e["name"]}: {simd.get("kova_type", simd["type"])} = {e["value"]}')
    lines.append("")

    instf = flags["inst_flags"]
    lines.append("// Instruction Flags (CbpirInst.flags — u16)")
    for b in instf["bits"]:
        if "kova" in b.get("emit", ["kova", "cpp"]):
            lines.append(f'pub const {b["name"]}: {instf["type"]} = {_fmt_hex(1 << b["bit"], instf["type"])}')
    for fld in instf.get("fields", []):
        val_str = str(fld["value"]) if fld.get("decimal") else _fmt_hex(fld["value"], instf["type"])
        lines.append(f'pub const {fld["name"]}: {instf["type"]} = {val_str}')
    for al in instf.get("aliases", []):
        if "kova" in al.get("emit", ["kova", "cpp"]):
            lines.append(f'pub const {al["name"]}: {instf["type"]} = {al["target"]}')
    lines.append(f'pub const {instf["mask_name"]}: {instf["type"]} = {_fmt_hex(_flag_group_mask(instf), instf["type"])}')
    lines.append("")

    lines.append("// Sub-opcode / Modifier Constants")
    for ename in [
        "atomic_ord", "atomic_rmw_op", "intop_kind", "update_op", "wrap_kind",
        "pattern_kind", "box_op", "chan_op", "mem_op", "const_sub_kind", "extra_tag",
    ]:
        es = schema["enums"][ename]
        for e in es["values"]:
            lines.append(f'pub const {e["name"]}: {es["type"]} = {e["value"]}')
        lines.append("")

    lines.append("// ---------------------------------------------------------------------------")
    lines.append("// Generated Wire Record Sizes & Field Byte Offsets")
    lines.append("// ---------------------------------------------------------------------------")
    for rec in schema["records"]:
        pfx = rec["prefix"]
        lines.append(f'pub const CBPIR_{pfx}_SIZE: i64 = {rec["size"]}')
        for f in rec["fields"]:
            lines.append(f'pub const CBPIR_{pfx}_OFF_{f["name"].upper()}: i64 = {f["offset"]}')
        lines.append("")

    lines.append("// ---------------------------------------------------------------------------")
    lines.append("// Fixed-Stride @repr(.c) Wire Records (Byte-Identical to cbpir_wire.h)")
    lines.append("// ---------------------------------------------------------------------------")
    for rec in schema["records"]:
        lines.append("@repr(.c)")
        lines.append(f'pub struct {rec["name"]} {{')
        for f in rec["fields"]:
            lines.append(f'    pub {f["name"]}: {f["type"]},')
        lines.append("}")
        lines.append("")

    while lines and lines[-1] == "":
        lines.pop()
    lines.append(KOVA_END)
    return "\n".join(lines)


def _cpp_enum(ename: str, underlying: str, entries: list[tuple[str, str]]) -> list[str]:
    out = [f"enum {ename} : {underlying} {{"]
    for name, val in entries:
        out.append(f"    {name} = {val},")
    out.append("};")
    return out


def render_cpp(schema: dict, digest: str, fp64: int) -> str:
    """Render idiomatic, readable multiline C++20 declarations from cbpir_schema.json."""
    wf = schema["wire_format"]
    sections = schema["sections"]
    flags = schema["flags"]
    enums = schema["enums"]
    lines: list[str] = [
        CPP_BEGIN,
        "// AUTO-GENERATED by scripts/gen_cbpir_schema.py from compiler/pir/cbpir_schema.json.",
        "// Do NOT edit by hand. Regenerate with: python3 -B scripts/gen_cbpir_schema.py",
        f'inline constexpr const char *CBPIR_SCHEMA_FINGERPRINT_HEX = "{digest}";',
        f"inline constexpr uint64_t CBPIR_SCHEMA_FINGERPRINT_U64 = UINT64_C(0x{fp64:016x});",
        f'inline constexpr uint32_t CBPIR_MAGIC = {wf["magic_hex"]}u;',
        f'inline constexpr uint16_t CBPIR_VERSION = {wf["version"]}u;',
        f'inline constexpr uint16_t CBPIR_HEADER_SIZE = {wf["header_size"]}u;',
        f'inline constexpr uint32_t CBPIR_SECTION_COUNT = {wf["section_count"]}u;',
        f'inline constexpr uint32_t CBPIR_DIR_ENTRY_SIZE = {wf["dir_entry_size"]}u;',
        "inline constexpr uint32_t CBPIR_PAYLOAD_OFFSET =",
        "    CBPIR_HEADER_SIZE + CBPIR_SECTION_COUNT * CBPIR_DIR_ENTRY_SIZE;",
        f'inline constexpr uint32_t CBPIR_NONE = 0x{wf["none_sentinel"]:08X}u;',
        f'inline constexpr uint32_t CBPIR_TYLAYOUT_MAGIC = {wf["tylayout_magic_hex"]}u;',
        f'inline constexpr uint32_t CBPIR_TYLAYOUT_VERSION = {wf["tylayout_version"]}u;',
        f'inline constexpr uint32_t CBPIR_TYLAYOUT_FOOTER_WORDS = {wf["tylayout_footer_words"]}u;',
    ]

    sec_entries = [(s["name"], f'{s["id"]}u') for s in sections]
    lines.extend(_cpp_enum("CbpirSectionKind", "uint32_t", sec_entries))
    strides_csv = ", ".join(f'{s["stride"]}u' for s in sections)
    lines.append("inline constexpr uint32_t CBPIR_SECTION_STRIDES[CBPIR_SECTION_COUNT] = {")
    lines.append(f"    {strides_csv},")
    lines.append("};")

    mf = flags["module_flags"]
    for b in mf["bits"]:
        lines.append(f'inline constexpr uint32_t {b["name"]} = 1u << {b["bit"]};')
    lines.append(f'inline constexpr uint32_t {mf["mask_name"]} = {_fmt_hex(_flag_group_mask(mf), "u32")}u;')

    tk = enums["type_kind"]
    tk_entries = [(e["name"], f'{e["value"]}u') for e in tk["values"]] + [(tk["count_name"], f'{tk["count"]}u')]
    lines.extend(_cpp_enum(tk["cpp_name"], CPP_TYPES[tk["type"]], tk_entries))
    tf = flags["type_flags"]
    for b in tf["bits"]:
        lines.append(f'inline constexpr uint8_t {b["name"]} = 1u << {b["bit"]};')
    lines.append(f'inline constexpr uint8_t {tf["mask_name"]} = {_fmt_hex(_flag_group_mask(tf), "u8")}u;')

    fdf = flags["field_flags"]
    for b in fdf["bits"]:
        lines.append(f'inline constexpr uint32_t {b["name"]} = 1u << {b["bit"]};')
    lines.append(f'inline constexpr uint32_t {fdf["mask_name"]} = {_fmt_hex(_flag_group_mask(fdf), "u32")}u;')

    for gname in ("type_layout_flags", "field_layout_flags"):
        if gname not in flags:
            continue
        gs = flags[gname]
        for b in gs["bits"]:
            lines.append(f'inline constexpr uint32_t {b["name"]} = 1u << {b["bit"]};')
        for fld in gs.get("fields", []):
            if fld.get("decimal"):
                lines.append(f'inline constexpr uint32_t {fld["name"]} = {fld["value"]}u;')
            else:
                lines.append(f'inline constexpr uint32_t {fld["name"]} = {_fmt_hex(fld["value"], "u32")}u;')
        lines.append(f'inline constexpr uint32_t {gs["mask_name"]} = {_fmt_hex(_flag_group_mask(gs), "u32")}u;')

    gk = enums["global_kind"]
    lines.extend(_cpp_enum(gk["cpp_name"], CPP_TYPES[gk["type"]], [(e["name"], f'{e["value"]}u') for e in gk["values"]]))
    gf = flags["global_flags"]
    for b in gf["bits"]:
        lines.append(f'inline constexpr uint8_t {b["name"]} = 1u << {b["bit"]};')
    lines.append(f'inline constexpr uint8_t {gf["mask_name"]} = {_fmt_hex(_flag_group_mask(gf), "u8")}u;')

    ff = flags["func_flags"]
    for b in ff["bits"]:
        if "cpp" in b.get("emit", ["kova", "cpp"]):
            lines.append(f'inline constexpr uint32_t {b["name"]} = 1u << {b["bit"]};')
    for dm in ff.get("derived_masks", []):
        lines.append(f'inline constexpr uint32_t {dm["name"]} = {_fmt_hex(dm["value"], ff["type"])}u;')
    lines.append(f'inline constexpr uint32_t {ff["mask_name"]} = {_fmt_hex(_flag_group_mask(ff), "u32")}u;')

    fe = flags["func_effect_bits"]
    for b in fe["bits"]:
        if "cpp" in b.get("emit", ["kova", "cpp"]):
            lines.append(f'inline constexpr uint64_t {b["name"]} = 1ull << {b["bit"]};')
    for fld in fe.get("fields", []):
        if fld["name"].endswith("_SHIFT"):
            lines.append(f'inline constexpr uint64_t {fld["name"]} = {fld["value"]}u;')
        else:
            lines.append(f'inline constexpr uint64_t {fld["name"]} = {_fmt_hex(fld["value"], fe["type"])}ull;')
    slr = enums["sl_role"]
    lines.extend(_cpp_enum(slr["cpp_name"], CPP_TYPES[slr["type"]], [(e["name"], f'{e["value"]}u') for e in slr["values"]]))

    bf = flags["block_flags"]
    for b in bf["bits"]:
        lines.append(f'inline constexpr uint32_t {b["name"]} = 1u << {b["bit"]};')
    lines.append(f'inline constexpr uint32_t {bf["mask_name"]} = {_fmt_hex(_flag_group_mask(bf), "u32")}u;')

    op_entries = [(o["name"], f'{o["id"]}u') for o in schema["opcodes"]] + [(schema["opcode_count_name"], f'{schema["opcode_count"]}u')]
    lines.extend(_cpp_enum("CbpirOpcode", "uint16_t", op_entries))

    for ename in [
        "simd_op", "atomic_ord", "atomic_rmw_op", "intop_kind", "update_op",
        "wrap_kind", "pattern_kind", "box_op", "chan_op", "mem_op", "const_sub_kind", "extra_tag",
    ]:
        es = enums[ename]
        lines.extend(_cpp_enum(es["cpp_name"], CPP_TYPES[es["type"]], [(e["name"], f'{e["value"]}u') for e in es["values"]]))

    instf = flags["inst_flags"]
    for b in instf["bits"]:
        if "cpp" in b.get("emit", ["kova", "cpp"]):
            lines.append(f'inline constexpr uint16_t {b["name"]} = 1u << {b["bit"]};')
    for fld in instf.get("fields", []):
        if fld.get("decimal"):
            lines.append(f'inline constexpr uint16_t {fld["name"]} = {fld["value"]}u;')
        else:
            lines.append(f'inline constexpr uint16_t {fld["name"]} = {_fmt_hex(fld["value"], instf["type"])}u;')
    for al in instf.get("aliases", []):
        if "cpp" in al.get("emit", ["kova", "cpp"]):
            lines.append(f'inline constexpr uint16_t {al["name"]} = {al["target"]};')
    lines.append(f'inline constexpr uint16_t {instf["mask_name"]} = {_fmt_hex(_flag_group_mask(instf), "u16")}u;')

    for rec in schema["records"]:
        rname = rec["name"]
        lines.append(f"struct {rname} {{")
        for f in rec["fields"]:
            elem, count, _sz = parse_field_type(f["type"])
            ctype = CPP_TYPES[elem]
            if count > 1:
                lines.append(f"    {ctype} {f['name']}[{count}];")
            else:
                lines.append(f"    {ctype} {f['name']};")
        lines.append("};")
        lines.append(f"static_assert(sizeof({rname}) == {rec['size']});")
        for f in rec["fields"]:
            lines.append(f"static_assert(offsetof({rname}, {f['name']}) == {f['offset']});")

    lines.append("union CbpirSpanScopeSlot {")
    lines.append("    CbpirSpan span;")
    lines.append("    CbpirScope scope;")
    lines.append("};")
    lines.append("static_assert(sizeof(CbpirSpanScopeSlot) == 8);")
    lines.append(CPP_END)
    return "\n".join(lines)


DIRECT_ROW_SPECS = [
    ("CbpirType", "type_row", "type_id: u32", "types_off", "type_count", "type_id",
     '"type_id out of range: " + fmt_u64(builtin.to[u64](type_id))', True),
    ("CbpirField", "field_row", "idx: i64", "fields_off", "field_count", "idx",
     '"field index out of range"', False),
    ("CbpirVariant", "variant_row", "idx: i64", "variants_off", "variant_count", "idx",
     '"variant index out of range"', False),
    ("CbpirGlobal", "global_row", "idx: i64", "globals_off", "global_count", "idx",
     '"global index out of range"', False),
    ("CbpirFuncDecl", "func_row", "fn_id: i64", "funcs_off", "func_count", "fn_id",
     '"fn_id out of range"', False),
    ("CbpirPod", "pod_row", "pod_id: i64", "pods_off", "pod_count", "pod_id",
     '"pod_id out of range"', False),
    ("CbpirBlock", "block_row", "block_idx: i64", "blocks_off", "block_count", "block_idx",
     '"block index out of range"', False),
    ("CbpirInst", "inst_row", "inst_idx: i64", "insts_off", "inst_count", "inst_idx",
     '"inst index out of range"', False),
    ("CbpirConst", "const_row", "cid: u32", "consts_off", "const_count", "cid",
     '"const_id out of range"', False),
]


def render_direct(schema: dict) -> str:
    """Render schema-locked CbpirCursor row decoder methods for direct_cbpir.kova."""
    rec_by_name = {r["name"]: r for r in schema["records"]}
    extra_sec = next(s for s in schema["sections"] if s["name"] == "CBPIR_SEC_EXTRAU32TAB")
    lines: list[str] = [
        DIRECT_BEGIN,
        "    // AUTO-GENERATED by scripts/gen_cbpir_schema.py from compiler/pir/cbpir_schema.json.",
        "    // Do NOT edit by hand. Regenerate with: python3 -B scripts/gen_cbpir_schema.py",
    ]
    for rname, mname, param, off_field, cnt_field, idx_src, err_expr, validate_kind in DIRECT_ROW_SPECS:
        rec = rec_by_name[rname]
        pfx = rec["prefix"]
        is_u32 = param.endswith(": u32")
        idx_expr = f"u32_to_i64({idx_src})" if is_u32 else idx_src
        lines.append(f"    pub fn {mname}(self, {param}) -> Result[{rname}, DirectError] {{")
        if is_u32:
            lines.append(f"        let idx = {idx_expr}")
            lines.append(f"        if idx < 0 || idx >= self.{cnt_field} {{")
            lines.append(f"            return Err(DirectError.InvalidCbpir({err_expr}))")
            lines.append("        }")
            lines.append(f"        let at = self.{off_field} + idx * CBPIR_{pfx}_SIZE")
        else:
            lines.append(f"        if {idx_src} < 0 || {idx_src} >= self.{cnt_field} {{")
            lines.append(f"            return Err(DirectError.InvalidCbpir({err_expr}))")
            lines.append("        }")
            lines.append(f"        let at = self.{off_field} + {idx_src} * CBPIR_{pfx}_SIZE")
        if validate_kind:
            lines.append(f"        let kind = raw_u8(self.base, at + CBPIR_{pfx}_OFF_KIND)")
            lines.append("        if kind == CBPIR_TY_INVALID || kind >= CBPIR_TY_COUNT {")
            lines.append('            return Err(DirectError.InvalidCbpir("invalid type kind"))')
            lines.append("        }")
        lines.append(f"        return Ok({rname} {{")
        for f in rec["fields"]:
            fname = f["name"]
            elem, count, _sz = parse_field_type(f["type"])
            assert count == 1, f"unexpected array field in direct decoder: {rname}.{fname}"
            if validate_kind and fname == "kind":
                lines.append("            kind: kind,")
            else:
                lines.append(f"            {fname}: raw_{elem}(self.base, at + CBPIR_{pfx}_OFF_{fname.upper()}),")
        lines.append("        })")
        lines.append("    }")
        lines.append("")
        if mname == "inst_row":
            lines.append("    pub fn extra_at(self, idx: i64) -> Result[u32, DirectError] {")
            lines.append("        if idx < 0 || idx >= self.extra_count {")
            lines.append('            return Err(DirectError.InvalidCbpir("extra_u32 index out of range"))')
            lines.append("        }")
            lines.append(f'        return Ok(raw_{extra_sec["element_type"]}(self.base, self.extra_off + idx * {extra_sec["stride"]}))')
            lines.append("    }")
            lines.append("")
    while lines and lines[-1] == "":
        lines.pop()
    lines.append(DIRECT_END)
    return "\n".join(lines)


def replace_marked_section(text: str, begin: str, end: str, replacement: str, path: Path) -> str:
    bidx = text.find(begin)
    eidx = text.find(end)
    if bidx < 0 or eidx < 0 or eidx < bidx:
        raise ValueError(f"{path}: missing or malformed markers ({begin!r} ... {end!r})")
    return text[:bidx] + replacement + text[eidx + len(end) :]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate or verify CBPIR v1 wire schema artifacts.")
    parser.add_argument("--schema", type=Path, default=DEFAULT_SCHEMA)
    parser.add_argument("--kova", type=Path, default=DEFAULT_KOVA)
    parser.add_argument("--cpp", type=Path, default=DEFAULT_CPP)
    parser.add_argument("--direct", type=Path, default=DEFAULT_DIRECT)
    parser.add_argument("--check", action="store_true", help="Verify generated sections match schema without writing.")
    parser.add_argument("--print-fingerprint", action="store_true", help="Print schema ABI fingerprint hex and exit.")
    args = parser.parse_args(argv)

    schema = json.loads(args.schema.read_text(encoding="utf-8"))
    errors = validate_schema(schema)
    if errors:
        print("CBPIR schema validation failed:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    digest, fp64 = compute_fingerprint(schema)
    if args.print_fingerprint:
        print(f"{digest} 0x{fp64:016x}")
        return 0

    kova_gen = render_kova(schema, digest, fp64)
    cpp_gen = render_cpp(schema, digest, fp64)
    direct_gen = render_direct(schema)

    targets = [
        (args.kova, KOVA_BEGIN, KOVA_END, kova_gen),
        (args.cpp, CPP_BEGIN, CPP_END, cpp_gen),
        (args.direct, DIRECT_BEGIN, DIRECT_END, direct_gen),
    ]
    staged: list[tuple[Path, str, str]] = []
    for path, begin, end, gen in targets:
        try:
            orig = path.read_text(encoding="utf-8")
            updated = replace_marked_section(orig, begin, end, gen, path)
        except (OSError, ValueError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        staged.append((path, orig, updated))

    drift = False
    for path, orig, updated in staged:
        if args.check:
            if updated != orig:
                drift = True
                diff = difflib.unified_diff(
                    orig.splitlines(keepends=True),
                    updated.splitlines(keepends=True),
                    fromfile=str(path),
                    tofile=f"{path} (generated)",
                    n=2,
                )
                sys.stderr.writelines(diff)
        else:
            if updated != orig:
                path.write_text(updated, encoding="utf-8", newline="\n")
                print(f"updated {path}")
            else:
                print(f"unchanged {path}")

    if args.check and drift:
        print("CBPIR schema parity check FAILED (run: python3 -B scripts/gen_cbpir_schema.py)", file=sys.stderr)
        return 1
    if args.check:
        print(
            f"CBPIR schema parity check PASSED "
            f"(sections={len(schema['sections'])}, opcodes={schema['opcode_count']}, "
            f"records={len(schema['records'])}, fp=0x{fp64:016x})"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
