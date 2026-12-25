#!/usr/bin/env python3
"""Verify the RFC-0024 public built-in compiler annotation budget (<= 15).

Pure whitelist gate over:
1. Public core built-in primitives documented in `docs/annotations.md`.
2. Compiler-recognized built-in annotations in `compiler/kova_hir_model.kova`
   (`hir_is_frontend_only_annotation`, `hir_is_abi_annotation`) and
   `compiler/kova_hir_resolve_exports.kova` (`hir_builtin_annotation_targets`).

Every compiler-recognized annotation must belong to an explicitly classified
whitelist so unapproved built-in annotations cannot sneak into the compiler
frontend, and the public core built-in primitive count must stay <= 15.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys


PUBLIC_BUILTIN_BUDGET = 15

# 15 core public built-in compiler primitives (RFC-0024 / RFC-0025).
CORE_BUILTIN_WHITELIST: frozenset[str] = frozenset({
    "annotation",
    "cfg",
    "derive",
    "effects_of",
    "export",
    "io",
    "must_use",
    "no_alloc",
    "no_suspend",
    "pure",
    "repr",
    "scoped",
    "test",
    "thread_bound",
    "unique",
})

# Sidecar verification, effect-lattice projection, and modeling namespace
# (RFC-0023 / RFC-0026 / RFC-0028).
SIDECAR_NAMESPACE_WHITELIST: frozenset[str] = frozenset({
    "assumes",
    "budget",
    "contract",
    "decreases",
    "ensures",
    "invariant",
    "loop_invariant",
    "no_io",
    "no_panic",
    "observes",
    "pure_api",
    "requires",
    "state_machine",
})

# Diagnostic, documentation, and tooling pragmas (excluded from semantic budget).
DIAGNOSTIC_PRAGMA_WHITELIST: frozenset[str] = frozenset({
    "allow",
    "bench",
    "deny",
    "deprecated",
    "doc",
    "expect",
    "experimental",
    "forbid",
    "fuzz",
    "internal",
    "preview",
    "property",
    "qualified_imports",
    "schema",
    "since",
    "stable",
    "track_caller",
    "unstable",
})

# Low-level backend codegen / ABI hints (non-semantic directives).
BACKEND_HINT_WHITELIST: frozenset[str] = frozenset({
    "align",
    "c_layout",
    "cold",
    "fast_math",
    "hot",
    "inline",
    "multiversion",
    "no_mangle",
    "no_sanitize",
    "packed",
    "sync_lock_guard",
    "thread_local",
    "tls",
})

# Transitional legacy shims / library-migrated schemas (RFC-0025 / RFC-0026).
# Frozen: may only shrink, never grow.
LEGACY_MIGRATED_WHITELIST: frozenset[str] = frozenset({
    "arg",
    "callback_send",
    "callback_sync",
    "error",
    "from",
    "json",
    "sensitive",
    "sql",
    "validate",
})

# Explicitly retired annotations that must never reappear in compiler tables.
RETIRED_ANNOTATIONS: frozenset[str] = frozenset({
    "complexity",
    "proves",
    "view",
})

ALL_ALLOWED_COMPILER_ANNOTATIONS: frozenset[str] = (
    CORE_BUILTIN_WHITELIST
    | SIDECAR_NAMESPACE_WHITELIST
    | DIAGNOSTIC_PRAGMA_WHITELIST
    | BACKEND_HINT_WHITELIST
    | LEGACY_MIGRATED_WHITELIST
)

ALLOWED_DISPATCH_CALLS: frozenset[str] = frozenset({"str_eq"})
DISPATCH_KEYWORDS: frozenset[str] = frozenset({"if", "else", "return", "match", "while", "for"})


def strip_comments_preserving_strings(text: str) -> str:
    """Strip `//` and nested `/* ... */` comments while preserving string literals."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            depth = 1
            i += 2
            while i < n and depth > 0:
                if text[i] == "/" and i + 1 < n and text[i + 1] == "*":
                    depth += 1
                    i += 2
                elif text[i] == "*" and i + 1 < n and text[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    if text[i] == "\n":
                        out.append("\n")
                    i += 1
            continue
        if ch == '"':
            out.append(ch)
            i += 1
            while i < n:
                c = text[i]
                out.append(c)
                if c == "\\" and i + 1 < n:
                    out.append(text[i + 1])
                    i += 2
                    continue
                i += 1
                if c == '"':
                    break
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def extract_function_body(text: str, fn_name: str) -> str:
    clean = strip_comments_preserving_strings(text)
    pattern = re.compile(
        rf"^(?:pub\s+)?fn\s+{re.escape(fn_name)}\s*\([^)]*\)\s*->\s*[^\{{\n]+\{{",
        re.MULTILINE,
    )
    match = pattern.search(clean)
    if not match:
        raise ValueError(f"could not find function `{fn_name}`")
    depth = 1
    pos = match.end()
    n = len(clean)
    while pos < n and depth > 0:
        ch = clean[pos]
        if ch == '"':
            pos += 1
            while pos < n:
                if clean[pos] == "\\":
                    pos += 2
                    continue
                if clean[pos] == '"':
                    pos += 1
                    break
                pos += 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        pos += 1
    if depth != 0:
        raise ValueError(f"unterminated function body for `{fn_name}`")
    return clean[match.end() : pos - 1]


def extract_dispatch_annotation_names(fn_name: str, fn_body: str, errors: list[str]) -> set[str]:
    """Extract all string-literal annotation names from a pure compiler dispatch table.

    Rejects helper-call indirection or unconditional `return true` bypasses.
    """
    names: set[str] = set()
    stripped_no_strings: list[str] = []
    i = 0
    n = len(fn_body)
    while i < n:
        ch = fn_body[i]
        if ch == '"':
            i += 1
            buf: list[str] = []
            while i < n:
                c = fn_body[i]
                if c == "\\" and i + 1 < n:
                    buf.append(fn_body[i + 1])
                    i += 2
                    continue
                if c == '"':
                    i += 1
                    break
                buf.append(c)
                i += 1
            literal = "".join(buf)
            if literal:
                names.add(literal)
            stripped_no_strings.append('""')
            continue
        stripped_no_strings.append(ch)
        i += 1

    code_only = "".join(stripped_no_strings)
    if re.search(r"\breturn\s+true\b", code_only):
        errors.append(
            f"`{fn_name}` contains unconditional `return true`, bypassing annotation whitelist inspection"
        )
    for call_match in re.finditer(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s*\(", code_only):
        callee = call_match.group(1)
        if callee not in ALLOWED_DISPATCH_CALLS and callee not in DISPATCH_KEYWORDS:
            errors.append(
                f"`{fn_name}` calls helper `{callee}(...)`, which could hide unwhitelisted built-in annotations"
            )
    return names


def extract_docs_core_primitives(annotations_md: str) -> list[str]:
    heading = re.search(r"^##\s+Core built-in primitives\b[^\n]*$", annotations_md, re.MULTILINE)
    if not heading:
        raise ValueError("missing `## Core built-in primitives` section in docs/annotations.md")
    rest = annotations_md[heading.end() :]
    next_heading = re.search(r"^##\s+", rest, re.MULTILINE)
    section = rest[: next_heading.start()] if next_heading else rest
    found: list[str] = []
    for raw_line in section.splitlines():
        line = raw_line.strip()
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if not cells:
            continue
        first_col = cells[0]
        # Skip header row ("Annotation") and markdown separator row ("---")
        if re.fullmatch(r"[:\-\s]+", first_col) or first_col.lower() == "annotation":
            continue
        for m in re.finditer(r"@([a-zA-Z_][a-zA-Z0-9_]*)", first_col):
            found.append(m.group(1))
    return found


def check_annotation_budget(root: Path) -> dict[str, object]:
    errors: list[str] = []

    categories = [
        ("core_builtin", CORE_BUILTIN_WHITELIST),
        ("sidecar_namespace", SIDECAR_NAMESPACE_WHITELIST),
        ("diagnostic_pragma", DIAGNOSTIC_PRAGMA_WHITELIST),
        ("backend_hint", BACKEND_HINT_WHITELIST),
        ("legacy_migrated", LEGACY_MIGRATED_WHITELIST),
    ]
    seen_all: dict[str, str] = {}
    for cat_name, members in categories:
        for item in sorted(members):
            if item in seen_all:
                errors.append(
                    f"internal whitelist overlap: `@{item}` appears in both {seen_all[item]} and {cat_name}"
                )
            seen_all[item] = cat_name

    if len(CORE_BUILTIN_WHITELIST) > PUBLIC_BUILTIN_BUDGET:
        errors.append(
            f"CORE_BUILTIN_WHITELIST has {len(CORE_BUILTIN_WHITELIST)} entries, "
            f"exceeding public built-in budget of {PUBLIC_BUILTIN_BUDGET}"
        )

    docs_path = root / "docs" / "annotations.md"
    hir_model_path = root / "compiler" / "kova_hir_model.kova"
    hir_resolve_path = root / "compiler" / "kova_hir_resolve_exports.kova"

    for required in (docs_path, hir_model_path, hir_resolve_path):
        if not required.is_file():
            errors.append(f"missing required source file: {required}")
            return {
                "passed": False,
                "budget": PUBLIC_BUILTIN_BUDGET,
                "errors": errors,
            }

    docs_core_list = extract_docs_core_primitives(docs_path.read_text(encoding="utf-8"))
    docs_core_set = set(docs_core_list)
    if len(docs_core_list) != len(docs_core_set):
        errors.append("docs/annotations.md lists duplicate core built-in primitives")
    if len(docs_core_set) > PUBLIC_BUILTIN_BUDGET:
        errors.append(
            f"docs/annotations.md documents {len(docs_core_set)} core built-in primitives, "
            f"exceeding budget <= {PUBLIC_BUILTIN_BUDGET}: {sorted(docs_core_set)}"
        )
    unknown_docs_core = sorted(docs_core_set - CORE_BUILTIN_WHITELIST)
    if unknown_docs_core:
        errors.append(
            "docs/annotations.md lists unwhitelisted core built-in primitive(s): "
            + ", ".join(f"@{name}" for name in unknown_docs_core)
        )

    hir_model_src = hir_model_path.read_text(encoding="utf-8")
    frontend_anns = extract_dispatch_annotation_names(
        "hir_is_frontend_only_annotation",
        extract_function_body(hir_model_src, "hir_is_frontend_only_annotation"),
        errors,
    )
    abi_anns = extract_dispatch_annotation_names(
        "hir_is_abi_annotation",
        extract_function_body(hir_model_src, "hir_is_abi_annotation"),
        errors,
    )

    hir_resolve_src = hir_resolve_path.read_text(encoding="utf-8")
    target_anns = extract_dispatch_annotation_names(
        "hir_builtin_annotation_targets",
        extract_function_body(hir_resolve_src, "hir_builtin_annotation_targets"),
        errors,
    )

    compiler_anns = frontend_anns | abi_anns | target_anns
    unapproved = sorted(compiler_anns - ALL_ALLOWED_COMPILER_ANNOTATIONS)
    if unapproved:
        errors.append(
            "unapproved built-in compiler annotation(s) found in compiler HIR tables "
            "(add a library `@annotation` + `@comptime_derive` per RFC-0024/0025 instead): "
            + ", ".join(f"@{name}" for name in unapproved)
        )

    revived_retired = sorted(compiler_anns & RETIRED_ANNOTATIONS)
    if revived_retired:
        errors.append(
            "retired annotation(s) re-entered compiler HIR tables: "
            + ", ".join(f"@{name}" for name in revived_retired)
        )

    missing_core_in_compiler = sorted(docs_core_set - compiler_anns)
    if missing_core_in_compiler:
        errors.append(
            "core built-in primitive(s) in docs/annotations.md are missing from compiler HIR tables: "
            + ", ".join(f"@{name}" for name in missing_core_in_compiler)
        )

    active_core_in_compiler = sorted(compiler_anns & CORE_BUILTIN_WHITELIST)
    if len(active_core_in_compiler) > PUBLIC_BUILTIN_BUDGET:
        errors.append(
            f"compiler implements {len(active_core_in_compiler)} core built-in annotations, "
            f"exceeding budget <= {PUBLIC_BUILTIN_BUDGET}"
        )

    return {
        "passed": len(errors) == 0,
        "budget": PUBLIC_BUILTIN_BUDGET,
        "public_core_count": len(docs_core_set),
        "public_core_primitives": sorted(docs_core_set),
        "compiler_counts": {
            "core_builtin": len(compiler_anns & CORE_BUILTIN_WHITELIST),
            "sidecar_namespace": len(compiler_anns & SIDECAR_NAMESPACE_WHITELIST),
            "diagnostic_pragma": len(compiler_anns & DIAGNOSTIC_PRAGMA_WHITELIST),
            "backend_hint": len(compiler_anns & BACKEND_HINT_WHITELIST),
            "legacy_migrated": len(compiler_anns & LEGACY_MIGRATED_WHITELIST),
            "total_recognized": len(compiler_anns),
        },
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Whitelist-check Kova public built-in compiler annotation budget (<= 15)."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root directory to inspect (defaults to this repo).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON summary.",
    )
    args = parser.parse_args(argv)

    result = check_annotation_budget(args.root.resolve())
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        if result["passed"]:
            counts = result["compiler_counts"]
            print(
                f"Annotation budget gate: PASS "
                f"(public core built-ins: {result['public_core_count']}/{result['budget']}; "
                f"sidecar={counts['sidecar_namespace']}, pragmas={counts['diagnostic_pragma']}, "
                f"backend_hints={counts['backend_hint']}, legacy_migrated={counts['legacy_migrated']})"
            )
        else:
            print("Annotation budget gate: FAIL", file=sys.stderr)
            for err in result["errors"]:
                print(f"  - {err}", file=sys.stderr)
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
