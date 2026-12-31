#!/usr/bin/env python3
"""Semantic annotation registry and compatibility check (RFC-0024, Genesis R4).

Pure semantic registry review over:
1. Public core built-in primitives documented in `docs/annotations.md`.
2. Compiler-recognized built-in annotations in `compiler/kova_hir_model.kova`
   (`hir_is_frontend_only_annotation`, `hir_is_abi_annotation`) and
   `compiler/kova_hir_resolve_exports.kova` (`hir_builtin_annotation_targets`).

Per Genesis R4, there is NO arbitrary numeric ceiling (no fixed count cap) and
this script performs ONLY semantic annotation registry verification (never
source-size counting). Instead, every built-in compiler annotation must be
explicitly classified in the curated semantic annotation registry so additions
go through deliberate semantic & compatibility review, retired annotations
cannot silently return, and `docs/annotations.md` stays synchronized with the
compiler HIR tables.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys


# Curated semantic annotation registry (RFC-0024 / RFC-0025 / RFC-0026 / RFC-0028).
# No numeric hard cap: legitimate new built-in primitives may be added here with
# explicit semantic classification and documentation in `docs/annotations.md`.
CORE_BUILTIN_REGISTRY: frozenset[str] = frozenset({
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
SIDECAR_NAMESPACE_REGISTRY: frozenset[str] = frozenset({
    "assumes",
    "budget",
    "closed",
    "contract",
    "decreases",
    "ensures",
    "ghost",
    "invariant",
    "loop_invariant",
    "manager_exit_lemma",
    "mut_global",
    "no_io",
    "no_panic",
    "obs_probe",
    "observes",
    "open",
    "pure_api",
    "requires",
    "should_panic",
    "state_machine",
    "trusted_premise",
})

# Diagnostic, documentation, and tooling pragmas.
DIAGNOSTIC_PRAGMA_REGISTRY: frozenset[str] = frozenset({
    "allow",
    "bench",
    "deny",
    "deprecated",
    "comptime_check",
    "should_panic",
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
BACKEND_HINT_REGISTRY: frozenset[str] = frozenset({
    "align",
    "c_layout",
    "cold",
    "hot",
    "inline",
    "multiversion",
    "no_mangle",
    "no_pgo",
    "no_sanitize",
    "packed",
    "sync_lock_guard",
    "thread_local",
    "tls",
})

# Transitional legacy shims / library-migrated schemas (RFC-0025 / RFC-0026).
LEGACY_MIGRATED_REGISTRY: frozenset[str] = frozenset({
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

ALLOWED_DISPATCH_CALLS: frozenset[str] = frozenset({"str_eq"})
DISPATCH_KEYWORDS: frozenset[str] = frozenset({"if", "else", "return", "match", "while", "for"})


def default_registry() -> dict[str, frozenset[str]]:
    return {
        "core_builtin": CORE_BUILTIN_REGISTRY,
        "sidecar_namespace": SIDECAR_NAMESPACE_REGISTRY,
        "diagnostic_pragma": DIAGNOSTIC_PRAGMA_REGISTRY,
        "backend_hint": BACKEND_HINT_REGISTRY,
        "legacy_migrated": LEGACY_MIGRATED_REGISTRY,
        "retired": RETIRED_ANNOTATIONS,
    }


def load_registry(registry_path: Path | None) -> dict[str, frozenset[str]]:
    reg = default_registry()
    if registry_path is None:
        return reg
    raw = json.loads(registry_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("registry JSON must be an object")
    updated = dict(reg)
    for key in ("core_builtin", "sidecar_namespace", "diagnostic_pragma", "backend_hint", "legacy_migrated", "retired"):
        if key in raw:
            updated[key] = frozenset(raw[key])
        extra_key = f"extra_{key}"
        if extra_key in raw:
            updated[key] = updated[key] | frozenset(raw[extra_key])
    return updated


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
            f"`{fn_name}` contains unconditional `return true`, bypassing semantic annotation registry inspection"
        )
    for call_match in re.finditer(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s*\(", code_only):
        callee = call_match.group(1)
        if callee not in ALLOWED_DISPATCH_CALLS and callee not in DISPATCH_KEYWORDS:
            errors.append(
                f"`{fn_name}` calls helper `{callee}(...)`, which could hide unregistered built-in annotations"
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
        if re.fullmatch(r"[:\-\s]+", first_col) or first_col.lower() == "annotation":
            continue
        for m in re.finditer(r"@([a-zA-Z_][a-zA-Z0-9_]*)", first_col):
            found.append(m.group(1))
    return found


def check_annotation_registry(
    root: Path,
    registry: dict[str, frozenset[str]] | None = None,
) -> dict[str, object]:
    reg = default_registry() if registry is None else registry
    errors: list[str] = []

    categories = [
        ("core_builtin", reg["core_builtin"]),
        ("sidecar_namespace", reg["sidecar_namespace"]),
        ("diagnostic_pragma", reg["diagnostic_pragma"]),
        ("backend_hint", reg["backend_hint"]),
        ("legacy_migrated", reg["legacy_migrated"]),
    ]
    seen_all: dict[str, str] = {}
    for cat_name, members in categories:
        for item in sorted(members):
            if item in seen_all:
                errors.append(
                    f"internal registry overlap: `@{item}` appears in both {seen_all[item]} and {cat_name}"
                )
            seen_all[item] = cat_name

    all_registered = (
        reg["core_builtin"]
        | reg["sidecar_namespace"]
        | reg["diagnostic_pragma"]
        | reg["backend_hint"]
        | reg["legacy_migrated"]
    )
    retired = reg["retired"]

    docs_path = root / "docs" / "annotations.md"
    hir_model_path = root / "compiler" / "kova_hir_model.kova"
    hir_resolve_path = root / "compiler" / "kova_hir_resolve_exports.kova"

    for required in (docs_path, hir_model_path, hir_resolve_path):
        if not required.is_file():
            errors.append(f"missing required source file: {required}")
            return {
                "passed": False,
                "mode": "semantic_registry",
                "numeric_cap": None,
                "errors": errors,
            }

    docs_core_list = extract_docs_core_primitives(docs_path.read_text(encoding="utf-8"))
    docs_core_set = set(docs_core_list)
    if len(docs_core_list) != len(docs_core_set):
        errors.append("docs/annotations.md lists duplicate core built-in primitives")

    unregistered_docs_core = sorted(docs_core_set - reg["core_builtin"])
    if unregistered_docs_core:
        errors.append(
            "docs/annotations.md lists unregistered core built-in primitive(s) "
            "(declare them in the curated semantic annotation registry with review): "
            + ", ".join(f"@{name}" for name in unregistered_docs_core)
        )

    undocumented_core = sorted(reg["core_builtin"] - docs_core_set)
    if undocumented_core:
        errors.append(
            "core built-in registry primitive(s) missing from docs/annotations.md: "
            + ", ".join(f"@{name}" for name in undocumented_core)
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
    unregistered = sorted(compiler_anns - all_registered)
    if unregistered:
        errors.append(
            "unregistered built-in compiler annotation(s) found in compiler HIR tables "
            "(either declare as a library `@annotation` + `@comptime_derive` or register "
            "explicitly in the curated semantic annotation registry for review): "
            + ", ".join(f"@{name}" for name in unregistered)
        )

    revived_retired = sorted(compiler_anns & retired)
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

    return {
        "passed": len(errors) == 0,
        "mode": "semantic_registry",
        "numeric_cap": None,
        "public_core_count": len(docs_core_set),
        "public_core_primitives": sorted(docs_core_set),
        "compiler_counts": {
            "core_builtin": len(compiler_anns & reg["core_builtin"]),
            "sidecar_namespace": len(compiler_anns & reg["sidecar_namespace"]),
            "diagnostic_pragma": len(compiler_anns & reg["diagnostic_pragma"]),
            "backend_hint": len(compiler_anns & reg["backend_hint"]),
            "legacy_migrated": len(compiler_anns & reg["legacy_migrated"]),
            "total_recognized": len(compiler_anns),
        },
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Semantic annotation registry and compatibility check (no numeric hard cap)."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root directory to inspect (defaults to this repo).",
    )
    parser.add_argument(
        "--registry",
        type=Path,
        default=None,
        help="Optional JSON registry override/extension for testing or review.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON summary.",
    )
    args = parser.parse_args(argv)

    reg = load_registry(args.registry)
    result = check_annotation_registry(args.root.resolve(), reg)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        if result["passed"]:
            counts = result["compiler_counts"]
            print(
                f"Semantic annotation registry check: PASS "
                f"(core_builtin={result['public_core_count']}, "
                f"sidecar={counts['sidecar_namespace']}, pragmas={counts['diagnostic_pragma']}, "
                f"backend_hints={counts['backend_hint']}, legacy_migrated={counts['legacy_migrated']}, "
                f"numeric_cap=none)"
            )
        else:
            print("Semantic annotation registry check: FAIL", file=sys.stderr)
            for err in result["errors"]:
                print(f"  - {err}", file=sys.stderr)
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
