#!/usr/bin/env python3
"""Gate D: Deterministic static ratchet for compiler memory ownership hygiene.

Enforces Phase 1 + Phase 2 of the Compiler Memory Ownership & Anti-Leak RFC:
1. Zero `DomainBytes.try_with_capacity` call sites in `compiler/`.
2. Zero `DomainVec.*try_owned_with_capacity` / `try_clone_owned` call sites
   outside `compiler/storage/owned.kova`.
3. Zero `ArenaMgr.unbounded()` call sites in `compiler/` outside
   `compiler/storage/region.kova` (ratcheted from 24 down to 0 in Phase 2).
4. Zero public `pub fn destroy(...)` on `DomainVec`/`DomainMap`/`DomainSet`/
   `DomainBytes` in `compiler/storage/{vec,map,bytes}.kova` and zero
   `<domain_var>.destroy()` calls on `Domain*` locals in `compiler/`.
5. Raw `keel_rt_host_dir_close` / `keel_fs_os_destroy` calls:
   - Zero allowed in `compiler/driver_*.kova`.
   - Outside the host platform layer (`compiler/host_*.kova`,
     `compiler/runtime_abi.kova`), total call sites must not exceed the
     ratcheted baseline (20).
"""
from __future__ import annotations

import argparse
import bisect
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

REPO_ROOT = Path(__file__).resolve().parents[1]

DOMAIN_BYTES_TRY_WITH_CAP_RE = re.compile(r"\bDomainBytes\s*\.\s*try_with_capacity\s*\(")
DOMAIN_VEC_IDENT_RE = re.compile(r"\bDomainVec\b")
DOMAIN_VEC_TRY_OWNED_TAIL_RE = re.compile(r"\s*\.\s*try_owned_with_capacity\s*\(")
TRY_CLONE_OWNED_RE = re.compile(r"\btry_clone_owned\s*\(")
ARENA_UNBOUNDED_RE = re.compile(r"\bArenaMgr\s*\.\s*unbounded\s*\(")
RAW_HOST_CLOSE_RE = re.compile(r"\b(?:keel_rt_host_dir_close|keel_fs_os_destroy)\s*\(")
EXTERN_DECL_RE = re.compile(r"^\s*(?:pub\s+)?extern\s+\"C\"\s+fn\s+")
PUB_FN_DESTROY_RE = re.compile(r"\bpub\s+fn\s+destroy\s*\(")
FN_START_RE = re.compile(r"^\s*(?:pub\s+)?fn\s+[a-zA-Z_]\w*")
LET_DOMAIN_DECL_RE = re.compile(
    r"\blet\s+(?:mut\s+)?([a-zA-Z_]\w*)\s*(?::\s*([^=\n]+?))?\s*=\s*([^\n]+)"
)
DOMAIN_TYPE_PREFIX_RE = re.compile(r"^\s*(?:DomainVec|DomainMap|DomainSet|DomainBytes)\b")
DESTROY_CALL_RE = re.compile(r"\b([a-zA-Z_]\w*)\s*\.\s*destroy\s*\(\s*\)")

DOMAIN_VEC_OWNED_ALLOWLIST = frozenset(
    {
        "compiler/storage/owned.kova",
    }
)

ARENA_UNBOUNDED_ALLOWLIST = frozenset(
    {
        "compiler/storage/region.kova",
    }
)

DOMAIN_STORAGE_ARENA_FILES = frozenset(
    {
        "compiler/storage/vec.kova",
        "compiler/storage/map.kova",
        "compiler/storage/bytes.kova",
    }
)

HOST_PLATFORM_ALLOWLIST_PREFIXES = ("compiler/host_",)
HOST_PLATFORM_ALLOWLIST_EXACT = frozenset({"compiler/runtime_abi.kova"})

ARENA_UNBOUNDED_BASELINE = 0
RAW_HOST_CLOSE_NON_HOST_BASELINE = 20


@dataclass(frozen=True)
class Finding:
    rule: str
    rel_path: str
    line: int
    snippet: str


