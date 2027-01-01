#!/usr/bin/env python3
# verify_cmd: python3 -B scripts/audit_isa_boundaries.py && git diff --check
"""Audit `packages/kova_isa/` three-layer boundaries (L1 / L2 / L3).

Enforces:
  1. `cmake/KovaIsaBootstrapSources.cmake` contains EXACTLY ONE `set(KOVA_ISA_L1_SOURCES ...)`
     matching the closed 7-file L1 allowlist, ZERO `list(APPEND/INSERT/...)` mutations,
     and ZERO unrecognized `.kova` filename references.
  2. Every L1 module has:
       - ZERO `Vec` / heap allocation (`Vec[`, `try_with_capacity`, `malloc`, `free`, `DomainBytes`, `DomainVec`)
       - ZERO `extern` declarations
       - ZERO `import` statements
       - ZERO `stage1.*` / `rt.atomic` / `exec_mem` / `linker` references
       - ZERO references to ANY exported top-level symbol defined exclusively in L2 or L3
         (catches transitive same-package leakage even without `import`!)
  3. Encoding-only L2 modules (`core.kova`, `aarch64.kova`, `x86_64.kova`, `metadata.kova`, `isa.kova`)
     NEVER pull `exec_mem` or `linker` symbols or OS executable-memory calls.
  4. `packages/kova_isa/` has zero monorepo-relative imports (`stage1.*`, `compiler.*`, `../`).
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parents[1]
ISA_REL = Path("packages/kova_isa/x/isa")
ALLOWLIST_REL = Path("cmake/KovaIsaBootstrapSources.cmake")

L1_FILES = (
    "types.kova",
    "aarch64_types.kova",
    "x86_64_types.kova",
    "aarch64_enc.kova",
    "x86_64_enc.kova",
    "fixup.kova",
    "metadata_types.kova",
)

L2_FILES = (
    "isa.kova",
    "core.kova",
    "metadata.kova",
    "aarch64.kova",
    "x86_64.kova",
)

L3_FILES = (
    "exec_mem.kova",
    "linker.kova",
)

FORBIDDEN_L1_PATTERNS = (
    (re.compile(r"\bVec\s*\["), "heap-allocating Vec in L1"),
    (re.compile(r"\bVec\b"), "Vec reference in L1"),
    (re.compile(r"\bDomainBytes\b|\bDomainVec\b"), "compiler storage type in L1"),
    (re.compile(r"\btry_with_capacity\b|\bwith_capacity\b"), "capacity allocation in L1"),
    (re.compile(r"\bmalloc\s*\(|\bfree\s*\("), "raw heap allocation in L1"),
    (re.compile(r'^\s*extern\b', re.M), "extern declaration in L1"),
    (re.compile(r"^\s*import\b", re.M), "import statement in L1 (must be self-contained)"),
    (re.compile(r"\bstage1\b"), "stage1 reference in L1"),
    (re.compile(r"\brt\.atomic\b"), "rt.atomic reference in L1"),
    (re.compile(r"\bexec_mem\b|\bExecArena\b|\bExecSlab\b|\bExecEntry\b"), "exec_mem reference in L1"),
    (re.compile(r"\bRelocLinker\b|\bPublishedCodeLease\b|\bExecImage\b"), "linker reference in L1"),
)

FORBIDDEN_L2_EXEC_PATTERNS = (
    (re.compile(r"\bexec_mem\b|\bExecArena\b|\bExecSlab\b|\bExecEntry\b"), "encoding-only L2 pulls exec_mem"),
    (re.compile(r"\bRelocLinker\b|\bPublishedCodeLease\b|\bExecImage\b"), "encoding-only L2 pulls linker"),
    (re.compile(r"\bmmap\s*\(|\bmprotect\s*\(|\bpthread_jit_write_protect_np\b"), "OS exec-memory call in L2"),
)

FORBIDDEN_STANDALONE_PATTERNS = (
    (re.compile(r"^\s*import\s+stage1\b", re.M), "monorepo stage1 import in packages/kova_isa"),
    (re.compile(r"^\s*import\s+compiler\b", re.M), "monorepo compiler import in packages/kova_isa"),
    (re.compile(r"\.\./\.\./compiler"), "relative monorepo path in packages/kova_isa"),
)

TOP_LEVEL_PUB_RE = re.compile(
    r"^(?:pub\s+)(?:struct|enum|trait|fn|const)\s+([A-Za-z_][A-Za-z0-9_]*)\b",
    re.M,
)

CMAKE_SET_RE = re.compile(r"\bset\s*\(\s*KOVA_ISA_L1_SOURCES\b(.*?)\)", re.S | re.I)
CMAKE_LIST_MUT_RE = re.compile(
    r"\blist\s*\(\s*(?:APPEND|PREPEND|INSERT|REMOVE_ITEM|REMOVE_AT|REMOVE_DUPLICATES|TRANSFORM|SET)\s+KOVA_ISA_L1_SOURCES\b",
    re.I,
)
CMAKE_KOVA_REF_RE = re.compile(r"([A-Za-z0-9_.-]+\.kova)\b")


def strip_comments(text: str) -> str:
    """Strip // line comments and /* */ block comments while preserving line numbers."""
    out = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                if text[i] == "\n":
                    out.append("\n")
                i += 1
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def strip_cmake_comments(text: str) -> str:
    lines = []
    for line in text.splitlines():
        idx = line.find("#")
        lines.append(line[:idx] if idx >= 0 else line)
    return "\n".join(lines)


