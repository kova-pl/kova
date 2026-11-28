"""Deterministic JSON, C-header, and manifest emitters for Kovar Unicode 16."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import Sequence

from .build import (
    CODE_POINT_LIMIT,
    HANGUL,
    BuildResult,
    RangeSpan,
    RangeValue,
)
from .manifest import InputManifest, digest_lines


TABLES_JSON = "unicode16_tables.json"
TABLES_HEADER = "unicode16_tables.h"
OUTPUT_MANIFEST = "unicode16_manifest.json"
OUTPUT_NAMES = (TABLES_HEADER, TABLES_JSON, OUTPUT_MANIFEST)


def artifact_bytes(result: BuildResult) -> dict[str, bytes]:
    """Return the two table artifacts, excluding the self-describing manifest."""
    return {
        TABLES_HEADER: render_c_header(result),
        TABLES_JSON: render_tables_json(result),
    }


def dataset_digest(artifacts: dict[str, bytes]) -> str:
    """Hash sorted ``sha256  artifact`` lines for the generated table set."""
    return digest_lines(
        [
            (name, hashlib.sha256(payload).hexdigest())
            for name, payload in artifacts.items()
        ]
    )


def _alias_json(result: BuildResult) -> dict[str, object]:
    aliases = result.aliases
    properties = {
        name: sorted(values)
        for name, values in sorted(aliases.property_aliases.items())
    }
    values = {
        property_name: {
            canonical: sorted(property_aliases)
            for canonical, property_aliases in sorted(value_map.items())
        }
        for property_name, value_map in sorted(aliases.value_aliases.items())
    }
    return {"properties": properties, "values": values}


def _property_json(result: BuildResult) -> dict[str, object]:
    properties: dict[str, object] = {
        "General_Category": {
            "kind": "enumerated",
            "default": result.general_category_default,
            "ranges": [list(item) for item in result.general_categories],
        },
        "Script": {
            "kind": "enumerated",
            "default": result.script_default,
            "ranges": [list(item) for item in result.scripts],
        },
        "Script_Extensions": {
            "kind": "set",
            "default": "Script",
            "ranges": [
                [first, last, list(values)]
                for first, last, values in result.script_extensions
            ],
        },
        "Grapheme_Cluster_Break": {
            "kind": "enumerated",
            "default": result.grapheme_default,
            "ranges": [list(item) for item in result.grapheme_breaks],
        },
        "Indic_Conjunct_Break": {
            "kind": "enumerated",
            "default": result.indic_conjunct_default,
            "ranges": [list(item) for item in result.indic_conjunct_breaks],
        },
        "Canonical_Combining_Class": {
            "kind": "numeric",
            "default": 0,
            "ranges": [list(item) for item in result.combining_classes],
        },
    }
    for name, ranges in sorted(result.quick_checks.items()):
        properties[name] = {
            "kind": "enumerated",
            "default": "Yes",
            "ranges": [list(item) for item in ranges],
        }
    return properties


def _tables_document(result: BuildResult) -> dict[str, object]:
    return {
        "format": "kovar.unicode16.tables",
        "format_version": 1,
        "unicode_version": result.unicode_version,
        "code_point_limit": CODE_POINT_LIMIT,
        "aliases": _alias_json(result),
        "properties": _property_json(result),
        "binary_properties": {
            name: [list(span) for span in spans]
            for name, spans in sorted(result.binary_properties.items())
        },
        "string_properties": {
            name: [list(sequence) for sequence in sequences]
            for name, sequences in sorted(result.string_properties.items())
        },
        "v_mode_string_properties": list(result.v_mode_string_properties),
        "normalization": {
            "decompositions": [
                [code_point, list(mapping)]
                for code_point, mapping in sorted(result.decompositions.items())
            ],
            "compositions": [
                [first, second, composite]
                for first, second, composite in result.compositions
            ],
            "hangul": dict(sorted(HANGUL.items())),
        },
        "counts": result.counts(),
    }


def render_tables_json(result: BuildResult) -> bytes:
    text = json.dumps(
        _tables_document(result),
        indent=2,
        sort_keys=True,
        ensure_ascii=True,
    )
    return (text + "\n").encode("utf-8")


def _c_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=True)


class _Writer:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def line(self, text: str = "") -> None:
        self.lines.append(text)

    def render(self) -> bytes:
        return ("\n".join(self.lines) + "\n").encode("utf-8")


def _emit_alias_arrays(writer: _Writer, result: BuildResult) -> None:
    aliases = result.aliases
    writer.line("typedef struct kovar_unicode16_alias_entry {")
    writer.line("    const char *canonical;")
    writer.line("    const char *const *aliases;")
    writer.line("    size_t alias_count;")
    writer.line("} kovar_unicode16_alias_entry;")
    writer.line()
    writer.line("typedef struct kovar_unicode16_value_alias_table {")
    writer.line("    const char *property;")
    writer.line("    const kovar_unicode16_alias_entry *values;")
    writer.line("    size_t value_count;")
    writer.line("} kovar_unicode16_value_alias_table;")
    writer.line()

    property_entries: list[tuple[str, list[str]]] = []
    for index, (canonical, values) in enumerate(
        sorted(aliases.property_aliases.items())
    ):
        array_name = f"kovar_unicode16_property_alias_{index:03d}"
        aliases_sorted = sorted(values)
        writer.line(f"static const char *const {array_name}[] = {{")
        for alias in aliases_sorted:
            writer.line(f"    {_c_string(alias)},")
        writer.line("};")
        property_entries.append((canonical, [array_name, str(len(aliases_sorted))]))

    writer.line()
    writer.line("static const kovar_unicode16_alias_entry kovar_unicode16_property_aliases[] = {")
    for canonical, (array_name, count) in property_entries:
        writer.line(
            f"    {{{_c_string(canonical)}, {array_name}, {count}}},"
        )
    writer.line("};")
    writer.line(
        "static const size_t kovar_unicode16_property_alias_count = "
        "sizeof(kovar_unicode16_property_aliases) / "
        "sizeof(kovar_unicode16_property_aliases[0]);"
    )
    writer.line()

    value_entries: list[tuple[str, str, int]] = []
    value_index = 0
    for property_name, values in sorted(aliases.value_aliases.items()):
        entries: list[tuple[str, str, int]] = []
        for canonical, aliases_for_value in sorted(values.items()):
            array_name = f"kovar_unicode16_value_alias_{value_index:04d}"
            aliases_sorted = sorted(aliases_for_value)
            writer.line(f"static const char *const {array_name}[] = {{")
            for alias in aliases_sorted:
                writer.line(f"    {_c_string(alias)},")
            writer.line("};")
            entries.append((canonical, array_name, len(aliases_sorted)))
            value_index += 1
        table_name = f"kovar_unicode16_value_aliases_{value_index:04d}"
        writer.line(
            f"static const kovar_unicode16_alias_entry {table_name}[] = {{"
        )
        for canonical, array_name, count in entries:
            writer.line(f"    {{{_c_string(canonical)}, {array_name}, {count}}},")
        writer.line("};")
        value_entries.append((property_name, table_name, len(entries)))

    writer.line()
    writer.line("static const kovar_unicode16_value_alias_table "
                "kovar_unicode16_value_aliases[] = {")
    for property_name, table_name, count in value_entries:
        writer.line(
            f"    {{{_c_string(property_name)}, {table_name}, {count}}},"
        )
    writer.line("};")
    writer.line(
        "static const size_t kovar_unicode16_value_alias_count = "
        "sizeof(kovar_unicode16_value_aliases) / "
        "sizeof(kovar_unicode16_value_aliases[0]);"
    )


def _emit_string_ranges(
    writer: _Writer,
    identifier: str,
    ranges: Sequence[RangeValue],
) -> None:
    writer.line(f"static const kovar_unicode16_range {identifier}[] = {{")
    for first, last, value in ranges:
        assert isinstance(value, str)
        writer.line(
            f"    {{{first}u, {last}u, {_c_string(value)}}},"
        )
    writer.line("};")
    writer.line()


def _emit_numeric_ranges(
    writer: _Writer,
    identifier: str,
    ranges: Sequence[RangeValue],
) -> None:
    writer.line(f"static const kovar_unicode16_numeric_range {identifier}[] = {{")
    for first, last, value in ranges:
        assert isinstance(value, int)
        writer.line(f"    {{{first}u, {last}u, {value}u}},")
    writer.line("};")
    writer.line()


def _emit_script_extensions(writer: _Writer, result: BuildResult) -> None:
    for index, (first, last, values) in enumerate(result.script_extensions):
        assert isinstance(values, tuple)
        writer.line(f"static const char *const kovar_unicode16_scriptx_values_{index:04d}[] = {{")
        for value in values:
            writer.line(f"    {_c_string(value)},")
        writer.line("};")
    writer.line()
    writer.line("static const kovar_unicode16_set_range kovar_unicode16_script_extensions[] = {")
    for index, (first, last, values) in enumerate(result.script_extensions):
        assert isinstance(values, tuple)
        writer.line(
            f"    {{{first}u, {last}u, kovar_unicode16_scriptx_values_{index:04d}, "
            f"{len(values)}u}},"
        )
    writer.line("};")
    writer.line()


def _emit_binary_properties(writer: _Writer, result: BuildResult) -> None:
    for index, (name, spans) in enumerate(sorted(result.binary_properties.items())):
        writer.line(f"static const kovar_unicode16_span kovar_unicode16_binary_{index:03d}[] = {{")
        for first, last in spans:
            writer.line(f"    {{{first}u, {last}u}},")
        writer.line("};")
    writer.line()
    writer.line("static const kovar_unicode16_binary_table kovar_unicode16_binary_properties[] = {")
    for index, (name, spans) in enumerate(sorted(result.binary_properties.items())):
        writer.line(
            f"    {{{_c_string(name)}, kovar_unicode16_binary_{index:03d}, {len(spans)}}},"
        )
    writer.line("};")
    writer.line(
        "static const size_t kovar_unicode16_binary_property_count = "
        "sizeof(kovar_unicode16_binary_properties) / "
        "sizeof(kovar_unicode16_binary_properties[0]);"
    )
    writer.line()


def _emit_string_properties(writer: _Writer, result: BuildResult) -> None:
    for index, (name, sequences) in enumerate(sorted(result.string_properties.items())):
        flat = [code_point for sequence in sequences for code_point in sequence]
        writer.line(f"static const uint32_t kovar_unicode16_strings_{index:03d}[] = {{")
        for code_point in flat:
            writer.line(f"    {code_point}u,")
        writer.line("};")
        writer.line()
        writer.line(f"static const kovar_unicode16_string_ref kovar_unicode16_string_refs_{index:03d}[] = {{")
        offset = 0
        for sequence in sequences:
            writer.line(f"    {{{offset}u, {len(sequence)}u}},")
            offset += len(sequence)
        writer.line("};")
        writer.line()
    writer.line("static const kovar_unicode16_string_table kovar_unicode16_string_properties[] = {")
    for index, (name, sequences) in enumerate(sorted(result.string_properties.items())):
        writer.line(
            f"    {{{_c_string(name)}, kovar_unicode16_strings_{index:03d}, "
            f"kovar_unicode16_string_refs_{index:03d}, {len(sequences)}}},"
        )
    writer.line("};")
    writer.line(
        "static const size_t kovar_unicode16_string_property_count = "
        "sizeof(kovar_unicode16_string_properties) / "
        "sizeof(kovar_unicode16_string_properties[0]);"
    )
    writer.line()
    writer.line("static const char *const kovar_unicode16_v_mode_string_properties[] = {")
    for name in result.v_mode_string_properties:
        writer.line(f"    {_c_string(name)},")
    writer.line("};")
    writer.line(
        "static const size_t kovar_unicode16_v_mode_string_property_count = "
        "sizeof(kovar_unicode16_v_mode_string_properties) / "
        "sizeof(kovar_unicode16_v_mode_string_properties[0]);"
    )
    writer.line()


def _emit_normalization(writer: _Writer, result: BuildResult) -> None:
    decomposition_mappings: list[int] = []
    decomposition_entries: list[tuple[int, int, int]] = []
    for code_point, mapping in sorted(result.decompositions.items()):
        offset = len(decomposition_mappings)
        decomposition_mappings.extend(mapping)
        decomposition_entries.append((code_point, offset, len(mapping)))
    writer.line("static const uint32_t kovar_unicode16_decomposition_mappings[] = {")
    for value in decomposition_mappings:
        writer.line(f"    {value}u,")
    writer.line("};")
    writer.line()
    writer.line("static const kovar_unicode16_decomposition kovar_unicode16_decompositions[] = {")
    for code_point, offset, length in decomposition_entries:
        writer.line(f"    {{{code_point}u, {offset}u, {length}u}},")
    writer.line("};")
    writer.line(
        "static const size_t kovar_unicode16_decomposition_count = "
        "sizeof(kovar_unicode16_decompositions) / "
        "sizeof(kovar_unicode16_decompositions[0]);"
    )
    writer.line()
    writer.line("static const kovar_unicode16_composition kovar_unicode16_compositions[] = {")
    for first, second, composite in result.compositions:
        writer.line(f"    {{{first}u, {second}u, {composite}u}},")
    writer.line("};")
    writer.line(
        "static const size_t kovar_unicode16_composition_count = "
        "sizeof(kovar_unicode16_compositions) / "
        "sizeof(kovar_unicode16_compositions[0]);"
    )
    writer.line()


def render_c_header(result: BuildResult) -> bytes:
    writer = _Writer()
    counts = result.counts()
    writer.line("/*")
    writer.line(" * Generated by Kovar's Unicode 16.0.0 table generator.")
    writer.line(" * Do not edit; regenerate tools/unicode16/generate.py.")
    writer.line(" *")
    writer.line(" * The arrays are compatible with Kovar C ABI code and *.kova")
    writer.line(" * FFI declarations. The manifest contains the dataset SHA-256.")
    writer.line(f" * Unicode version: {result.unicode_version}")
    writer.line(f" * Code points: {counts['code_points']}")
    writer.line(" */")
    writer.line("#ifndef KOVAR_UNICODE16_TABLES_H")
    writer.line("#define KOVAR_UNICODE16_TABLES_H")
    writer.line()
    writer.line("#include <stddef.h>")
    writer.line("#include <stdint.h>")
    writer.line()
    writer.line("#ifdef __cplusplus")
    writer.line('extern "C" {')
    writer.line("#endif")
    writer.line()
    writer.line('#define KOVAR_UNICODE16_VERSION "16.0.0"')
    writer.line("#define KOVAR_UNICODE16_CODE_POINT_LIMIT 0x110000u")
    writer.line("#define KOVAR_UNICODE16_HANGUL_S_BASE 0xAC00u")
    writer.line("#define KOVAR_UNICODE16_HANGUL_L_BASE 0x1100u")
    writer.line("#define KOVAR_UNICODE16_HANGUL_V_BASE 0x1161u")
    writer.line("#define KOVAR_UNICODE16_HANGUL_T_BASE 0x11A7u")
    writer.line("#define KOVAR_UNICODE16_HANGUL_L_COUNT 19u")
    writer.line("#define KOVAR_UNICODE16_HANGUL_V_COUNT 21u")
    writer.line("#define KOVAR_UNICODE16_HANGUL_T_COUNT 28u")
    writer.line("#define KOVAR_UNICODE16_HANGUL_N_COUNT 588u")
    writer.line("#define KOVAR_UNICODE16_HANGUL_S_COUNT 11172u")
    writer.line()
    writer.line("typedef struct kovar_unicode16_range {")
    writer.line("    uint32_t first;")
    writer.line("    uint32_t last;")
    writer.line("    const char *value;")
    writer.line("} kovar_unicode16_range;")
    writer.line()
    writer.line("typedef struct kovar_unicode16_numeric_range {")
    writer.line("    uint32_t first;")
    writer.line("    uint32_t last;")
    writer.line("    uint32_t value;")
    writer.line("} kovar_unicode16_numeric_range;")
    writer.line()
    writer.line("typedef struct kovar_unicode16_span {")
    writer.line("    uint32_t first;")
    writer.line("    uint32_t last;")
    writer.line("} kovar_unicode16_span;")
    writer.line()
    writer.line("typedef struct kovar_unicode16_set_range {")
    writer.line("    uint32_t first;")
    writer.line("    uint32_t last;")
    writer.line("    const char *const *values;")
    writer.line("    uint32_t value_count;")
    writer.line("} kovar_unicode16_set_range;")
    writer.line()
    writer.line("typedef struct kovar_unicode16_binary_table {")
    writer.line("    const char *name;")
    writer.line("    const kovar_unicode16_span *spans;")
    writer.line("    size_t span_count;")
    writer.line("} kovar_unicode16_binary_table;")
    writer.line()
    writer.line("typedef struct kovar_unicode16_string_ref {")
    writer.line("    uint32_t offset;")
    writer.line("    uint32_t length;")
    writer.line("} kovar_unicode16_string_ref;")
    writer.line()
    writer.line("typedef struct kovar_unicode16_string_table {")
    writer.line("    const char *name;")
    writer.line("    const uint32_t *code_points;")
    writer.line("    const kovar_unicode16_string_ref *references;")
    writer.line("    size_t sequence_count;")
    writer.line("} kovar_unicode16_string_table;")
    writer.line()
    writer.line("typedef struct kovar_unicode16_decomposition {")
    writer.line("    uint32_t code_point;")
    writer.line("    uint32_t mapping_offset;")
    writer.line("    uint32_t mapping_length;")
    writer.line("} kovar_unicode16_decomposition;")
    writer.line()
    writer.line("typedef struct kovar_unicode16_composition {")
    writer.line("    uint32_t first;")
    writer.line("    uint32_t second;")
    writer.line("    uint32_t composite;")
    writer.line("} kovar_unicode16_composition;")
    writer.line()
    writer.line("static inline const char *kovar_unicode16_lookup_range(")
    writer.line("    const kovar_unicode16_range *ranges, size_t count,")
    writer.line("    uint32_t code_point, const char *fallback)")
    writer.line("{")
    writer.line("    size_t low = 0;")
    writer.line("    size_t high = count;")
    writer.line("    while (low < high) {")
    writer.line("        size_t middle = low + (high - low) / 2;")
    writer.line("        if (ranges[middle].last < code_point)")
    writer.line("            low = middle + 1;")
    writer.line("        else")
    writer.line("            high = middle;")
    writer.line("    }")
    writer.line("    if (low < count && ranges[low].first <= code_point)")
    writer.line("        return ranges[low].value;")
    writer.line("    return fallback;")
    writer.line("}")
    writer.line()
    writer.line("static inline uint32_t kovar_unicode16_lookup_numeric_range(")
    writer.line("    const kovar_unicode16_numeric_range *ranges, size_t count,")
    writer.line("    uint32_t code_point, uint32_t fallback)")
    writer.line("{")
    writer.line("    size_t low = 0;")
    writer.line("    size_t high = count;")
    writer.line("    while (low < high) {")
    writer.line("        size_t middle = low + (high - low) / 2;")
    writer.line("        if (ranges[middle].last < code_point)")
    writer.line("            low = middle + 1;")
    writer.line("        else")
    writer.line("            high = middle;")
    writer.line("    }")
    writer.line("    if (low < count && ranges[low].first <= code_point)")
    writer.line("        return ranges[low].value;")
    writer.line("    return fallback;")
    writer.line("}")
    writer.line()
    writer.line("static inline int kovar_unicode16_span_contains(")
    writer.line("    const kovar_unicode16_span *spans, size_t count, uint32_t code_point)")
    writer.line("{")
    writer.line("    size_t low = 0;")
    writer.line("    size_t high = count;")
    writer.line("    while (low < high) {")
    writer.line("        size_t middle = low + (high - low) / 2;")
    writer.line("        if (spans[middle].last < code_point)")
    writer.line("            low = middle + 1;")
    writer.line("        else")
    writer.line("            high = middle;")
    writer.line("    }")
    writer.line("    return low < count && spans[low].first <= code_point;")
    writer.line("}")
    writer.line()
    writer.line("static inline const kovar_unicode16_set_range *")
    writer.line("kovar_unicode16_find_set_range(")
    writer.line("    const kovar_unicode16_set_range *ranges, size_t count,")
    writer.line("    uint32_t code_point)")
    writer.line("{")
    writer.line("    size_t low = 0;")
    writer.line("    size_t high = count;")
    writer.line("    while (low < high) {")
    writer.line("        size_t middle = low + (high - low) / 2;")
    writer.line("        if (ranges[middle].last < code_point)")
    writer.line("            low = middle + 1;")
    writer.line("        else")
    writer.line("            high = middle;")
    writer.line("    }")
    writer.line("    if (low < count && ranges[low].first <= code_point)")
    writer.line("        return &ranges[low];")
    writer.line("    return NULL;")
    writer.line("}")
    writer.line()
    writer.line("static inline int kovar_unicode16_string_equals(")
    writer.line("    const kovar_unicode16_string_table *table,")
    writer.line("    const uint32_t *code_points, size_t length)")
    writer.line("{")
    writer.line("    size_t index;")
    writer.line("    for (index = 0; index < table->sequence_count; ++index) {")
    writer.line("        const kovar_unicode16_string_ref *reference = &table->references[index];")
    writer.line("        size_t offset;")
    writer.line("        int equal = 1;")
    writer.line("        if (reference->length != length)")
    writer.line("            continue;")
    writer.line("        for (offset = 0; offset < length; ++offset) {")
    writer.line("            if (table->code_points[reference->offset + offset] != code_points[offset]) {")
    writer.line("                equal = 0;")
    writer.line("                break;")
    writer.line("            }")
    writer.line("        }")
    writer.line("        if (equal)")
    writer.line("            return 1;")
    writer.line("    }")
    writer.line("    return 0;")
    writer.line("}")
    writer.line()

    _emit_alias_arrays(writer, result)
    writer.line()
    _emit_string_ranges(
        writer, "kovar_unicode16_general_category_ranges", result.general_categories
    )
    _emit_string_ranges(writer, "kovar_unicode16_script_ranges", result.scripts)
    _emit_script_extensions(writer, result)
    _emit_string_ranges(
        writer, "kovar_unicode16_grapheme_break_ranges", result.grapheme_breaks
    )
    _emit_string_ranges(
        writer, "kovar_unicode16_indic_conjunct_break_ranges",
        result.indic_conjunct_breaks,
    )
    _emit_numeric_ranges(
        writer, "kovar_unicode16_combining_class_ranges", result.combining_classes
    )
    for name, ranges in sorted(result.quick_checks.items()):
        identifier = "kovar_unicode16_" + name.lower() + "_ranges"
        _emit_string_ranges(writer, identifier, ranges)
    _emit_binary_properties(writer, result)
    _emit_string_properties(writer, result)
    _emit_normalization(writer, result)

    writer.line("static inline const char *kovar_unicode16_general_category(uint32_t code_point)")
    writer.line("{")
    writer.line("    return kovar_unicode16_lookup_range(")
    writer.line("        kovar_unicode16_general_category_ranges,")
    writer.line("        sizeof(kovar_unicode16_general_category_ranges) /")
    writer.line("            sizeof(kovar_unicode16_general_category_ranges[0]),")
    writer.line("        code_point, \"Cn\");")
    writer.line("}")
    writer.line()
    writer.line("static inline const char *kovar_unicode16_script(uint32_t code_point)")
    writer.line("{")
    writer.line("    return kovar_unicode16_lookup_range(")
    writer.line("        kovar_unicode16_script_ranges,")
    writer.line("        sizeof(kovar_unicode16_script_ranges) /")
    writer.line("            sizeof(kovar_unicode16_script_ranges[0]),")
    writer.line("        code_point, \"Unknown\");")
    writer.line("}")
    writer.line()
    writer.line("static inline const char *kovar_unicode16_grapheme_break(uint32_t code_point)")
    writer.line("{")
    writer.line("    return kovar_unicode16_lookup_range(")
    writer.line("        kovar_unicode16_grapheme_break_ranges,")
    writer.line("        sizeof(kovar_unicode16_grapheme_break_ranges) /")
    writer.line("            sizeof(kovar_unicode16_grapheme_break_ranges[0]),")
    writer.line("        code_point, \"Other\");")
    writer.line("}")
    writer.line()
    writer.line("static inline uint32_t kovar_unicode16_combining_class(uint32_t code_point)")
    writer.line("{")
    writer.line("    return kovar_unicode16_lookup_numeric_range(")
    writer.line("        kovar_unicode16_combining_class_ranges,")
    writer.line("        sizeof(kovar_unicode16_combining_class_ranges) /")
    writer.line("            sizeof(kovar_unicode16_combining_class_ranges[0]),")
    writer.line("        code_point, 0u);")
    writer.line("}")
    writer.line()
    writer.line("#ifdef __cplusplus")
    writer.line("}")
    writer.line("#endif")
    writer.line()
    writer.line("#endif /* KOVAR_UNICODE16_TABLES_H */")
    return writer.render()


def render_output_manifest(
    result: BuildResult,
    input_manifest: InputManifest,
    artifacts: dict[str, bytes],
) -> bytes:
    artifact_records = [
        {
            "path": name,
            "bytes": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
        }
        for name, payload in sorted(artifacts.items())
    ]
    document = {
        "format": "kovar.unicode16.manifest",
        "format_version": 1,
        "unicode_version": result.unicode_version,
        "generator": "tools/unicode16/generate.py",
        "input_manifest_schema": 1,
        "input_set_sha256": input_manifest.input_set_sha256,
        "input_set_sha256_recipe": (
            'SHA-256 over sorted "<sha256>  <relative-path>\\n" lines'
        ),
        "inputs": [
            {"path": pin.path, "sha256": pin.sha256, "url": pin.url}
            for pin in input_manifest.sources
        ],
        "ucd_archive": {
            "url": input_manifest.archive_url,
            "sha256": input_manifest.archive_sha256,
        },
        "artifacts": artifact_records,
        "dataset_sha256": dataset_digest(artifacts),
        "dataset_sha256_recipe": (
            'SHA-256 over sorted "<artifact-sha256>  <artifact-path>\\n" lines'
        ),
        "counts": result.counts(),
        "v_mode_string_properties": list(result.v_mode_string_properties),
    }
    text = json.dumps(document, indent=2, sort_keys=True, ensure_ascii=True)
    return (text + "\n").encode("utf-8")


def render_outputs(
    result: BuildResult,
    input_manifest: InputManifest,
) -> dict[str, bytes]:
    tables = artifact_bytes(result)
    return {
        **tables,
        OUTPUT_MANIFEST: render_output_manifest(result, input_manifest, tables),
    }


def _write_read_only(path: Path, payload: bytes) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if path.exists():
            path.chmod(0o644)
        os.replace(temporary, path)
        path.chmod(0o444)
    except BaseException:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        raise


def write_outputs(output_dir: Path, outputs: dict[str, bytes]) -> None:
    """Atomically publish deterministic, read-only artifacts."""
    output_dir.mkdir(parents=True, exist_ok=True)
    if not output_dir.is_dir():
        raise NotADirectoryError(output_dir)
    unexpected = sorted(set(outputs) - set(OUTPUT_NAMES))
    if unexpected:
        raise ValueError(f"unexpected output artifacts: {unexpected!r}")
    for name, payload in outputs.items():
        _write_read_only(output_dir / name, payload)