def strip_comments_and_strings_text(source: str) -> str:
    """Return source text with // comments, /* */ comments, and string literals blanked.

    Preserves all newlines and character offsets so matches map 1:1 to raw lines.
    """
    out: list[str] = []
    i = 0
    n = len(source)
    in_block_comment = False
    in_string = False
    in_char = False

    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""

        if in_block_comment:
            if ch == "*" and nxt == "/":
                out.append("  ")
                i += 2
                in_block_comment = False
            else:
                out.append("\n" if ch == "\n" else " ")
                i += 1
            continue

        if in_string:
            if ch == "\\" and i + 1 < n:
                out.append("  " if nxt != "\n" else " \n")
                i += 2
                continue
            if ch == '"':
                out.append('"')
                i += 1
                in_string = False
                continue
            out.append("\n" if ch == "\n" else " ")
            i += 1
            continue

        if in_char:
            if ch == "\\" and i + 1 < n:
                out.append("  " if nxt != "\n" else " \n")
                i += 2
                continue
            if ch == "'":
                out.append("'")
                i += 1
                in_char = False
                continue
            out.append("\n" if ch == "\n" else " ")
            i += 1
            continue

        if ch == "/" and nxt == "/":
            while i < n and source[i] != "\n":
                out.append(" ")
                i += 1
            continue

        if ch == "/" and nxt == "*":
            out.append("  ")
            i += 2
            in_block_comment = True
            continue

        if ch == '"':
            out.append('"')
            i += 1
            in_string = True
            continue

        if ch == "'":
            out.append("'")
            i += 1
            in_char = True
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def strip_comments_and_strings(source: str) -> list[str]:
    """Return source lines with // comments, /* */ comments, and string literals blanked."""
    return strip_comments_and_strings_text(source).splitlines()


def _line_starts(text: str) -> list[int]:
    starts = [0]
    pos = text.find("\n")
    while pos != -1:
        starts.append(pos + 1)
        pos = text.find("\n", pos + 1)
    return starts


def _line_no_for_offset(line_starts: list[int], offset: int) -> int:
    return bisect.bisect_right(line_starts, offset)


def _iter_domain_vec_owned_offsets(cleaned: str) -> Iterable[int]:
    """Yield start offsets of DomainVec[...].try_owned_with_capacity(...) and try_clone_owned(...).

    Handles arbitrarily nested balanced `[...]` generic arguments and multiline calls.
    """
    n = len(cleaned)
    for m in DOMAIN_VEC_IDENT_RE.finditer(cleaned):
        pos = m.end()
        while pos < n and cleaned[pos].isspace():
            pos += 1
        if pos < n and cleaned[pos] == "[":
            depth = 1
            pos += 1
            while pos < n and depth > 0:
                ch = cleaned[pos]
                if ch == "[":
                    depth += 1
                elif ch == "]":
                    depth -= 1
                pos += 1
            if depth != 0:
                continue
        if DOMAIN_VEC_TRY_OWNED_TAIL_RE.match(cleaned, pos):
            yield m.start()

    for m in TRY_CLONE_OWNED_RE.finditer(cleaned):
        yield m.start()


def _iter_domain_destroy_lines(cleaned_lines: list[str]) -> Iterable[int]:
    """Yield 1-based line numbers of `<domain_var>.destroy()` calls on Domain* locals."""
    domain_vars: set[str] = set()
    for idx, line in enumerate(cleaned_lines, 1):
        if FN_START_RE.match(line):
            domain_vars = set()
        m_let = LET_DOMAIN_DECL_RE.search(line)
        if m_let:
            var_name = m_let.group(1)
            ty = (m_let.group(2) or "").strip()
            rhs = m_let.group(3).strip()
            if DOMAIN_TYPE_PREFIX_RE.match(ty) or DOMAIN_TYPE_PREFIX_RE.match(rhs):
                domain_vars.add(var_name)
            else:
                domain_vars.discard(var_name)
        for dm in DESTROY_CALL_RE.finditer(line):
            if dm.group(1) in domain_vars:
                yield idx


