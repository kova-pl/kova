#!/usr/bin/env python3
"""Generate Kova's Unicode 16.0.0 property table module.

The generator consumes the pinned dataset pipeline in ``tools/unicode16`` and
emits ``tables.kova``. The emitted module embeds one deterministic table blob
and exposes only package-private layout and catalog helpers; the public query
surface lives in ``properties.kova``.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from pathlib import Path
import struct
import sys


sys.dont_write_bytecode = True
PROPERTY_DIR = Path(__file__).resolve().parent
REPO_ROOT = PROPERTY_DIR.parents[2]
TOOL_DIR = REPO_ROOT / "tools" / "unicode16"
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from unicode16gen import build_tables, load_input_manifest  # noqa: E402
from unicode16gen.build import CODE_POINT_MAX  # noqa: E402
from unicode16gen.emit import artifact_bytes, dataset_digest  # noqa: E402


OUTPUT_NAME = "tables.kova"
# Frozen v1 binary identifier: changing it requires regenerating tables.kova.
BLOB_MAGIC = b"KOV" + b"ARU16"
BLOB_FORMAT = 1
# Keep literals below the parser token limit and use four-way grouping to keep
# the generated constant below the bootstrap evaluator's depth limit.
HEX_CHUNK = 2048
ENUM_PROPERTIES = (
    ("General_Category", 1, "general_categories", "Cn"),
    ("Script", 2, "scripts", "Unknown"),
    ("Script_Extensions", 3, None, "Script"),
    (
        "Grapheme_Cluster_Break",
        4,
        "grapheme_breaks",
        "Other",
    ),
    (
        "Indic_Conjunct_Break",
        5,
        "indic_conjunct_breaks",
        "None",
    ),
    (
        "Canonical_Combining_Class",
        6,
        "combining_classes",
        0,
    ),
    ("NFC_Quick_Check", 7, None, "Yes"),
    ("NFD_Quick_Check", 8, None, "Yes"),
    ("NFKC_Quick_Check", 9, None, "Yes"),
    ("NFKD_Quick_Check", 10, None, "Yes"),
)
GENERAL_CATEGORY_GROUPS = {
    "C": ("Cc", "Cf", "Cn", "Co", "Cs"),
    "L": ("Ll", "Lm", "Lo", "Lt", "Lu"),
    "LC": ("Ll", "Lt", "Lu"),
    "M": ("Mc", "Me", "Mn"),
    "N": ("Nd", "Nl", "No"),
    "P": ("Pc", "Pd", "Pe", "Pf", "Pi", "Po", "Ps"),
    "S": ("Sc", "Sk", "Sm", "So"),
    "Z": ("Zl", "Zp", "Zs"),
}


def _u16(value: int) -> bytes:
    return struct.pack(">H", value)


def _u32(value: int) -> bytes:
    return struct.pack(">I", value)


def _merge_ranges(ranges: list[tuple[int, int, object]]) -> list[tuple[int, int, object]]:
    merged: list[tuple[int, int, object]] = []
    for first, last, value in ranges:
        if merged and merged[-1][1] + 1 == first and merged[-1][2] == value:
            merged[-1] = (merged[-1][0], last, value)
        else:
            merged.append((first, last, value))
    return merged


def _fill_defaults(
    ranges: list[tuple[int, int, object]],
    default: object,
) -> list[tuple[int, int, object]]:
    full: list[tuple[int, int, object]] = []
    cursor = 0
    for first, last, value in ranges:
        if first > cursor:
            full.append((cursor, first - 1, default))
        full.append((first, last, value))
        cursor = last + 1
    if cursor <= CODE_POINT_MAX:
        full.append((cursor, CODE_POINT_MAX, default))
    return _merge_ranges(full)


def _ordered_values(
    property_name: str,
    ranges: list[tuple[int, int, object]],
    default: object,
    aliases: object,
) -> list[object]:
    if property_name == "Canonical_Combining_Class":
        values = {int(value) for _, _, value in ranges}
        values.add(int(default))
        for canonical in aliases.value_aliases.get(property_name, {}):
            try:
                values.add(int(canonical, 10))
            except ValueError:
                pass
        return sorted(values)

    values = {str(value) for _, _, value in ranges}
    values.add(str(default))
    for canonical in aliases.value_aliases.get(property_name, {}):
        if property_name == "General_Category" and canonical in GENERAL_CATEGORY_GROUPS:
            continue
        values.add(canonical)
    return sorted(values)


def _script_extension_ranges(
    result: object,
    script_values: list[object],
) -> tuple[list[tuple[int, int, int]], list[tuple[str, ...]]]:
    script_ids = {str(value): index for index, value in enumerate(script_values)}
    if "Unknown" not in script_ids:
        raise ValueError("Script table is missing Unknown")
    set_names = {tuple([name]) for name in script_ids}
    for _, _, values in result.script_extensions:
        set_names.add(tuple(sorted(values)))
    ordered_sets = sorted(set_names)
    set_ids = {names: index for index, names in enumerate(ordered_sets)}
    singleton_ids = {
        name: set_ids[(name,)]
        for name in script_ids
    }
    default_id = singleton_ids["Unknown"]

    by_cp = [default_id] * (CODE_POINT_MAX + 1)
    cursor = 0
    for first, last, value in result.scripts:
        sid = singleton_ids[str(value)]
        for code_point in range(first, last + 1):
            by_cp[code_point] = sid
        cursor = last + 1
    if cursor <= CODE_POINT_MAX:
        for code_point in range(cursor, CODE_POINT_MAX + 1):
            by_cp[code_point] = default_id
    for first, last, values in result.script_extensions:
        sid = set_ids[tuple(sorted(values))]
        for code_point in range(first, last + 1):
            by_cp[code_point] = sid

    ranges: list[tuple[int, int, int]] = []
    first = 0
    value = by_cp[0]
    for code_point in range(1, CODE_POINT_MAX + 1):
        next_value = by_cp[code_point]
        if next_value != value:
            ranges.append((first, code_point - 1, value))
            first = code_point
            value = next_value
    ranges.append((first, CODE_POINT_MAX, value))
    return ranges, [tuple(names) for names in ordered_sets]


def _property_aliases_for(aliases: object, name: str) -> tuple[str, ...]:
    return tuple(sorted(aliases.property_aliases.get(name, {name})))


def _hex_const(name: str, payload: bytes) -> list[str]:
    encoded = payload.hex()
    chunks = [encoded[index : index + HEX_CHUNK] for index in range(0, len(encoded), HEX_CHUNK)]
    lines = [f"const {name}_PARTS: [{len(chunks)}]String = ["]
    lines.extend(f'    "{part}",' for part in chunks or [""])
    lines.extend([
        "]",
        "",
        f"fn {name.lower()}() -> String {{",
        "    let mut output = \"\"",
        f"    for part in {name}_PARTS {{ output = output + part }}",
        "    return output",
        "}",
        "",
    ])
    return lines


def _emit_name_table(
    lines: list[str],
    function: str,
    argument: str,
    values: list[str],
) -> None:
    lines.append(f"fn {function}({argument}: i64) -> String {{")
    for index, value in enumerate(values):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'    if {argument} == {index} {{ return "{escaped}" }}')
    lines.append('    return ""')
    lines.append("}")
    lines.append("")

def _emit_property_alias_table(
    lines: list[str],
    properties: list[tuple[int, str, tuple[str, ...]]],
) -> None:
    lines.append("fn table_property_alias_count(code: i64) -> i64 {")
    for code, _, aliases in properties:
        lines.append(f"    if code == {code} {{ return {len(aliases)} }}")
    lines.append("    return 0")
    lines.append("}")
    lines.append("")

    lines.append("fn table_property_alias_at(code: i64, index: i64) -> String {")
    for code, _, aliases in properties:
        lines.append(f"    if code == {code} {{")
        for index, alias in enumerate(aliases):
            escaped = alias.replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f'        if index == {index} {{ return "{escaped}" }}')
        lines.append("    }")
    lines.append('    return ""')
    lines.append("}")
    lines.append("")

def generate(result: object, digest: str) -> str:
    aliases = result.aliases
    enum_sections: dict[int, tuple[bytes, int]] = {}
    enum_values: dict[int, list[object]] = {}
    enum_aliases: dict[int, dict[str, tuple[str, ...]]] = {}
    property_aliases: list[tuple[int, str, tuple[str, ...]]] = []

    for name, code, attr, default in ENUM_PROPERTIES:
        if name == "Script_Extensions":
            script_values = _ordered_values("Script", result.scripts, "Unknown", aliases)
            enum_values[code] = script_values
            enum_sections[code] = (b"", 0)
            enum_aliases[code] = {}
            continue

        raw = getattr(result, attr) if attr is not None else result.quick_checks[name]
        values = _ordered_values(name, list(raw), default, aliases)
        ids = {value: index for index, value in enumerate(values)}
        full = _fill_defaults(list(raw), default)
        payload = bytearray()
        for first, last, value in full:
            payload += _u32(first)
            payload += _u32(last)
            payload += _u16(ids[value] if isinstance(value, str) else int(value))
        enum_sections[code] = (bytes(payload), len(full))
        enum_values[code] = values
        if name == "Canonical_Combining_Class":
            enum_aliases[code] = {}
        elif name == "General_Category":
            maps = {}
            for canonical, values_for in aliases.value_aliases.get(name, {}).items():
                if canonical not in GENERAL_CATEGORY_GROUPS:
                    maps[canonical] = tuple(sorted(values_for))
            enum_aliases[code] = maps
        else:
            enum_aliases[code] = {
                canonical: tuple(sorted(values_for))
                for canonical, values_for in sorted(
                    aliases.value_aliases.get(name, {}).items()
                )
            }

    script_values = enum_values[2]
    script_ids = {str(value): index for index, value in enumerate(script_values)}

    # Script_Extensions uses the same script identifiers as Script.
    scx_code = 3
    scx_raw, set_names = _script_extension_ranges(result, script_values)
    enum_sections[scx_code] = (
        b"".join(_u32(first) + _u32(last) + _u16(set_id) for first, last, set_id in scx_raw),
        len(scx_raw),
    )

    header = BLOB_MAGIC + _u32(BLOB_FORMAT) + _u32(CODE_POINT_MAX)
    blob = bytearray(header)
    range_offsets: dict[int, int] = {}
    range_counts: dict[int, int] = {}
    for _, code, _, _ in ENUM_PROPERTIES:
        payload, count = enum_sections[code]
        range_offsets[code] = len(blob)
        range_counts[code] = count
        blob += payload

    set_index: list[int] = []
    set_data = bytearray()
    for names in set_names:
        set_index.append(len(set_data))
        set_data += _u16(len(names))
        for name in names:
            set_data += _u16(script_ids[name])
    scx_set_index_offset = len(blob)
    blob += b"".join(_u32(offset) for offset in set_index)
    scx_set_data_offset = len(blob)
    blob += set_data

    binary_names = sorted(result.binary_properties)
    binary_offsets: list[tuple[int, int]] = []
    for name in binary_names:
        spans = result.binary_properties[name]
        binary_offsets.append((len(blob), len(spans)))
        for first, last in spans:
            blob += _u32(first) + _u32(last)

    string_names = sorted(result.string_properties)
    refs = bytearray()
    codepoints: list[int] = []
    string_ref_offsets: list[tuple[int, int]] = []
    for name in string_names:
        start = len(refs) // 5
        sequences = result.string_properties[name]
        for sequence in sequences:
            offset = len(codepoints)
            codepoints.extend(sequence)
            refs += _u32(offset)
            refs.append(len(sequence))
        string_ref_offsets.append((start, len(sequences)))
    string_refs_offset = len(blob)
    blob += refs
    string_codepoint_offset = len(blob)
    for code_point in codepoints:
        blob += _u32(code_point)

    if dataset_digest(artifact_bytes(result)) != digest:
        raise ValueError("Unicode dataset digest changed while generating tables")

    lines: list[str] = [
        "//! Generated Unicode 16.0.0 property tables. Do not edit.",
        "//!",
        "//! Regenerate with:",
        "//!",
        "//!   python3 std/unicode/properties/generate_tables.py",
        "",
        "package std.unicode.properties",
        "",
        "import std.internal.rt",
        "",
        'const TABLE_UNICODE_VERSION: String = "16.0.0"',
        f'const TABLE_DATASET_SHA256: String = "{digest}"',
        f"const BLOB_FORMAT: i64 = {BLOB_FORMAT}",
        f"const BLOB_CODE_POINT_MAX: i64 = {CODE_POINT_MAX}",
        "",
    ]
    lines.extend(_hex_const("DATA", bytes(blob)))
    lines.extend(
        [
            "fn hex_digit(byte: i64) -> i64 {",
            "    if byte >= 48 && byte <= 57 { return byte - 48 }",
            "    if byte >= 97 && byte <= 102 { return byte - 87 }",
            "    return 0",
            "}",
            "",
            "fn data_byte(offset: i64) -> i64 {",
            "    let index = offset * 2",
            "    if index < 0 { return 0 }",
            f"    let part_index = index / {HEX_CHUNK}",
            f"    let chunk_index = index % {HEX_CHUNK}",
            "    let mut current = 0",
            "    for part in DATA_PARTS {",
            "        if current == part_index {",
            "            let base = string_base(part)",
            "            let high = builtin.to[i64](unsafe { ptr_load[u8](base, chunk_index) })",
            "            let low = builtin.to[i64](unsafe { ptr_load[u8](base, chunk_index + 1) })",
            "            return (hex_digit(high) << 4) | hex_digit(low)",
            "        }",
            "        current += 1",
            "    }",
            "    return 0",
            "}",
            "",
            "fn data_u16(offset: i64) -> i64 {",
            "    return (data_byte(offset) << 8) | data_byte(offset + 1)",
            "}",
            "",
            "fn data_u32(offset: i64) -> i64 {",
            "    return (data_byte(offset) << 24) | (data_byte(offset + 1) << 16) |",
            "    (data_byte(offset + 2) << 8) | data_byte(offset + 3)",
            "}",
            "",
            "fn data_format_ok() -> bool {",
            "    if data().len() != " + str(len(blob) * 2) + " { return false }",
            "    return data_byte(0) == 75 && data_byte(1) == 79 && data_byte(2) == 86 &&",
            "    data_byte(3) == 65 && data_byte(4) == 82 && data_byte(5) == 85 &&",
            "    data_byte(6) == 49 && data_byte(7) == 54 &&",
            "    data_u32(8) == BLOB_FORMAT && data_u32(12) == BLOB_CODE_POINT_MAX",
            "}",
            "",
            "fn version() -> String {",
            "    return TABLE_UNICODE_VERSION",
            "}",
            "",
            "fn digest() -> String {",
            "    return TABLE_DATASET_SHA256",
            "}",
            "",
            "fn loose_byte(text: String, index: i64) -> i64 {",
            "    let byte = string_byte_at(text, index)",
            "    if byte >= 65 && byte <= 90 { return byte + 32 }",
            "    return byte",
            "}",
            "",
            "fn loose_skip(byte: i64) -> bool {",
            "    return byte == 32 || byte == 9 || byte == 10 || byte == 13 ||",
            "    byte == 45 || byte == 95",
            "}",
            "",
            "fn loose_eq(left: String, right: String) -> bool {",
            "    let left_size = left.len()",
            "    let right_size = right.len()",
            "    let mut left_index = 0",
            "    let mut right_index = 0",
            "    while true {",
            "        while left_index < left_size &&",
            "        loose_skip(string_byte_at(left, left_index)) {",
            "            left_index += 1",
            "        }",
            "        while right_index < right_size &&",
            "        loose_skip(string_byte_at(right, right_index)) {",
            "            right_index += 1",
            "        }",
            "        if left_index == left_size && right_index == right_size { return true }",
            "        if left_index == left_size || right_index == right_size { return false }",
            "        if loose_byte(left, left_index) !=",
            "        loose_byte(right, right_index) {",
            "            return false",
            "        }",
            "        left_index += 1",
            "        right_index += 1",
            "    }",
            "    return false",
            "}",
            "",
        ]
    )

    lines.append("fn range_offset(code: i64) -> i64 {")
    for code in range_counts:
        lines.append(f"    if code == {code} {{ return {range_offsets[code]} }}")
    lines.append("    return -1")
    lines.append("}")
    lines.append("")
    lines.append("fn table_range_count(code: i64) -> i64 {")
    for code, count in range_counts.items():
        lines.append(f"    if code == {code} {{ return {count} }}")
    lines.append("    return 0")
    lines.append("}")
    lines.append("")

    # Keep a compact code -> count map for the caller.
    lines.append("fn range_total() -> i64 {")
    lines.append(f"    return {sum(range_counts.values())}")
    lines.append("}")
    lines.append("")

    lines.append("fn scx_set_index_offset() -> i64 {")
    lines.append(f"    return {scx_set_index_offset}")
    lines.append("}")
    lines.append("")
    lines.append("fn scx_set_data_offset() -> i64 {")
    lines.append(f"    return {scx_set_data_offset}")
    lines.append("}")
    lines.append("")
    lines.append("fn scx_set_total() -> i64 {")
    lines.append(f"    return {len(set_names)}")
    lines.append("}")
    lines.append("")

    lines.append("fn binary_span_offset(id: i64) -> i64 {")
    for index, (offset, _) in enumerate(binary_offsets):
        lines.append(f"    if id == {index} {{ return {offset} }}")
    lines.append("    return -1")
    lines.append("}")
    lines.append("")
    lines.append("fn binary_span_count(id: i64) -> i64 {")
    for index, (_, count) in enumerate(binary_offsets):
        lines.append(f"    if id == {index} {{ return {count} }}")
    lines.append("    return 0")
    lines.append("}")
    lines.append("")

    lines.append("fn string_ref_offset(id: i64) -> i64 {")
    for index, (start, _) in enumerate(string_ref_offsets):
        lines.append(
            f"    if id == {index} {{ return {string_refs_offset + start * 5} }}"
        )
    lines.append("    return -1")
    lines.append("}")
    lines.append("")
    lines.append("fn string_ref_count(id: i64) -> i64 {")
    for index, (_, count) in enumerate(string_ref_offsets):
        lines.append(f"    if id == {index} {{ return {count} }}")
    lines.append("    return 0")
    lines.append("}")
    lines.append("")
    lines.append("fn string_codepoint_offset() -> i64 {")
    lines.append(f"    return {string_codepoint_offset}")
    lines.append("}")
    lines.append("")
    lines.append("fn string_max_length() -> i64 {")
    lines.append("    return 10")
    lines.append("}")
    lines.append("")

    _emit_name_table(lines, "script_name", "id", [str(value) for value in script_values])

    script_aliases = {
        canonical: tuple(sorted(values))
        for canonical, values in sorted(
            aliases.value_aliases.get("Script", {}).items()
        )
    }
    lines.append("fn script_id(name: String) -> i64 {")
    for canonical in sorted(script_aliases):
        if canonical not in script_ids:
            continue
        for alias in script_aliases[canonical]:
            escaped = alias.replace("\\", "\\\\").replace('"', '\\"')
            lines.append(
                f'    if loose_eq(name, "{escaped}") {{ return {script_ids[canonical]} }}'
            )
    lines.append("    return -1")
    lines.append("}")
    lines.append("")

    lines.append("fn enum_value_id(code: i64, value: String) -> i64 {")
    for name, code, _, _ in ENUM_PROPERTIES:
        if name in {
            "Script_Extensions",
            "Canonical_Combining_Class",
        }:
            continue
        values = enum_values[code]
        if name == "Script":
            lines.append("    if code == 2 { return script_id(value) }")
            continue
        value_ids = {str(value): index for index, value in enumerate(values)}
        lines.append(f"    if code == {code} {{")
        for canonical in sorted(enum_aliases[code]):
            if canonical not in value_ids:
                continue
            for alias in enum_aliases[code][canonical]:
                escaped = alias.replace("\\", "\\\\").replace('"', '\\"')
                lines.append(
                    f'        if loose_eq(value, "{escaped}") '
                    f"{{ return {value_ids[canonical]} }}"
                )
        lines.append("    }")
    lines.append("    return -1")
    lines.append("}")
    lines.append("")

    lines.append("fn enum_value_name(code: i64, id: i64) -> String {")
    lines.append("    if code == 2 || code == 3 { return script_name(id) }")
    for name, code, _, _ in ENUM_PROPERTIES:
        if name in {"Script", "Script_Extensions", "Canonical_Combining_Class"}:
            continue
        lines.append(f"    if code == {code} {{")
        for index, value in enumerate(enum_values[code]):
            escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f'        if id == {index} {{ return "{escaped}" }}')
        lines.append("    }")
    lines.append('    return ""')
    lines.append("}")
    lines.append("")

    # Combining classes are numeric and share one generated alias map.
    ccc_aliases = aliases.value_aliases.get("Canonical_Combining_Class", {})
    lines.append("fn ccc_value(name: String) -> i64 {")
    for canonical in sorted(ccc_aliases, key=lambda value: int(value)):
        for alias in sorted(ccc_aliases[canonical]):
            escaped = alias.replace("\\", "\\\\").replace('"', '\\"')
            lines.append(
                f'    if loose_eq(name, "{escaped}") {{ return {int(canonical)} }}'
            )
    lines.append("    return -1")
    lines.append("}")
    lines.append("")

    lines.append("fn gc_group_name(id: i64) -> String {")
    for index, group in enumerate(sorted(GENERAL_CATEGORY_GROUPS)):
        lines.append(f'    if id == {index} {{ return "{group}" }}')
    lines.append('    return ""')
    lines.append("}")
    lines.append("")
    lines.append("fn gc_group_id(name: String) -> i64 {")
    gc_aliases = aliases.value_aliases.get("General_Category", {})
    for index, group in enumerate(sorted(GENERAL_CATEGORY_GROUPS)):
        for alias in sorted(gc_aliases.get(group, {group})):
            escaped = alias.replace("\\", "\\\\").replace('"', '\\"')
            lines.append(
                f'    if loose_eq(name, "{escaped}") {{ return {index} }}'
            )
    lines.append("    return -1")
    lines.append("}")
    lines.append("")

    gc_value_ids = {str(value): index for index, value in enumerate(enum_values[1])}
    lines.append("fn gc_in_group(group_id: i64, actual_id: i64) -> bool {")
    for index, group in enumerate(sorted(GENERAL_CATEGORY_GROUPS)):
        checks = " || ".join(
            f"actual_id == {gc_value_ids[value]}"
            for value in sorted(GENERAL_CATEGORY_GROUPS[group])
            if value in gc_value_ids
        )
        lines.append(f"    if group_id == {index} {{ return {checks} }}")
    lines.append("    return false")
    lines.append("}")
    lines.append("")

    lines.append("fn default_value_id(code: i64) -> i64 {")
    for name, code, _, default in ENUM_PROPERTIES:
        if name in {"Script_Extensions", "Canonical_Combining_Class"}:
            continue
        ids = {str(value): index for index, value in enumerate(enum_values[code])}
        if str(default) in ids:
            lines.append(f"    if code == {code} {{ return {ids[str(default)]} }}")
    lines.append("    return -1")
    lines.append("}")
    lines.append("")

    lines.append("fn binary_value(name: String) -> i64 {")
    for alias in ("y", "yes", "t", "true"):
        lines.append(f'    if loose_eq(name, "{alias}") {{ return 1 }}')
    for alias in ("n", "no", "f", "false"):
        lines.append(f'    if loose_eq(name, "{alias}") {{ return 0 }}')
    lines.append("    return -1")
    lines.append("}")
    lines.append("")

    lines.append("fn binary_name(id: i64) -> String {")
    for index, name in enumerate(binary_names):
        lines.append(f'    if id == {index} {{ return "{name}" }}')
    lines.append('    return ""')
    lines.append("}")
    lines.append("")
    lines.append("fn binary_id(name: String) -> i64 {")
    for index, name in enumerate(binary_names):
        for alias in _property_aliases_for(aliases, name):
            escaped = alias.replace("\\", "\\\\").replace('"', '\\"')
            lines.append(
                f'    if loose_eq(name, "{escaped}") {{ return {index} }}'
            )
    lines.append("    return -1")
    lines.append("}")
    lines.append("")

    string_entries = [
        (2000 + index, name, (name,))
        for index, name in enumerate(string_names)
    ]
    lines.append("fn string_name(id: i64) -> String {")
    for index, name in enumerate(string_names):
        lines.append(f'    if id == {index} {{ return "{name}" }}')
    lines.append('    return ""')
    lines.append("}")
    lines.append("")
    lines.append("fn string_id(name: String) -> i64 {")
    for index, name in enumerate(string_names):
        lines.append(f'    if loose_eq(name, "{name}") {{ return {index} }}')
    lines.append("    return -1")
    lines.append("}")
    lines.append("")

    for name, code, _, _ in ENUM_PROPERTIES:
        property_aliases.append(
            (
                code,
                name,
                _property_aliases_for(aliases, name),
            )
        )
    for index, name in enumerate(binary_names):
        property_aliases.append(
            (
                1000 + index,
                name,
                _property_aliases_for(aliases, name),
            )
        )
    property_aliases.extend(string_entries)
    property_aliases.sort(key=lambda item: item[0])

    lines.append("fn property_name(code: i64) -> String {")
    for code, name, _ in property_aliases:
        lines.append(f'    if code == {code} {{ return "{name}" }}')
    lines.append('    return ""')
    lines.append("}")
    lines.append("")
    lines.append("fn table_property_kind(code: i64) -> i64 {")
    for code, _, _ in property_aliases:
        if 1 <= code <= 10:
            kind = 1 if code == 3 else 0
        elif 1000 <= code < 2000:
            kind = 2
        else:
            kind = 3
        lines.append(f"    if code == {code} {{ return {kind} }}")
    lines.append("    return -1")
    lines.append("}")
    lines.append("")

    lines.append("fn property_code(name: String) -> i64 {")
    for code, _, entries in property_aliases:
        for alias in entries:
            escaped = alias.replace("\\", "\\\\").replace('"', '\\"')
            lines.append(
                f'    if loose_eq(name, "{escaped}") {{ return {code} }}'
            )
    lines.append("    return 0")
    lines.append("}")
    lines.append("")

    _emit_property_alias_table(lines, property_aliases)
    lines.append("fn property_total() -> i64 {")
    lines.append(f"    return {len(property_aliases)}")
    lines.append("}")
    lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=PROPERTY_DIR / OUTPUT_NAME,
        help=f"output module (default: {PROPERTY_DIR / OUTPUT_NAME})",
    )
    parser.add_argument("--check", action="store_true", help="check the output is current")
    args = parser.parse_args(argv)

    pinned = load_input_manifest(TOOL_DIR / "UNICODE16_INPUT_MANIFEST.json")
    result = build_tables(pinned)
    digest = dataset_digest(artifact_bytes(result))
    rendered = generate(result, digest)

    if args.check:
        existing = args.output.read_bytes() if args.output.exists() else b""
        if existing != rendered.encode("utf-8"):
            print(f"{args.output}: generated tables are stale", file=sys.stderr)
            return 1
        print(f"{args.output}: up to date")
        return 0

    args.output.write_bytes(rendered.encode("utf-8"))
    print(f"Unicode {pinned.unicode_version} tables written to {args.output}")
    print(f"dataset_sha256={digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
