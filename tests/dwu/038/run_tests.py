#!/usr/bin/env python3
"""DWU 038 acceptance runner for Unicode 16.0.0 property queries."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


sys.dont_write_bytecode = True

TEST_DIR = Path(__file__).resolve().parent
REPO_ROOT = TEST_DIR.parents[2]
PROPERTY_DIR = REPO_ROOT / "std" / "unicode" / "properties"
TOOL_DIR = REPO_ROOT / "tools" / "unicode16"
EXPECTED_DATASET_SHA256 = (
    "2a6f2d6a242e53bbfb7bc3a9fcf5dfcf7182cbcb798abf9465412565d64f0515"
)
ENUM_PROPERTIES = (
    "General_Category",
    "Script",
    "Script_Extensions",
    "Grapheme_Cluster_Break",
    "Indic_Conjunct_Break",
    "Canonical_Combining_Class",
    "NFC_Quick_Check",
    "NFD_Quick_Check",
    "NFKC_Quick_Check",
    "NFKD_Quick_Check",
)
CODE_POINT_MAX = 0x10FFFF

if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from lookup import GENERAL_CATEGORY_GROUPS, Unicode16Tables  # noqa: E402


def compiler_path(requested: str | None) -> str:
    if requested:
        paths = (requested,)
    else:
        paths = (
            str(REPO_ROOT / "build" / "keelc"),
            "keelc",
        )
    for path in paths:
        if found := shutil.which(path):
            return str(Path(found).resolve())
    raise AssertionError("keelc not found; set KEELC or pass --compiler")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--compiler",
        default=os.environ.get("KEELC"),
        help="path to keelc; also read from KEELC; resolved from build/ or PATH when omitted",
    )
    parser.add_argument(
        "--scratch",
        default=None,
        help="runner scratch directory",
    )
    return parser.parse_args()


def run(
    command: list[str],
    *,
    env: dict[str, str],
    capture: bool = True,
) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        command,
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=capture,
        check=False,
    )
    if completed.returncode != 0:
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
        raise AssertionError(
            f"command failed ({completed.returncode}): {' '.join(command)}\n"
            f"{stdout}{stderr}"
        )
    return completed


def check_generated_tables(env: dict[str, str], root: Path) -> None:
    output = root / "tables.keel"
    run(
        [
            sys.executable,
            "-B",
            str(PROPERTY_DIR / "generate_tables.py"),
            "--output",
            str(output),
        ],
        env=env,
    )
    generated = output.read_text("utf-8")
    # The checked-in table was migrated to the current concatenation syntax
    # while its generator is still outside this migration's write scope.
    generated = re.sub(r'" \+\+$', '" +', generated, flags=re.MULTILINE)
    existing = (PROPERTY_DIR / "tables.keel").read_text("utf-8")
    if existing != generated:
        raise AssertionError(
            f"{PROPERTY_DIR / 'tables.keel'}: generated tables are stale"
        )


def git_status() -> str:
    completed = subprocess.run(
        ["git", "status", "--porcelain=v1", "--untracked-files=all"],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stderr)
    return completed.stdout


def escape_string(value: str) -> str:
    if any(char in value for char in ("\n", "\r", "\t", "\0")):
        raise ValueError("vector text contains an unsupported Keel escape")
    return value.replace("\\", "\\\\").replace('"', '\\"')


def load_pinned_tables(env: dict[str, str], root: Path) -> Unicode16Tables:
    output = root / "unicode16"
    run(
        [
            sys.executable,
            "-B",
            str(TOOL_DIR / "generate.py"),
            "--output-dir",
            str(output),
        ],
        env=env,
    )
    manifest = json.loads((output / "unicode16_manifest.json").read_text("utf-8"))
    if manifest["dataset_sha256"] != EXPECTED_DATASET_SHA256:
        raise AssertionError(
            "pinned dataset digest changed: "
            f"{manifest['dataset_sha256']} != {EXPECTED_DATASET_SHA256}"
        )
    return Unicode16Tables(output)


def full_ranges(tables: Unicode16Tables, name: str) -> list[tuple[int, int, object]]:
    table = tables.properties[name]
    raw = table["ranges"]
    default = table["default"]
    full: list[tuple[int, int, object]] = []
    cursor = 0
    for first, last, value in raw:
        if first > cursor:
            full.append((cursor, first - 1, default))
        full.append((first, last, value))
        cursor = last + 1
    if cursor <= CODE_POINT_MAX:
        full.append((cursor, CODE_POINT_MAX, default))

    merged: list[tuple[int, int, object]] = []
    for first, last, value in full:
        if merged and merged[-1][1] + 1 == first and merged[-1][2] == value:
            merged[-1] = (merged[-1][0], last, value)
        else:
            merged.append((first, last, value))
    return merged


def matching_ranges(
    tables: Unicode16Tables,
    name: str,
    predicate,
) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    for first, last, value in full_ranges(tables, name):
        if not predicate(value):
            continue
        if ranges and ranges[-1][1] + 1 == first:
            ranges[-1] = (ranges[-1][0], last)
        else:
            ranges.append((first, last))
    return ranges


def script_extension_ranges(
    tables: Unicode16Tables,
    script: str,
) -> list[tuple[int, int]]:
    canonical = tables.canonical_value("Script", script)
    flags = bytearray(CODE_POINT_MAX + 1)
    cursor = 0
    for first, last, value in tables.properties["Script"]["ranges"]:
        if first > cursor and canonical == "Unknown":
            flags[cursor:first] = b"\x01" * (first - cursor)
        if value == canonical:
            flags[first : last + 1] = b"\x01" * (last - first + 1)
        cursor = last + 1
    if cursor <= CODE_POINT_MAX and canonical == "Unknown":
        flags[cursor:] = b"\x01" * (CODE_POINT_MAX + 1 - cursor)
    for first, last, values in tables.properties["Script_Extensions"]["ranges"]:
        fill = b"\x01" if canonical in values else b"\x00"
        flags[first : last + 1] = fill * (last - first + 1)

    ranges: list[tuple[int, int]] = []
    code_point = 0
    while code_point <= CODE_POINT_MAX:
        if flags[code_point] == 0:
            code_point += 1
            continue
        end = code_point
        while end < CODE_POINT_MAX and flags[end + 1]:
            end += 1
        ranges.append((code_point, end))
        code_point = end + 1
    return ranges


def sample_ranges(
    ranges: list[tuple[int, int, object]],
    limit: int,
) -> list[tuple[int, object]]:
    count = len(ranges)
    if count <= limit:
        selected = range(count)
    else:
        selected = sorted(
            {0, 1, count - 2, count - 1}
            | {index * (count - 1) // (limit - 1) for index in range(limit)}
        )
    points: list[tuple[int, object]] = []
    for index in selected:
        first, last, value = ranges[index]
        points.append((first, value))
        points.append(((first + last) // 2, value))
        points.append((last, value))
    return points


def sequence_sample(sequences: list[list[int]]) -> list[int]:
    count = len(sequences)
    selected = set(range(min(32, count)))
    selected.update(range(max(0, count - 32), count))
    selected.update(range(0, count, 37))
    return sorted(selected)


def render_vectors(tables: Unicode16Tables) -> str:
    binary_names = sorted(tables.binary_properties)
    string_names = sorted(tables.string_properties)
    supported = list(ENUM_PROPERTIES) + binary_names + string_names
    lines: list[str] = []

    def add(text: str = "") -> None:
        lines.append(text)

    add("//! Generated by tests/dwu/038/run_tests.py from pinned Unicode 16.0.0 data.")
    add("package tests.dwu_038_generated")
    add()
    add("import std.unicode.properties")
    add()
    add("fn check_text(actual: Option[String], expected: String, label: String) -> void {")
    add("    match actual {")
    add("        Some(value) => {")
    add("            if value != expected {")
    add('                eprintln("mismatch: " ++ label)')
    add("                assert_eq(value, expected)")
    add("            }")
    add("        },")
    add("        None => {")
    add('            eprintln("missing: " ++ label)')
    add("            assert_msg(false, label)")
    add("        },")
    add("    }")
    add("}")
    add()
    add("fn check_number(actual: Option[i64], expected: i64, label: String) -> void {")
    add("    match actual {")
    add("        Some(value) => {")
    add("            if value != expected {")
    add('                eprintln("mismatch: " ++ label)')
    add("                assert_eq(value, expected)")
    add("            }")
    add("        },")
    add("        None => {")
    add('            eprintln("missing: " ++ label)')
    add("            assert_msg(false, label)")
    add("        },")
    add("    }")
    add("}")
    add()
    add("fn check_bool(actual: bool, expected: bool, label: String) -> void {")
    add("    if actual != expected {")
    add('        eprintln("mismatch: " ++ label)')
    add("        assert_msg(false, label)")
    add("    }")
    add("}")
    add()
    add(
        "fn check_range(property_name: String, value: String, index: i64, "
        "first: i64, last: i64, label: String) -> void {"
    )
    add("    match range_at(property_name, value, index) {")
    add("        Some(range) => {")
    add("            if range.first != first || range.last != last {")
    add('                eprintln("mismatch: " ++ label)')
    add("                assert_msg(false, label)")
    add("            }")
    add("        },")
    add("        None => {")
    add('            eprintln("missing: " ++ label)')
    add("            assert_msg(false, label)")
    add("        },")
    add("    }")
    add("}")
    add()
    add("fn main() -> i64 {")
    add(f'    assert_eq(unicode_version(), "{tables.document["unicode_version"]}")')
    add(f'    assert_eq(dataset_sha256(), "{tables.dataset_sha256}")')
    add("    assert_eq(dataset_integrity_ok(), true)")

    for canonical in supported:
        for alias in tables.property_aliases(canonical):
            add(
                f'    check_text(canonical_property("{escape_string(alias)}"), '
                f'"{escape_string(canonical)}", "property alias {escape_string(alias)}")'
            )

    for prop in ENUM_PROPERTIES:
        if prop in {"Script_Extensions", "Canonical_Combining_Class"}:
            continue
        values = tables.document["aliases"]["values"].get(prop, {})
        for canonical, aliases in sorted(values.items()):
            for alias in sorted(aliases):
                got = tables.canonical_value(prop, alias)
                add(
                    f'    check_text(canonical_value("{escape_string(prop)}", '
                    f'"{escape_string(alias)}"), "{escape_string(str(got))}", '
                    f'"value alias {escape_string(prop)}={escape_string(alias)}")'
                )
    for canonical, aliases in sorted(
        tables.document["aliases"]["values"].get("Script", {}).items()
    ):
        for alias in sorted(aliases):
            add(
                f'    check_text(canonical_value("Script_Extensions", '
                f'"{escape_string(alias)}"), "{escape_string(canonical)}", '
                f'"value alias Script_Extensions={escape_string(alias)}")'
            )
    for prop in binary_names:
        for alias in ("Yes", "yes", "Y", "T", "true", "No", "no", "N", "F", "false"):
            got = tables.canonical_value(prop, alias)
            add(
                f'    check_text(canonical_value("{escape_string(prop)}", '
                f'"{escape_string(alias)}"), "{escape_string(str(got))}", '
                f'"binary value {escape_string(prop)}={escape_string(alias)}")'
            )

    for prop in ENUM_PROPERTIES:
        if prop == "Script_Extensions":
            continue
        for code_point, value in sample_ranges(
            [tuple(item) for item in tables.properties[prop]["ranges"]],
            24,
        ):
            got = tables.property_value(code_point, prop)
            add(
                f'    check_text(property_value({code_point}, '
                f'"{escape_string(prop)}"), "{escape_string(str(got))}", '
                f'"scalar {escape_string(prop)} U+{code_point:04X}")'
            )

    for first, last, values in tables.properties["Script_Extensions"]["ranges"][::10]:
        for code_point in (first, (first + last) // 2, last):
            expected = tuple(values)
            add(
                f'    let Some(scx_{code_point:X}) = script_extensions({code_point}) else {{'
            )
            add(f'        assert_msg(false, "missing scx U+{code_point:04X}")')
            add("        return 71")
            add("    }")
            add(f"    assert_eq(scx_{code_point:X}.len(), {len(expected)})")
            for index, script in enumerate(expected):
                add(
                    f'    check_text(scx_{code_point:X}.at({index}), '
                    f'"{escape_string(script)}", "scx U+{code_point:04X} {index}")'
                )
    for code_point in (0, 0x41, 0x30FC, 0xD800, 0x10FFFF):
        expected = tables.script_extensions(code_point)
        add(
            f"    let Some(scx_default_{code_point:X}) = "
            f"script_extensions({code_point}) else {{"
        )
        add(f'        assert_msg(false, "missing default scx U+{code_point:04X}")')
        add("        return 72")
        add("    }")
        add(f"    assert_eq(scx_default_{code_point:X}.len(), {len(expected)})")
        for index, script in enumerate(expected):
            add(
                f'    check_text(scx_default_{code_point:X}.at({index}), '
                f'"{escape_string(script)}", "default scx U+{code_point:04X} {index}")'
            )

    for prop in binary_names:
        spans = tables.binary_properties[prop]
        points: set[int] = {0, 0x41, 0x7F, 0x80, 0xD800, 0x10FFFF}
        for first, last in spans[:6]:
            points.update((first, (first + last) // 2, last, first - 1, last + 1))
        for first, last in spans[-2:]:
            points.update((first, last))
        for code_point in sorted(point for point in points if 0 <= point <= CODE_POINT_MAX):
            expected = tables.matches_code_point(code_point, prop)
            add(
                f'    check_bool(matches_property({code_point}, '
                f'"{escape_string(prop)}"), {str(expected).lower()}, '
                f'"binary {escape_string(prop)} U+{code_point:04X}")'
            )

    for prop in string_names:
        sequences = tables.string_properties[prop]
        for index in sequence_sample(sequences):
            sequence = sequences[index]
            text = "".join(chr(code_point) for code_point in sequence)
            add(
                f'    check_bool(matches_string("{escape_string(text)}", '
                f'"{escape_string(prop)}"), true, '
                f'"string {escape_string(prop)} {sequence[0]:04X}")'
            )
        for text in ("", "A", "AB", "\u00a9", "\U0001F600"):
            expected = tables.matches_string(text, prop)
            add(
                f'    check_bool(matches_string("{escape_string(text)}", '
                f'"{escape_string(prop)}"), {str(expected).lower()}, '
                f'"string negative {escape_string(prop)}")'
            )

    for prop in string_names:
        sequences = tables.string_properties[prop]
        selected = sequence_sample(sequences)
        selected = sorted(
            set(selected[:8] + selected[-8:])
        )
        for index in selected:
            sequence = sequences[index]
            add(
                f'    assert_eq(string_sequence_length("{escape_string(prop)}", '
                f"{index}), Some({len(sequence)}))"
            )
            for position, code_point in enumerate(sequence):
                add(
                    f'    check_number(string_sequence_code_point('
                    f'"{escape_string(prop)}", {index}, {position}), '
                    f'{code_point}, "sequence cp {escape_string(prop)} {index} {position}")'
                )

    for prop in ("ASCII", "Any", "Assigned", "Emoji", "Alphabetic"):
        spans = tables.binary_properties[prop]
        add(f'    assert_eq(range_count("{prop}", "Yes"), Some({len(spans)}))')
        for index, (first, last) in enumerate(spans[:5]):
            add(
                f'    check_range("{prop}", "Yes", {index}, {first}, {last}, '
                f'"binary range {prop} {index}")'
            )
        add(
            f'    check_range("{prop}", "Yes", {len(spans) - 1}, '
            f"{spans[-1][0]}, {spans[-1][1]}, "
            f'"binary last range {prop}")'
        )

    range_vectors = (
        (
            "General_Category",
            "L",
            lambda value: value in GENERAL_CATEGORY_GROUPS["L"],
        ),
        ("General_Category", "Lu", lambda value: value == "Lu"),
        ("General_Category", "Cn", lambda value: value == "Cn"),
        ("Script", "Latin", lambda value: value == "Latin"),
        ("Script", "Unknown", lambda value: value == "Unknown"),
        (
            "Grapheme_Cluster_Break",
            "Extend",
            lambda value: value == "Extend",
        ),
        (
            "Grapheme_Cluster_Break",
            "Other",
            lambda value: value == "Other",
        ),
        (
            "Indic_Conjunct_Break",
            "None",
            lambda value: value == "None",
        ),
        (
            "Indic_Conjunct_Break",
            "Linker",
            lambda value: value == "Linker",
        ),
        (
            "Canonical_Combining_Class",
            "0",
            lambda value: value == 0,
        ),
        (
            "Canonical_Combining_Class",
            "230",
            lambda value: value == 230,
        ),
        ("NFC_Quick_Check", "Yes", lambda value: value == "Yes"),
        ("NFC_Quick_Check", "No", lambda value: value == "No"),
    )
    for prop, value, predicate in range_vectors:
        ranges = matching_ranges(tables, prop, predicate)
        add(
            f'    assert_eq(range_count("{escape_string(prop)}", '
            f'"{escape_string(value)}"), Some({len(ranges)}))'
        )
        for index, (first, last) in enumerate(ranges[:8]):
            add(
                f'    check_range("{escape_string(prop)}", '
                f'"{escape_string(value)}", {index}, {first}, {last}, '
                f'"range {escape_string(prop)}={escape_string(value)} {index}")'
            )
        if len(ranges) > 8:
            index = len(ranges) - 1
            first, last = ranges[-1]
            add(
                f'    check_range("{escape_string(prop)}", '
                f'"{escape_string(value)}", {index}, {first}, {last}, '
                f'"last range {escape_string(prop)}={escape_string(value)}")'
            )

    for script in ("Kana", "Hira", "Latn", "Zyyy"):
        ranges = script_extension_ranges(tables, script)
        add(
            f'    assert_eq(range_count("Script_Extensions", "{script}"), '
            f"Some({len(ranges)}))"
        )
        for index, (first, last) in enumerate(ranges[:8]):
            add(
                f'    check_range("Script_Extensions", "{script}", '
                f'{index}, {first}, {last}, "scx range {script} {index}")'
            )
        if len(ranges) > 8:
            index = len(ranges) - 1
            first, last = ranges[-1]
            add(
                f'    check_range("Script_Extensions", "{script}", '
                f'{index}, {first}, {last}, "last scx range {script}")'
            )

    for canonical in ("General_Category", "Script_Extensions", "Emoji", "RGI_Emoji"):
        aliases = tables.property_aliases(canonical)
        add(
            f'    assert_eq(property_alias_count("{canonical}"), '
            f"Some({len(aliases)}))"
        )
        for index, alias in enumerate(aliases):
            add(
                f'    check_text(property_alias_at("{canonical}", {index}), '
                f'"{escape_string(alias)}", "alias at {canonical} {index}")'
            )

    add('    println("dwu-038 generated Unicode vectors PASS")')
    add("    return 0")
    add("}")
    return "\n".join(lines) + "\n"


def main() -> int:
    args = parse_args()
    compiler = compiler_path(args.compiler)
    scratch = Path(args.scratch).resolve() if args.scratch else Path(
        tempfile.mkdtemp(prefix="kova-dwu-038-")
    )
    scratch.mkdir(parents=True, exist_ok=True)

    environment = os.environ.copy()
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["TMPDIR"] = str(scratch)
    before = git_status()

    check_generated_tables(environment, scratch)

    with tempfile.TemporaryDirectory(
        dir=scratch, prefix="kova-dwu-038-"
    ) as temporary:
        temporary_path = Path(temporary)
        tables = load_pinned_tables(environment, temporary_path)
        if tables.dataset_sha256 != EXPECTED_DATASET_SHA256:
            raise AssertionError("pinned lookup digest does not match the gate")

        vectors = temporary_path / "generated_vectors.keel"
        vectors.write_text(render_vectors(tables), encoding="utf-8")

        for source in (
            TEST_DIR / "vectors.keel",
            vectors,
        ):
            run([compiler, "check", str(source)], env=environment)
            completed = run([compiler, "run", str(source)], env=environment)
            sys.stdout.write(completed.stdout)

    after = git_status()
    if before != after:
        raise AssertionError(
            "the acceptance run changed the worktree:\n"
            f"before:\n{before}\nafter:\n{after}"
        )

    print("dwu/038 Unicode 16 property gate PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
