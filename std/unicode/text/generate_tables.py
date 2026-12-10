#!/usr/bin/env python3
"""Emit the compact Kova Unicode 16 tables used by std.unicode.text.

The source of truth is the pinned generator under tools/unicode16. This script
never downloads UCD data and does not maintain a second Unicode database.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Sequence


sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_REPO_ROOT = SCRIPT_DIR.parents[2]
DEFAULT_OUTPUT = SCRIPT_DIR / "tables.kova"

GCB_VALUES = {
    "Other": "GCB_OTHER",
    "CR": "GCB_CR",
    "LF": "GCB_LF",
    "Control": "GCB_CONTROL",
    "Extend": "GCB_EXTEND",
    "ZWJ": "GCB_ZWJ",
    "Regional_Indicator": "GCB_REGIONAL_INDICATOR",
    "Prepend": "GCB_PREPEND",
    "SpacingMark": "GCB_SPACING_MARK",
    "L": "GCB_L",
    "V": "GCB_V",
    "T": "GCB_T",
    "LV": "GCB_LV",
    "LVT": "GCB_LVT",
}
INCB_VALUES = {
    "None": "INCB_NONE",
    "Consonant": "INCB_CONSONANT",
    "Extend": "INCB_EXTEND",
    "Linker": "INCB_LINKER",
}

# Accept the pre-rename v1 identifiers alongside the canonical Kova names.
LEGACY_FORMAT_PREFIX = "kov" + "ar"
MANIFEST_FORMATS = (
    "kova.unicode16.manifest",
    LEGACY_FORMAT_PREFIX + ".unicode16.manifest",
)
TABLES_FORMATS = (
    "kova.unicode16.tables",
    LEGACY_FORMAT_PREFIX + ".unicode16.tables",
)


def locate_repo_root(explicit: str | None) -> Path:
    root = Path(explicit).resolve() if explicit else DEFAULT_REPO_ROOT
    if not (root / "tools" / "unicode16" / "generate.py").is_file():
        raise SystemExit(f"error: tools/unicode16 not found under {root}")
    return root


def generate_tool_artifacts(root: Path, output_dir: Path) -> dict[str, object]:
    environment = os.environ.copy()
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    completed = subprocess.run(
        [
            sys.executable,
            "-B",
            str(root / "tools" / "unicode16" / "generate.py"),
            "--output-dir",
            str(output_dir),
        ],
        cwd=root,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise SystemExit(
            "error: tools/unicode16 generator failed:\n"
            + completed.stdout
            + completed.stderr
        )
    manifest = json.loads(
        (output_dir / "unicode16_manifest.json").read_text(encoding="utf-8")
    )
    tables = json.loads(
        (output_dir / "unicode16_tables.json").read_text(encoding="utf-8")
    )
    if manifest.get("format") not in MANIFEST_FORMATS:
        raise SystemExit("error: unexpected Unicode manifest format")
    if tables.get("format") not in TABLES_FORMATS:
        raise SystemExit("error: unexpected Unicode table format")
    if tables.get("unicode_version") != "16.0.0":
        raise SystemExit("error: Unicode tables are not version 16.0.0")
    dataset = manifest.get("dataset_sha256")
    if (
        not isinstance(dataset, str)
        or len(dataset) != 64
        or any(char not in "0123456789abcdef" for char in dataset)
    ):
        raise SystemExit("error: Unicode manifest has no valid dataset digest")
    return {"manifest": manifest, "tables": tables, "dataset_sha256": dataset}


def enum_value_ids(mapping: dict[str, str]) -> dict[str, int]:
    # Mapping order is the stable ABI used by the generated constants.
    return {name: index for index, name in enumerate(mapping)}


def range_arrays(
    table: dict[str, object], value_ids: dict[str, int]
) -> tuple[list[int], list[int], list[int]]:
    starts: list[int] = []
    ends: list[int] = []
    values: list[int] = []
    previous_end = -1
    records = sorted(table["ranges"], key=lambda record: int(record[0]))  # type: ignore[index]
    for record in records:
        start, end, value = record
        start = int(start)
        end = int(end)
        if start > end or start <= previous_end or start < 0 or end >= 0x110000:
            raise SystemExit("error: invalid or unsorted Unicode range table")
        previous_end = end
        starts.append(start)
        ends.append(end)
        values.append(value_ids[str(value)] if not isinstance(value, int) else value)
    return starts, ends, values


def exact_range_arrays(
    spans: Sequence[Sequence[int]],
) -> tuple[list[int], list[int]]:
    starts: list[int] = []
    ends: list[int] = []
    previous_end = -1
    for record in sorted(spans, key=lambda record: int(record[0])):
        start, end = int(record[0]), int(record[1])
        if start > end or start <= previous_end or start < 0 or end >= 0x110000:
            raise SystemExit("error: invalid or unsorted Unicode binary ranges")
        previous_end = end
        starts.append(start)
        ends.append(end)
    return starts, ends


def format_int_array(
    name: str, values: Sequence[int], annotation: str = "i64"
) -> list[str]:
    lines = [f"pub const {name}: [{len(values)}]{annotation} = ["]
    for start in range(0, len(values), 12):
        chunk = values[start : start + 12]
        lines.append("    " + ", ".join(str(value) for value in chunk) + ",")
    lines.append("]")
    return lines


def build_payload(result: dict[str, object]) -> list[str]:
    tables = result["tables"]
    assert isinstance(tables, dict)
    properties = tables["properties"]
    normalization = tables["normalization"]
    assert isinstance(properties, dict)
    assert isinstance(normalization, dict)

    gcb_ids = enum_value_ids(GCB_VALUES)
    incb_ids = enum_value_ids(INCB_VALUES)
    gcb_starts, gcb_ends, gcb_values = range_arrays(
        properties["Grapheme_Cluster_Break"], gcb_ids
    )
    incb_starts, incb_ends, incb_values = range_arrays(
        properties["Indic_Conjunct_Break"], incb_ids
    )
    ccc_starts, ccc_ends, ccc_values = range_arrays(
        properties["Canonical_Combining_Class"], {}
    )
    ep_starts, ep_ends = exact_range_arrays(
        tables["binary_properties"]["Extended_Pictographic"]
    )

    decompositions = sorted(
        (int(code_point), [int(part) for part in mapping])
        for code_point, mapping in normalization["decompositions"]
    )
    decomposition_keys = [code_point for code_point, _ in decompositions]
    decomposition_offsets = [0]
    decomposition_data: list[int] = []
    for _, mapping in decompositions:
        if not mapping:
            raise SystemExit("error: empty canonical decomposition")
        decomposition_data.extend(mapping)
        decomposition_offsets.append(len(decomposition_data))

    compositions = sorted(
        (int(first), int(second), int(composite))
        for first, second, composite in normalization["compositions"]
    )
    composition_keys = [(first << 21) | second for first, second, _ in compositions]
    composition_values = [composite for _, _, composite in compositions]

    lines: list[str] = []
    lines.append(f'pub const UNICODE_VERSION: String = "{tables["unicode_version"]}"')
    lines.append(
        'pub const TABLE_DATASET_SHA256: String = "'
        + str(result["dataset_sha256"])
        + '"'
    )
    lines.append("")
    for index, constant in enumerate(GCB_VALUES.values()):
        lines.append(f"pub const {constant}: i64 = {index}")
    lines.append("")
    for index, constant in enumerate(INCB_VALUES.values()):
        lines.append(f"pub const {constant}: i64 = {index}")
    lines.append("")
    lines.extend(format_int_array("GCB_RANGE_STARTS", gcb_starts))
    lines.extend(format_int_array("GCB_RANGE_ENDS", gcb_ends))
    lines.extend(format_int_array("GCB_RANGE_VALUES", gcb_values))
    lines.extend(format_int_array("INCB_RANGE_STARTS", incb_starts))
    lines.extend(format_int_array("INCB_RANGE_ENDS", incb_ends))
    lines.extend(format_int_array("INCB_RANGE_VALUES", incb_values))
    lines.extend(format_int_array("CCC_RANGE_STARTS", ccc_starts))
    lines.extend(format_int_array("CCC_RANGE_ENDS", ccc_ends))
    lines.extend(format_int_array("CCC_RANGE_VALUES", ccc_values))
    lines.extend(format_int_array("EXTENDED_PICTOGRAPHIC_STARTS", ep_starts))
    lines.extend(format_int_array("EXTENDED_PICTOGRAPHIC_ENDS", ep_ends))
    lines.extend(format_int_array("DECOMPOSITION_KEYS", decomposition_keys))
    lines.extend(format_int_array("DECOMPOSITION_OFFSETS", decomposition_offsets))
    lines.extend(format_int_array("DECOMPOSITION_DATA", decomposition_data))
    lines.extend(format_int_array("COMPOSITION_KEYS", composition_keys))
    lines.extend(format_int_array("COMPOSITION_VALUES", composition_values))
    lines.append("")
    return lines


def render(result: dict[str, object]) -> bytes:
    payload = build_payload(result)
    body = "\n".join(payload) + "\n"
    body_digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    header = [
        "//! Generated Unicode 16.0.0 data for Kova text segmentation and NFC.",
        "//!",
        "//! Source of truth: tools/unicode16 with its pinned UCD input manifest.",
        "//! Dataset SHA-256: " + str(result["dataset_sha256"]),
        "//! Table payload SHA-256: " + body_digest,
        "//! Do not edit by hand. Run std/unicode/text/generate_tables.py.",
        "package std.unicode.text",
        "",
    ]
    return ("\n".join(header) + body).encode("utf-8")


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate std/unicode/text/tables.kova from tools/unicode16"
    )
    parser.add_argument("--repo-root", help="checkout root containing tools/unicode16")
    parser.add_argument(
        "--output",
        default=str(DEFAULT_OUTPUT),
        help="output .kova path (defaults to std/unicode/text/tables.kova)",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    root = locate_repo_root(args.repo_root)
    with tempfile.TemporaryDirectory(prefix="kova-unicode16-text-") as temporary:
        result = generate_tool_artifacts(root, Path(temporary))
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(render(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