def extract_top_level_pub_symbols(code: str) -> set[str]:
    return set(TOP_LEVEL_PUB_RE.findall(code))


def audit_cmake_allowlist(allowlist_path: Path) -> list[dict]:
    violations: list[dict] = []
    raw = strip_cmake_comments(allowlist_path.read_text(encoding="utf-8"))
    matches = list(CMAKE_SET_RE.finditer(raw))
    if len(matches) != 1:
        violations.append({
            "kind": "allowlist_mismatch",
            "file": str(ALLOWLIST_REL),
            "detail": f"expected exactly 1 set(KOVA_ISA_L1_SOURCES ...), found {len(matches)}",
        })
        return violations
    if CMAKE_LIST_MUT_RE.search(raw):
        violations.append({
            "kind": "allowlist_mutation",
            "file": str(ALLOWLIST_REL),
            "detail": "forbidden list(...) mutation on KOVA_ISA_L1_SOURCES",
        })
    body = matches[0].group(1)
    # Tokenize ALL whitespace-separated arguments inside set(KOVA_ISA_L1_SOURCES ...).
    # Reject ANY unquoted token, variable expansion outside `${KOVA_ISA_L1_DIR}/<file>`,
    # or generator expression `$<...>`.
    expected_args = [f'"${{KOVA_ISA_L1_DIR}}/{name}"' for name in L1_FILES]
    tokens = body.split()
    for tok in tokens:
        if "$<" in tok:
            violations.append({
                "kind": "allowlist_genex",
                "file": str(ALLOWLIST_REL),
                "detail": f"forbidden generator expression in KOVA_ISA_L1_SOURCES: {tok!r}",
            })
        elif not (len(tok) >= 2 and tok[0] == '"' and tok[-1] == '"'):
            violations.append({
                "kind": "allowlist_unquoted_arg",
                "file": str(ALLOWLIST_REL),
                "detail": f"forbidden unquoted argument in KOVA_ISA_L1_SOURCES: {tok!r}",
            })
        elif tok not in expected_args:
            violations.append({
                "kind": "allowlist_unexpected_arg",
                "file": str(ALLOWLIST_REL),
                "detail": f"unexpected argument in KOVA_ISA_L1_SOURCES: {tok!r}",
            })
    if tokens != expected_args:
        violations.append({
            "kind": "allowlist_mismatch",
            "file": str(ALLOWLIST_REL),
            "detail": f"expected exact args {expected_args}, got {tokens}",
        })
    allowed_names = set(L1_FILES)
    for ref in CMAKE_KOVA_REF_RE.findall(raw):
        if ref not in allowed_names:
            violations.append({
                "kind": "allowlist_unexpected_file",
                "file": str(ALLOWLIST_REL),
                "detail": f"unexpected .kova reference in L1 allowlist: {ref!r}",
            })
    return violations