def is_host_platform_file(rel_path: str) -> bool:
    if rel_path in HOST_PLATFORM_ALLOWLIST_EXACT:
        return True
    return any(rel_path.startswith(prefix) for prefix in HOST_PLATFORM_ALLOWLIST_PREFIXES)


def is_driver_file(rel_path: str) -> bool:
    return rel_path.startswith("compiler/driver_")


def scan_compiler_tree(
    compiler_dir: Path,
    *,
    repo_root: Path | None = None,
) -> dict[str, list[Finding]]:
    root = repo_root or compiler_dir.parent
    results: dict[str, list[Finding]] = {
        "domain_bytes_try_with_capacity": [],
        "domain_vec_owned_escape": [],
        "arena_unbounded": [],
        "domain_destroy": [],
        "raw_host_close_driver": [],
        "raw_host_close_non_host": [],
    }

    for path in sorted(compiler_dir.rglob("*.kova")):
        rel_path = path.relative_to(root).as_posix()
        raw_text = path.read_text(encoding="utf-8")
        raw_lines = raw_text.splitlines()
        cleaned_text = strip_comments_and_strings_text(raw_text)
        cleaned_lines = cleaned_text.splitlines()
        line_starts = _line_starts(cleaned_text)

        def _add(rule: str, offset: int) -> None:
            line_no = _line_no_for_offset(line_starts, offset)
            snippet = raw_lines[line_no - 1].strip() if 1 <= line_no <= len(raw_lines) else ""
            results[rule].append(Finding(rule, rel_path, line_no, snippet))

        for m in DOMAIN_BYTES_TRY_WITH_CAP_RE.finditer(cleaned_text):
            _add("domain_bytes_try_with_capacity", m.start())

        if rel_path not in DOMAIN_VEC_OWNED_ALLOWLIST:
            for offset in _iter_domain_vec_owned_offsets(cleaned_text):
                _add("domain_vec_owned_escape", offset)

        if rel_path not in ARENA_UNBOUNDED_ALLOWLIST:
            for m in ARENA_UNBOUNDED_RE.finditer(cleaned_text):
                _add("arena_unbounded", m.start())

        if rel_path in DOMAIN_STORAGE_ARENA_FILES:
            for m in PUB_FN_DESTROY_RE.finditer(cleaned_text):
                _add("domain_destroy", m.start())

        for line_no in _iter_domain_destroy_lines(cleaned_lines):
            snippet = raw_lines[line_no - 1].strip() if 1 <= line_no <= len(raw_lines) else ""
            results["domain_destroy"].append(Finding("domain_destroy", rel_path, line_no, snippet))

        if not is_host_platform_file(rel_path):
            for m in RAW_HOST_CLOSE_RE.finditer(cleaned_text):
                line_no = _line_no_for_offset(line_starts, m.start())
                raw_line = raw_lines[line_no - 1] if 1 <= line_no <= len(raw_lines) else ""
                if EXTERN_DECL_RE.match(raw_line):
                    continue
                snippet = raw_line.strip()
                results["raw_host_close_non_host"].append(
                    Finding("raw_host_close_non_host", rel_path, line_no, snippet)
                )
                if is_driver_file(rel_path):
                    results["raw_host_close_driver"].append(
                        Finding("raw_host_close_driver", rel_path, line_no, snippet)
                    )

    return results


