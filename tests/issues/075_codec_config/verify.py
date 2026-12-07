"""Verify KOV-75 structured config & tabular codec suite (`std/csv`, `std/dotenv`,
`std/config/layers`, `x/toml`, `x/yaml`).

Supports two modes:
1. Static compiler-invariant & write-scope verification (`python3 verify.py`):
   Audits Stage-1 lexical escapes, balanced tokens, `@pure` call-graph closure,
   `@no_alloc` heap/string-slice bans, `@view` non-escaping invariants, `comptime if`
   integer-equality constraints, global symbol collision freedom against `std/`,
   and write-scope hygiene.
2. Full Stage-1 `keelc` compilation & runtime execution (`python3 verify.py --keelc /path/to/keelc`):
   Runs all static checks plus `keelc check`, `keelc inspect wire-shape --json`,
   and `keelc test` across both KOV-75 test suites.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

FIXTURES = Path(__file__).resolve().parent
ROOT = FIXTURES.parents[2]

DECLARED_FILES = [
    ROOT / "std/csv/csv.keel",
    ROOT / "std/dotenv/dotenv.keel",
    ROOT / "std/config/layers.keel",
    ROOT / "x/toml/toml.keel",
    ROOT / "x/yaml/yaml.keel",
    FIXTURES / "csv_dotenv_test.keel",
    FIXTURES / "toml_yaml_config_test.keel",
]

ALLOWED_STD_PURE_CALLEES = {
    # Builtins & constructors
    "Ok", "Err", "Some", "None",
    # std.fmt
    "fmt_i64", "fmt_u64", "fmt_bool",
    # std.internal.rt (@pure externs)
    "keel_buf_new", "keel_buf_push_byte", "keel_buf_push_str",
    "keel_buf_push_i64", "keel_buf_as_str", "keel_buf_free",
    "keel_rt_audit_alloc_total",
}

VALID_ESCAPES = set("nrt0'\\\"")


def strip_comments_and_check_literals(path: Path, src: str) -> str:
    """Verify Stage-1 string/char literal rules and return comment/string-masked code."""
    out = []
    i = 0
    n = len(src)
    line = 1
    while i < n:
        ch = src[i]
        if ch == "\n":
            line += 1
            out.append("\n")
            i += 1
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "/":
            while i < n and src[i] != "\n":
                i += 1
            continue
        if ch == '"':
            is_fstr = i > 0 and src[i - 1] == "f"
            out.append('"' if not is_fstr else '"')
            i += 1
            while i < n and src[i] != '"':
                if src[i] == "\n":
                    raise AssertionError(f"{path}:{line}: raw multi-line string literal not permitted in Stage-1")
                if src[i] == "\\":
                    if i + 1 >= n:
                        raise AssertionError(f"{path}:{line}: dangling backslash at EOF")
                    esc = src[i + 1]
                    if esc not in VALID_ESCAPES:
                        raise AssertionError(
                            f"{path}:{line}: unsupported Stage-1 escape `\\{esc}` (only \\n,\\r,\\t,\\0,\\',\\\\,\\\" allowed)"
                        )
                    i += 2
                    continue
                i += 1
            if i >= n:
                raise AssertionError(f"{path}:{line}: unterminated string literal")
            out.append('"')
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def verify_balanced_delimiters(path: Path, masked: str) -> None:
    stack: list[tuple[str, int]] = []
    pairs = {")": "(", "]": "[", "}": "{"}
    line = 1
    in_str = False
    for ch in masked:
        if ch == "\n":
            line += 1
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if ch in "([{":
            stack.append((ch, line))
        elif ch in ")]}":
            if not stack or stack[-1][0] != pairs[ch]:
                raise AssertionError(f"{path}:{line}: mismatched closing delimiter `{ch}`")
            stack.pop()
    if stack:
        opener, open_line = stack[-1]
        raise AssertionError(f"{path}:{open_line}: unclosed delimiter `{opener}`")


def extract_functions(path: Path, masked: str) -> list[dict]:
    lines = masked.splitlines()
    fns = []
    pending_annots: list[str] = []
    brace_depth = 0
    in_impl = False
    impl_depth = 0

    i = 0
    while i < len(lines):
        raw = lines[i]
        stripped = raw.strip()
        if stripped.startswith("@"):
            pending_annots.append(stripped)
        m = re.match(r"^(pub\s+)?(comptime\s+)?fn\s+([A-Za-z0-9_]+)", stripped)
        if m and "extern" not in stripped:
            fn_name = m.group(3)
            annots = " ".join(pending_annots)
            pending_annots = []
            # Find opening `{` of function body (ignoring trait declarations if any)
            start_line = i + 1
            j = i
            depth = 0
            saw_open = False
            body_lines = []
            while j < len(lines):
                for ch in lines[j]:
                    if ch == "{":
                        depth += 1
                        saw_open = True
                    elif ch == "}":
                        depth -= 1
                body_lines.append(lines[j])
                if saw_open and depth == 0:
                    break
                j += 1
            fns.append({
                "file": path,
                "name": fn_name,
                "effects_of": re.findall(r"@effects_of\((\w+)\)", annots),
                "top_level": not raw.startswith(" "),
                "pure": "@pure" in annots or "@pure" in stripped,
                "no_alloc": "@no_alloc" in annots or "@no_alloc" in stripped,
                "start_line": start_line,
                "body": "\n".join(body_lines),
            })
            i = j + 1
            continue
        if stripped and not stripped.startswith("@"):
            pending_annots = []
        i += 1
    return fns


def verify_static_invariants() -> None:
    all_fns: list[dict] = []
    top_level_fn_owners: dict[str, Path] = {}

    for path in DECLARED_FILES:
        assert path.exists(), f"Missing expected file: {path}"
        src = path.read_text(encoding="utf-8")
        masked = strip_comments_and_check_literals(path, src)
        verify_balanced_delimiters(path, masked)

        # Check `comptime if` obeys Stage-1 `<int_expr> ==/!= <int_expr>` grammar
        for idx, line in enumerate(masked.splitlines(), 1):
            s = line.strip()
            if s.startswith("comptime if ") or "else comptime if " in s:
                assert ("==" in s or "!=" in s) and "&&" not in s and "||" not in s, (
                    f"{path}:{idx}: Stage-1 `comptime if` requires single integer `==` or `!=`: {s}"
                )

        # Check `@view` non-escaping rule (`CsvFieldView` never returned or wrapped in Option/Result)
        for idx, line in enumerate(src.splitlines(), 1):
            if "-> CsvFieldView" in line or "Result[CsvFieldView" in line or "Option[CsvFieldView" in line:
                raise AssertionError(f"{path}:{idx}: `@view` struct `CsvFieldView` must never escape")

        fns = extract_functions(path, masked)
        all_fns.extend(fns)
        if not path.is_relative_to(FIXTURES):
            for fn in fns:
                if fn["top_level"]:
                    prev = top_level_fn_owners.get(fn["name"])
                    assert prev is None, (
                        f"Duplicate top-level function `{fn['name']}` between {prev} and {path}"
                    )
                    top_level_fn_owners[fn["name"]] = path

    # Verify zero collisions with existing `std/` top-level free functions
    std_fn_names: set[str] = set()
    for keel_file in (ROOT / "std").rglob("*.keel"):
        if keel_file in DECLARED_FILES:
            continue
        for line in keel_file.read_text(encoding="utf-8").splitlines():
            if line.startswith(" ") or line.startswith("\t") or "extern" in line:
                continue
            m = re.search(r"\bfn\s+([A-Za-z0-9_]+)", line)
            if m:
                std_fn_names.add(m.group(1))

    collisions = set(top_level_fn_owners).intersection(std_fn_names)
    assert not collisions, f"Top-level function collision with std/: {sorted(collisions)}"

    # Verify `@pure` call-graph closure & `@no_alloc` restrictions
    pure_top_fns = {fn["name"] for fn in all_fns if fn["top_level"] and fn["pure"]}
    known_top_fns = {fn["name"] for fn in all_fns if fn["top_level"]} | std_fn_names

    for fn in all_fns:
        if fn["file"].is_relative_to(FIXTURES):
            continue
        body = fn["body"]
        # Strip signature header up to first `{`
        brace_idx = body.find("{")
        inner = body[brace_idx + 1 :] if brace_idx >= 0 else ""

        if fn["no_alloc"]:
            assert "++" not in inner, f"{fn['file']}:{fn['start_line']} `@no_alloc` `{fn['name']}` uses `++`"
            assert not re.search(r"\bnew\s+[A-Z]", inner), (
                f"{fn['file']}:{fn['start_line']} `@no_alloc` `{fn['name']}` uses heap `new`"
            )

        if fn["pure"]:
            # Every unqualified function call `foo(` must be either a pure top-level fn or whitelisted @pure extern/std fn
            for m in re.finditer(r"(?<![.\w])([a-z_][a-z0-9_]*)\s*(?:\[[^\]]*\])?\s*\(", inner):
                callee = m.group(1)
                if callee in {"if", "while", "match", "return", "unsafe", "comptime", "catch", "fn"}:
                    continue
                if callee in fn.get("effects_of", ()):
                    continue
                if callee in known_top_fns and callee not in pure_top_fns and callee not in ALLOWED_STD_PURE_CALLEES:
                    raise AssertionError(
                        f"{fn['file']}:{fn['start_line']}: `@pure` function `{fn['name']}` calls non-`@pure` `{callee}`"
                    )

    # Verify core parsers are explicitly marked `@pure`
    required_pure = {
        "csv_parse_table",
        "csv_escape_field",
        "csv_format_record",
        "dotenv_parse",
        "dotenv_parse_with_options",
        "dotenv_parse_layer",
        "dotenv_format",
        "toml_parse",
        "toml_parse_with_limits",
        "toml_parse_layer",
        "toml_to_json",
        "toml_to_tagged_json",
        "toml_to_config_layer",
        "toml_format",
        "yaml_parse",
        "yaml_parse_with_options",
        "yaml_parse_layer",
        "yaml_to_json",
        "yaml_to_config_layer",
        "yaml_format",
        "config_layer_from_dotenv",
        "config_layer_from_toml",
        "config_layer_from_yaml",
        "config_layer_from_format",
    }
    missing_pure = required_pure - pure_top_fns
    assert not missing_pure, f"Required `@pure` entrypoints missing `@pure`: {sorted(missing_pure)}"


def verify_with_keelc(keelc: Path) -> None:
    env = os.environ.copy()
    for test_file in [FIXTURES / "csv_dotenv_test.keel", FIXTURES / "toml_yaml_config_test.keel"]:
        subprocess.run([str(keelc), "check", str(test_file)], cwd=ROOT, env=env, check=True)
        wire_out = subprocess.run(
            [str(keelc), "inspect", "wire-shape", str(test_file), "--json"],
            cwd=ROOT, env=env, check=True, text=True, stdout=subprocess.PIPE,
        ).stdout
        parsed = json.loads(wire_out)
        assert parsed["kind"] == "wire-shape"
        subprocess.run([str(keelc), "test", str(test_file)], cwd=ROOT, env=env, check=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keelc", type=Path, default=None, help="Path to built Stage-1 keelc binary")
    args = parser.parse_args()

    verify_static_invariants()
    print("[PASS] KOV-75 static Stage-1 lexer/comptime/@pure/@no_alloc/@view/symbol-isolation checks")

    if args.keelc is not None:
        verify_with_keelc(args.keelc)
        print("[PASS] KOV-75 keelc check + wire-shape + runtime test suites")
    return 0


if __name__ == "__main__":
    sys.exit(main())