def audit(root: Path) -> dict:
    violations: list[dict] = []
    isa_dir = root / ISA_REL
    allowlist_path = root / ALLOWLIST_REL

    if not isa_dir.is_dir():
        violations.append({"kind": "missing_dir", "file": str(ISA_REL), "detail": "missing packages/kova_isa/x/isa"})
        return {"ok": False, "l1_count": 0, "l2_count": 0, "l3_count": 0, "violations": violations}

    # 1. Verify exact closed allowlist in cmake/KovaIsaBootstrapSources.cmake.
    if not allowlist_path.is_file():
        violations.append({"kind": "missing_allowlist", "file": str(ALLOWLIST_REL), "detail": "missing CMake L1 allowlist"})
    else:
        violations.extend(audit_cmake_allowlist(allowlist_path))

    # 2. Verify no unexpected files silently land in x/isa/.
    present = sorted(p.name for p in isa_dir.glob("*.kova"))
    known = set(L1_FILES) | set(L2_FILES) | set(L3_FILES)
    for name in present:
        if name not in known:
            violations.append({
                "kind": "unclassified_module",
                "file": str(ISA_REL / name),
                "detail": f"{name} is not classified into L1/L2/L3",
            })

    # Collect stripped code and exported symbols per layer for transitive same-package checking.
    l1_code: dict[str, str] = {}
    l1_syms: set[str] = set()
    for name in L1_FILES:
        path = isa_dir / name
        if path.is_file():
            code = strip_comments(path.read_text(encoding="utf-8"))
            l1_code[name] = code
            l1_syms |= extract_top_level_pub_symbols(code)

    upper_sym_owners: dict[str, str] = {}
    for name in L2_FILES + L3_FILES:
        path = isa_dir / name
        if path.is_file():
            code = strip_comments(path.read_text(encoding="utf-8"))
            for sym in extract_top_level_pub_symbols(code):
                if sym not in l1_syms:
                    upper_sym_owners.setdefault(sym, name)

    # 3. Audit L1 strict zero-allocation, zero-exec_mem, zero-import, zero-L2/L3-symbol rules.
    for name in L1_FILES:
        path = isa_dir / name
        if not path.is_file():
            violations.append({"kind": "missing_l1", "file": str(ISA_REL / name), "detail": "missing L1 module"})
            continue
        code = l1_code[name]
        for pat, reason in FORBIDDEN_L1_PATTERNS:
            m = pat.search(code)
            if m:
                line = code.count("\n", 0, m.start()) + 1
                violations.append({
                    "kind": "l1_violation",
                    "file": str(ISA_REL / name),
                    "line": line,
                    "detail": f"{reason}: {m.group(0).strip()!r}",
                })
        # Check for any same-package reference to an L2/L3-only exported symbol.
        for sym, owner in sorted(upper_sym_owners.items()):
            pat = re.compile(rf"\b{re.escape(sym)}\b")
            m = pat.search(code)
            if m:
                line = code.count("\n", 0, m.start()) + 1
                violations.append({
                    "kind": "l1_upper_symbol",
                    "file": str(ISA_REL / name),
                    "line": line,
                    "detail": f"L1 references L2/L3 symbol {sym!r} defined in {owner}",
                })

    # 4. Audit L2 encoding-only modules never pull exec_mem / linker.
    for name in L2_FILES:
        path = isa_dir / name
        if not path.is_file():
            violations.append({"kind": "missing_l2", "file": str(ISA_REL / name), "detail": "missing L2 module"})
            continue
        code = strip_comments(path.read_text(encoding="utf-8"))
        for pat, reason in FORBIDDEN_L2_EXEC_PATTERNS:
            m = pat.search(code)
            if m:
                line = code.count("\n", 0, m.start()) + 1
                violations.append({
                    "kind": "l2_violation",
                    "file": str(ISA_REL / name),
                    "line": line,
                    "detail": f"{reason}: {m.group(0).strip()!r}",
                })

    # 5. Audit entire packages/kova_isa/ tree has zero monorepo dependencies.
    pkg_root = root / "packages/kova_isa"
    for path in sorted(pkg_root.rglob("*.kova")):
        code = strip_comments(path.read_text(encoding="utf-8"))
        for pat, reason in FORBIDDEN_STANDALONE_PATTERNS:
            m = pat.search(code)
            if m:
                line = code.count("\n", 0, m.start()) + 1
                violations.append({
                    "kind": "standalone_violation",
                    "file": path.relative_to(root).as_posix(),
                    "line": line,
                    "detail": f"{reason}: {m.group(0).strip()!r}",
                })

    return {
        "ok": len(violations) == 0,
        "l1_count": len(L1_FILES),
        "l2_count": len(L2_FILES),
        "l3_count": len(L3_FILES),
        "violations": violations,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    report = audit(args.root.resolve())
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        status = "PASS" if report["ok"] else "FAIL"
        print(
            f"ISA boundary audit: {status} "
            f"(L1={report['l1_count']}, L2={report['l2_count']}, L3={report['l3_count']}, "
            f"violations={len(report['violations'])})"
        )
        for v in report["violations"]:
            loc = f"{v['file']}:{v['line']}" if "line" in v else v["file"]
            print(f"  [{v['kind']}] {loc}: {v['detail']}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