def check_hygiene(
    compiler_dir: Path,
    *,
    repo_root: Path | None = None,
    arena_unbounded_ceiling: int = ARENA_UNBOUNDED_BASELINE,
    raw_host_close_ceiling: int = RAW_HOST_CLOSE_NON_HOST_BASELINE,
) -> tuple[bool, list[str], dict[str, list[Finding]]]:
    findings = scan_compiler_tree(compiler_dir, repo_root=repo_root)
    errors: list[str] = []

    if findings["domain_bytes_try_with_capacity"]:
        errors.append(
            f"Forbidden DomainBytes.try_with_capacity call sites found "
            f"({len(findings['domain_bytes_try_with_capacity'])} > 0):"
        )
        for item in findings["domain_bytes_try_with_capacity"]:
            errors.append(f"  {item.rel_path}:{item.line}: {item.snippet}")

    if findings["domain_vec_owned_escape"]:
        errors.append(
            f"Forbidden DomainVec owned escape-hatch call sites outside compiler/storage/owned.kova "
            f"({len(findings['domain_vec_owned_escape'])} > 0):"
        )
        for item in findings["domain_vec_owned_escape"]:
            errors.append(f"  {item.rel_path}:{item.line}: {item.snippet}")

    arena_count = len(findings["arena_unbounded"])
    if arena_count > arena_unbounded_ceiling:
        errors.append(
            f"ArenaMgr.unbounded() outside compiler/storage/region.kova ratchet exceeded "
            f"({arena_count} > {arena_unbounded_ceiling}):"
        )
        for item in findings["arena_unbounded"]:
            errors.append(f"  {item.rel_path}:{item.line}: {item.snippet}")

    if findings["domain_destroy"]:
        errors.append(
            f"Forbidden Domain*.destroy() definitions or call sites found "
            f"({len(findings['domain_destroy'])} > 0):"
        )
        for item in findings["domain_destroy"]:
            errors.append(f"  {item.rel_path}:{item.line}: {item.snippet}")

    if findings["raw_host_close_driver"]:
        errors.append(
            f"Forbidden raw keel_rt_host_dir_close/keel_fs_os_destroy calls in compiler/driver_*.kova "
            f"({len(findings['raw_host_close_driver'])} > 0; use HostDir/HostFile RAII):"
        )
        for item in findings["raw_host_close_driver"]:
            errors.append(f"  {item.rel_path}:{item.line}: {item.snippet}")

    non_host_close_count = len(findings["raw_host_close_non_host"])
    if non_host_close_count > raw_host_close_ceiling:
        errors.append(
            f"Raw keel_rt_host_dir_close/keel_fs_os_destroy ratchet outside host platform layer exceeded "
            f"({non_host_close_count} > {raw_host_close_ceiling}):"
        )
        for item in findings["raw_host_close_non_host"]:
            errors.append(f"  {item.rel_path}:{item.line}: {item.snippet}")

    return (len(errors) == 0), errors, findings


def parse_args(argv: Iterable[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--compiler-dir",
        type=Path,
        default=REPO_ROOT / "compiler",
        help="Path to compiler/ directory",
    )
    parser.add_argument(
        "--arena-unbounded-ceiling",
        type=int,
        default=ARENA_UNBOUNDED_BASELINE,
        help=(
            "Maximum allowed ArenaMgr.unbounded() call sites outside compiler/storage/region.kova "
            f"(default: {ARENA_UNBOUNDED_BASELINE})"
        ),
    )
    parser.add_argument(
        "--raw-host-close-ceiling",
        type=int,
        default=RAW_HOST_CLOSE_NON_HOST_BASELINE,
        help=(
            "Maximum allowed raw host close/destroy call sites outside host platform layer "
            f"(default: {RAW_HOST_CLOSE_NON_HOST_BASELINE})"
        ),
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Iterable[str] | None = None) -> int:
    args = parse_args(argv)
    ok, errors, findings = check_hygiene(
        args.compiler_dir.resolve(),
        repo_root=args.compiler_dir.resolve().parent,
        arena_unbounded_ceiling=args.arena_unbounded_ceiling,
        raw_host_close_ceiling=args.raw_host_close_ceiling,
    )
    print(
        "compiler memory hygiene: "
        f"DomainBytes.try_with_capacity={len(findings['domain_bytes_try_with_capacity'])}/0, "
        f"DomainVec_owned_escape={len(findings['domain_vec_owned_escape'])}/0, "
        f"ArenaMgr.unbounded={len(findings['arena_unbounded'])}/{args.arena_unbounded_ceiling}, "
        f"Domain_destroy={len(findings['domain_destroy'])}/0, "
        f"driver_raw_host_close={len(findings['raw_host_close_driver'])}/0, "
        f"non_host_raw_host_close={len(findings['raw_host_close_non_host'])}/{args.raw_host_close_ceiling}"
    )
    if not ok:
        for line in errors:
            print(line, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
