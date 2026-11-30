"""Metered P0 12-primitive Keel Agent REPL engine backed by Stage-1 keelc."""

from __future__ import annotations

import ast
from dataclasses import dataclass
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any


TIER0_OVERVIEW = """Available facades on `k`:
  k.info(...targets) -> string              Progressive .d.ts disclosure (facades, methods, types)
  k.vars() -> string[]                      Persisted session variable names
  k.clear(name?) -> void                    Clear one or all session variables
  k.sym.outline(scope?, opts?) -> list      Signatures + Stage-1 inferred effects & context touches
  k.sym.slice(symbol, hops?) -> dict        1-hop cross-package self-contained context slice
  k.hir.refs(target, opts?) -> list         MVS-classified refs: read | mutate | construct | wildcard_match
  k.hir.impls(traitOrType) -> list          Trait <-> concrete impl bindings across packages
  k.tx.begin(label?) -> OverlayTx           Isolated in-memory SourceOverlay transaction (.patch/.replace/.check/.commit)
  k.refactor.rename(tx, target, newName)    Workspace-wide semantic rename staged into OverlayTx
  k.verify.testAffected(symbols?) -> dict   HIR reverse-closure selective `keelc test` runner"""

ASSIGN_OP_RE = re.compile(r"^\s*(?:[+\-*/%&|^]|<<|>>)?=(?!=)")
TEST_DECL_RE = re.compile(r'^(?:@[A-Za-z0-9_.]+\s+)*test\s+"([^"]+)"')
IMPORT_LINE_RE = re.compile(r"^\s*import\s+([A-Za-z_][A-Za-z0-9_.]*)")
PACKAGE_LINE_RE = re.compile(r"^\s*package\s+([A-Za-z_][A-Za-z0-9_.]*)")
SAFE_BUILTINS = {
    "abs": abs,
    "all": all,
    "any": any,
    "bool": bool,
    "dict": dict,
    "enumerate": enumerate,
    "filter": filter,
    "int": int,
    "len": len,
    "list": list,
    "map": map,
    "max": max,
    "min": min,
    "range": range,
    "reversed": reversed,
    "round": round,
    "set": set,
    "sorted": sorted,
    "str": str,
    "sum": sum,
    "tuple": tuple,
    "zip": zip,
}
FORBIDDEN_AST_NODES = (
    ast.Import,
    ast.ImportFrom,
    ast.Global,
    ast.Nonlocal,
    ast.Try,
    ast.With,
    ast.AsyncWith,
    ast.AsyncFor,
    ast.AsyncFunctionDef,
    ast.ClassDef,
    ast.Delete,
    ast.Raise,
)


class ReplSandboxError(RuntimeError):
    """Raised when REPL code violates sandbox rules or exhausts fuel."""


class ReplTransactionError(RuntimeError):
    """Raised when an OverlayTx operation fails validation or compile gates."""


@dataclass(frozen=True)
class TestBlockInfo:
    name: str
    file: str
    start_line: int
    end_line: int
    start_offset: int
    end_offset: int
    source: str


@dataclass
class ReplTelemetry:
    compiler_invocations: int = 0
    compiler_wall_ms: float = 0.0
    cells_executed: int = 0
    fuel_consumed: int = 0
    broken_disk_states: int = 0


def ensure_exec_tmpdir(preferred_parent: Path | None = None) -> Path:
    """Return an executable temporary root even when /tmp is mounted noexec."""
    candidates: list[Path] = []
    if preferred_parent is not None:
        candidates.append(preferred_parent / ".keel-exec-tmp")
    candidates.append(Path(tempfile.gettempdir()) / f"keel-b14-exec-{os.getuid()}")
    candidates.append(Path.home() / ".cache" / "keel-b14-exec")

    for cand in candidates:
        try:
            cand.mkdir(parents=True, exist_ok=True)
            probe = cand / ".exec_probe.sh"
            probe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            probe.chmod(0o755)
            completed = subprocess.run([str(probe)], capture_output=True, timeout=5)
            probe.unlink(missing_ok=True)
            if completed.returncode == 0:
                return cand
        except OSError:
            continue
    fallback = Path.home() / ".cache" / "keel-b14-exec"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def _line_offsets(content: str) -> list[int]:
    offsets = [0]
    for idx, ch in enumerate(content):
        if ch == "\n":
            offsets.append(idx + 1)
    return offsets


def _find_matching_brace(content: str, start: int) -> int:
    depth = 0
    in_str = False
    escape = False
    in_line_comment = False
    i = start
    n = len(content)
    while i < n:
        ch = content[i]
        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == "/" and i + 1 < n and content[i + 1] == "/":
            in_line_comment = True
            i += 2
            continue
        if ch == '"':
            in_str = True
            i += 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


def _declaration_bounds(content: str, line: int, end_line: int) -> tuple[int, int]:
    offsets = _line_offsets(content)
    start_idx = max(0, min(line - 1, len(offsets) - 1))
    while start_idx > 0:
        prev_start = offsets[start_idx - 1]
        prev_end = offsets[start_idx] if start_idx < len(offsets) else len(content)
        prev_text = content[prev_start:prev_end].strip()
        if prev_text.startswith("@"):
            start_idx -= 1
        else:
            break
    start_offset = offsets[start_idx]
    brace_pos = content.find("{", offsets[max(0, min(line - 1, len(offsets) - 1))])
    end_line_offset = offsets[end_line] if end_line < len(offsets) else len(content)
    if brace_pos != -1 and brace_pos < end_line_offset:
        close_offset = _find_matching_brace(content, brace_pos)
        return start_offset, max(close_offset, end_line_offset)
    return start_offset, end_line_offset


def _scan_test_blocks(rel_file: str, content: str) -> list[TestBlockInfo]:
    offsets = _line_offsets(content)
    lines = content.splitlines()
    blocks: list[TestBlockInfo] = []
    idx = 0
    while idx < len(lines):
        match = TEST_DECL_RE.match(lines[idx].strip())
        if not match:
            idx += 1
            continue
        start_line = idx + 1
        start_offset = offsets[idx]
        brace = content.find("{", start_offset)
        if brace == -1:
            idx += 1
            continue
        end_offset = _find_matching_brace(content, brace)
        end_line = content[:end_offset].count("\n") + 1
        blocks.append(
            TestBlockInfo(
                name=match.group(1),
                file=rel_file,
                start_line=start_line,
                end_line=end_line,
                start_offset=start_offset,
                end_offset=end_offset,
                source=content[start_offset:end_offset].rstrip(),
            )
        )
        idx = max(idx + 1, end_line)
    return blocks


def _has_wildcard_arm(match_block: str) -> bool:
    brace = match_block.find("{")
    if brace == -1:
        return False
    inner = match_block[brace + 1 : -1] if match_block.endswith("}") else match_block[brace + 1 :]
    depth = 0
    token_buf: list[str] = []
    i = 0
    while i < len(inner):
        ch = inner[i]
        if ch in "{([":
            depth += 1
            token_buf.clear()
        elif ch in "})]":
            depth = max(0, depth - 1)
            token_buf.clear()
        elif depth == 0:
            if ch == "=" and i + 1 < len(inner) and inner[i + 1] == ">":
                arm_pat = "".join(token_buf).strip()
                parts = [p.strip() for p in arm_pat.split("|")]
                if "_" in parts:
                    return True
                token_buf.clear()
                i += 2
                continue
            elif ch in ",;\n":
                token_buf.clear()
            else:
                token_buf.append(ch)
        i += 1
    return False


class SemanticIndex:
    """In-memory workspace semantic index built from Stage-1 `--emit-sema-json`."""

    def __init__(
        self,
        workspace: Path,
        entry_rel: str,
        files_content: dict[str, str],
        sema_payload: dict[str, Any],
    ) -> None:
        self.workspace = workspace
        self.entry_rel = entry_rel
        self.files_content = dict(files_content)
        self.sema = sema_payload
        digest = hashlib.sha256()
        for rel in sorted(files_content):
            digest.update(rel.encode("utf-8"))
            digest.update(b"\0")
            digest.update(files_content[rel].encode("utf-8"))
            digest.update(b"\0")
        self.snapshot_id = digest.hexdigest()[:16]

        self.packages_by_file: dict[str, str] = {}
        self.imports_by_file: dict[str, list[str]] = {}
        self.tests_by_file: dict[str, list[TestBlockInfo]] = {}
        self.tests_by_name: dict[str, TestBlockInfo] = {}
        for rel, text in self.files_content.items():
            pkg = ""
            imps: list[str] = []
            for line in text.splitlines():
                if not pkg:
                    pm = PACKAGE_LINE_RE.match(line)
                    if pm:
                        pkg = pm.group(1)
                im = IMPORT_LINE_RE.match(line)
                if im:
                    imps.append(im.group(1))
            self.packages_by_file[rel] = pkg
            self.imports_by_file[rel] = imps
            blocks = _scan_test_blocks(rel, text)
            self.tests_by_file[rel] = blocks
            for tb in blocks:
                self.tests_by_name[tb.name] = tb
                self.tests_by_name[f'test:"{tb.name}"'] = tb

        self.user_symbols: list[dict[str, Any]] = []
        self.top_symbols: list[dict[str, Any]] = []
        self.by_qualified: dict[str, dict[str, Any]] = {}
        for sym in sema_payload.get("symbols", []):
            norm_file = self._normalize_file(sym.get("file", ""))
            if not norm_file or norm_file not in self.files_content:
                continue
            enriched = dict(sym)
            enriched["file"] = norm_file
            self.user_symbols.append(enriched)
            if enriched["kind"] in ("fn", "struct", "enum", "trait", "impl", "const", "type"):
                self.top_symbols.append(enriched)
                self.by_qualified[enriched["qualified_name"]] = enriched

        self.effects_by_fn: dict[str, dict[str, Any]] = {
            item["function"]: item for item in sema_payload.get("inferred_effects", [])
        }
        self.direct_calls: dict[str, set[str]] = {}
        self.reverse_calls: dict[str, set[str]] = {}
        for edge in sema_payload.get("call_graph", []):
            caller = edge.get("caller", "")
            callee = edge.get("callee", "")
            if not caller or not callee or caller.endswith(".$mut") or caller.startswith("$"):
                continue
            self.direct_calls.setdefault(caller, set()).add(callee)
            self.reverse_calls.setdefault(callee, set()).add(caller)

        self.context_reads_by_fn: dict[str, set[str]] = {}
        self.context_binds_by_fn: dict[str, set[str]] = {}
        for use in sema_payload.get("context_uses", []):
            fn_name = use.get("function", "")
            slot = use.get("slot", "")
            if not fn_name or fn_name.endswith(".$mut"):
                continue
            if use.get("operation") == "read":
                self.context_reads_by_fn.setdefault(fn_name, set()).add(slot)
            elif use.get("operation") == "bind":
                self.context_binds_by_fn.setdefault(fn_name, set()).add(slot)

        self.user_refs: list[dict[str, Any]] = []
        for ref in sema_payload.get("references", []):
            norm_file = self._normalize_file(ref.get("file", ""))
            if not norm_file or norm_file not in self.files_content:
                continue
            item = dict(ref)
            item["file"] = norm_file
            target_file = self._normalize_file(ref.get("target_file", ""))
            if target_file:
                item["target_file"] = target_file
            self.user_refs.append(item)

    def _normalize_file(self, raw: str) -> str:
        if not raw or "std/" in raw or raw.startswith("/"):
            p = Path(raw)
            if raw.startswith(str(self.workspace)):
                return p.relative_to(self.workspace).as_posix()
            if f"src/{p.name}" in self.files_content:
                return f"src/{p.name}"
            if p.name in self.files_content:
                return p.name
            return ""
        if raw in self.files_content:
            return raw
        candidate = f"src/{Path(raw).name}"
        if candidate in self.files_content:
            return candidate
        return ""

    def resolve_symbol(self, query: str) -> dict[str, Any]:
        if query in self.by_qualified:
            return self.by_qualified[query]
        normalized = query.replace("/", ".")
        if normalized in self.by_qualified:
            return self.by_qualified[normalized]
        matches = [
            sym
            for sym in self.top_symbols
            if sym["name"] == query
            or sym["qualified_name"].endswith("." + normalized)
            or (
                sym.get("owner")
                and f"{sym['owner']}.{sym['name']}".endswith(normalized)
            )
        ]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise KeyError(f"symbol not found: `{query}`")
        names = ", ".join(m["qualified_name"] for m in matches[:5])
        raise KeyError(f"ambiguous symbol `{query}`; candidates: {names}")

    def transitive_callees(self, qname: str, max_hops: int = 6) -> set[str]:
        visited: set[str] = set()
        frontier = {qname}
        for _ in range(max_hops):
            nxt: set[str] = set()
            for cur in frontier:
                for callee in self.direct_calls.get(cur, ()):
                    if callee not in visited and callee != qname:
                        visited.add(callee)
                        nxt.add(callee)
            if not nxt:
                break
            frontier = nxt
        return visited

    def summarize_symbol(self, sym: dict[str, Any]) -> dict[str, Any]:
        qname = sym["qualified_name"]
        eff = self.effects_by_fn.get(qname, {})
        direct_reads = sorted(self.context_reads_by_fn.get(qname, set()))
        trans_reads = set(direct_reads)
        binds = set(self.context_binds_by_fn.get(qname, set()))
        for callee in self.transitive_callees(qname):
            callee_reads = self.context_reads_by_fn.get(callee, set())
            callee_binds = self.context_binds_by_fn.get(callee, set())
            trans_reads.update(callee_reads - binds - callee_binds)
        src_text = self.symbol_source(sym)
        has_orelse = ("context.get(" in src_text and "orelse" in src_text) or any(
            "context.get(" in self.symbol_source(self.by_qualified[c])
            and "orelse" in self.symbol_source(self.by_qualified[c])
            for c in self.transitive_callees(qname)
            if c in self.by_qualified
        )
        return {
            "name": sym["name"],
            "qualifiedName": qname,
            "kind": sym["kind"],
            "file": sym["file"],
            "line": sym["line"],
            "endLine": sym["end_line"],
            "signature": sym["signature"],
            "declaredEffects": list(sym.get("effects", [])),
            "inferred": {
                "maySuspend": bool(eff.get("may_suspend", False)),
                "allocates": bool(eff.get("may_allocate", False)),
                "contextReads": direct_reads,
                "transitiveContextReads": sorted(trans_reads),
                "hasOrelseFallback": has_orelse,
            },
        }

    def symbol_bounds(self, sym: dict[str, Any]) -> tuple[int, int]:
        content = self.files_content[sym["file"]]
        return _declaration_bounds(content, sym["line"], sym["end_line"])

    def symbol_source(self, sym: dict[str, Any]) -> str:
        content = self.files_content[sym["file"]]
        start, end = self.symbol_bounds(sym)
        return content[start:end].rstrip()

    def enclosing_symbol_name(self, rel_file: str, line: int) -> str:
        best: dict[str, Any] | None = None
        for sym in self.top_symbols:
            if sym["file"] != rel_file:
                continue
            if sym["line"] <= line <= sym["end_line"]:
                if best is None or sym["line"] >= best["line"]:
                    best = sym
        if best is not None:
            return best["qualified_name"]
        for tb in self.tests_by_file.get(rel_file, ()):
            if tb.start_line <= line <= tb.end_line:
                return f'test:"{tb.name}"'
        return rel_file


class OverlayTx:
    """Isolated multi-symbol in-memory edit transaction pinned to a SemanticIndex."""

    def __init__(self, engine: "KeelReplEngine", label: str = "") -> None:
        self._engine = engine
        self.label = label or f"tx-{engine.index.snapshot_id[:8]}"
        self._base_snapshot = engine.index.snapshot_id
        self._overlays: dict[str, str] = {}
        self._touched_symbols: list[str] = []
        self._closed = False
        self._last_check: dict[str, Any] | None = None

    def _ensure_open(self) -> None:
        if self._closed:
            raise ReplTransactionError("transaction is already closed")
        if self._engine.index.snapshot_id != self._base_snapshot:
            raise ReplTransactionError("workspace snapshot advanced; begin a fresh transaction")

    def _current_file_text(self, rel_file: str) -> str:
        if rel_file in self._overlays:
            return self._overlays[rel_file]
        return self._engine.index.files_content[rel_file]

    def _record_symbol(self, qname: str) -> None:
        if qname not in self._touched_symbols:
            self._touched_symbols.append(qname)

    def patch(self, symbol: str, old_snippet: str, new_snippet: str) -> "OverlayTx":
        self._ensure_open()
        idx = self._engine.index
        try:
            sym = idx.resolve_symbol(symbol)
            rel_file = sym["file"]
            current = self._current_file_text(rel_file)
            start, end = self._locate_symbol_in_buffer(sym, current)
            target_label = sym["qualified_name"]
        except KeyError:
            tb = idx.tests_by_name.get(symbol)
            if tb is None:
                raise
            rel_file = tb.file
            current = self._current_file_text(rel_file)
            blocks = [b for b in _scan_test_blocks(rel_file, current) if b.name == tb.name]
            if not blocks:
                raise ReplTransactionError(f'inline test "{tb.name}" not found in {rel_file}')
            start, end = blocks[0].start_offset, blocks[0].end_offset
            target_label = f'test:"{tb.name}"'

        region = current[start:end]
        occurrences = region.count(old_snippet)
        if occurrences == 0:
            raise ReplTransactionError(
                f"patch snippet not found inside `{target_label}`"
            )
        if occurrences > 1:
            raise ReplTransactionError(
                f"patch snippet matched {occurrences} times inside `{target_label}`; add context"
            )
        updated_region = region.replace(old_snippet, new_snippet, 1)
        formatted_region = self._engine.format_fragment(updated_region)
        self._overlays[rel_file] = current[:start] + formatted_region + "\n" + current[end:].lstrip("\n")
        self._record_symbol(target_label)
        self._last_check = None
        return self

    def replace(self, symbol: str, full_decl_code: str) -> "OverlayTx":
        self._ensure_open()
        sym = self._engine.index.resolve_symbol(symbol)
        rel_file = sym["file"]
        current = self._current_file_text(rel_file)
        start, end = self._locate_symbol_in_buffer(sym, current)
        formatted = self._engine.format_fragment(full_decl_code.strip())
        self._overlays[rel_file] = current[:start] + formatted + "\n" + current[end:].lstrip("\n")
        self._record_symbol(sym["qualified_name"])
        self._last_check = None
        return self

    def _locate_symbol_in_buffer(self, sym: dict[str, Any], buffer: str) -> tuple[int, int]:
        orig_file = self._engine.index.files_content[sym["file"]]
        orig_start, orig_end = _declaration_bounds(orig_file, sym["line"], sym["end_line"])
        orig_slice = orig_file[orig_start:orig_end]
        pos = buffer.find(orig_slice)
        if pos != -1:
            return pos, pos + len(orig_slice)
        pattern = re.compile(
            rf"(?m)^(?:@[A-Za-z0-9_.()]+\s+)*(?:pub\s+)?{re.escape(sym['kind'])}\s+{re.escape(sym['name'])}\b"
        )
        match = pattern.search(buffer)
        if match:
            brace = buffer.find("{", match.start())
            if brace != -1:
                return match.start(), _find_matching_brace(buffer, brace)
        return _declaration_bounds(buffer, sym["line"], sym["end_line"])

    def apply_raw_file(self, rel_file: str, new_content: str, symbol_hint: str = "") -> None:
        self._ensure_open()
        self._overlays[rel_file] = new_content
        if symbol_hint:
            self._record_symbol(symbol_hint)
        self._last_check = None

    def diff(self) -> str:
        chunks: list[str] = []
        for rel_file in sorted(self._overlays):
            before = self._engine.index.files_content.get(rel_file, "").splitlines(keepends=True)
            after = self._overlays[rel_file].splitlines(keepends=True)
            chunks.extend(
                difflib.unified_diff(before, after, fromfile=f"a/{rel_file}", tofile=f"b/{rel_file}")
            )
        return "".join(chunks)

    def check(self) -> dict[str, Any]:
        self._ensure_open()
        report = self._engine.check_overlay(self._overlays, self._touched_symbols)
        self._last_check = report
        return report

    def commit(self, opts: bool | dict[str, Any] = False) -> dict[str, Any]:
        self._ensure_open()
        run_affected = (
            bool(opts.get("runAffectedTests", False))
            if isinstance(opts, dict)
            else bool(opts)
        )
        report = self._last_check if self._last_check is not None else self.check()
        if not report["ok"]:
            return {
                "committed": False,
                "snapshotId": self._engine.index.snapshot_id,
                "writtenFiles": [],
                "check": report,
            }
        written: list[str] = []
        for rel_file, content in sorted(self._overlays.items()):
            target = self._engine.workspace / rel_file
            tmp = target.with_suffix(target.suffix + ".tx_tmp")
            tmp.write_text(content, encoding="utf-8")
            tmp.replace(target)
            written.append(rel_file)
        self._closed = True
        self._engine.reload_index()
        result: dict[str, Any] = {
            "committed": True,
            "snapshotId": self._engine.index.snapshot_id,
            "writtenFiles": written,
            "check": report,
        }
        if run_affected:
            seeds = list(self._touched_symbols) + written
            result["tests"] = self._engine.verify_facade.testAffected(seeds)
        return result

    def rollback(self) -> None:
        self._overlays.clear()
        self._touched_symbols.clear()
        self._closed = True


class SymFacade:
    def __init__(self, engine: "KeelReplEngine") -> None:
        self._engine = engine

    def outline(
        self, scope: str = "", opts: bool | dict[str, Any] = False
    ) -> list[dict[str, Any]]:
        pub_only = (
            bool(opts.get("pubOnly", False))
            if isinstance(opts, dict)
            else bool(opts)
        )
        idx = self._engine.index
        out: list[dict[str, Any]] = []
        for sym in idx.top_symbols:
            if pub_only and not sym.get("is_pub", False) and sym["kind"] != "impl":
                continue
            if scope and scope not in sym["file"] and not sym["qualified_name"].startswith(scope):
                continue
            out.append(idx.summarize_symbol(sym))
        return out

    def slice(self, symbol: str, hops: int = 1) -> dict[str, Any]:
        idx = self._engine.index
        target = idx.resolve_symbol(symbol)
        start, end = idx.symbol_bounds(target)
        referenced_types: dict[str, dict[str, str]] = {}
        for ref in idx.user_refs:
            if ref["file"] != target["file"]:
                continue
            if not (start <= ref["offset"] <= end):
                continue
            if ref.get("target_kind") in ("struct", "enum", "trait"):
                tname = ref["target_name"]
                for candidate in idx.top_symbols:
                    if candidate["name"] == tname and candidate["kind"] in ("struct", "enum", "trait"):
                        qname = candidate["qualified_name"]
                        if qname not in referenced_types and qname != target["qualified_name"]:
                            referenced_types[qname] = {
                                "qualifiedName": qname,
                                "file": candidate["file"],
                                "definition": idx.symbol_source(candidate),
                            }
        callees_set = (
            set(idx.direct_calls.get(target["qualified_name"], set()))
            if hops <= 1
            else idx.transitive_callees(target["qualified_name"], max_hops=hops)
        )
        direct_callees = [
            idx.summarize_symbol(idx.by_qualified[c])
            for c in sorted(callees_set)
            if c in idx.by_qualified
        ]
        inline_tests = [
            {
                "name": tb.name,
                "file": tb.file,
                "line": tb.start_line,
                "source": tb.source,
            }
            for tb in idx.tests_by_file.get(target["file"], ())
            if target["name"] in tb.source
        ]
        return {
            "target": idx.summarize_symbol(target),
            "body": idx.symbol_source(target),
            "referencedTypes": list(referenced_types.values()),
            "directCallees": direct_callees,
            "inlineTests": inline_tests,
        }


class HirFacade:
    def __init__(self, engine: "KeelReplEngine") -> None:
        self._engine = engine

    def refs(
        self, target: str, access: list[str] | dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        idx = self._engine.index
        sym = idx.resolve_symbol(target)
        if isinstance(access, dict):
            access_list = access.get("access")
        else:
            access_list = access
        allowed = set(access_list) if access_list else None
        results: list[dict[str, Any]] = []
        seen_sites: set[tuple[str, int, str]] = set()
        target_name = sym["name"]
        target_kind = sym["kind"]

        for ref in idx.user_refs:
            matches_target = (
                (ref.get("target_file") == sym["file"] and ref.get("target_name") == target_name)
                or (target_kind == "enum" and ref.get("type") == target_name)
                or (
                    target_kind == "fn"
                    and ref.get("name") == target_name
                    and ref.get("target_kind") == "fn"
                )
            )
            if not matches_target:
                continue
            rel_file = ref["file"]
            content = idx.files_content[rel_file]
            lines = content.splitlines()
            line_no = ref["line"]
            line_text = lines[line_no - 1].strip() if 1 <= line_no <= len(lines) else ""
            classified = self._classify_access(content, ref, sym, line_text)
            if allowed is not None and classified not in allowed:
                continue
            key = (rel_file, line_no, classified)
            if key in seen_sites:
                continue
            seen_sites.add(key)
            results.append(
                {
                    "target": sym["qualified_name"],
                    "access": classified,
                    "file": rel_file,
                    "line": line_no,
                    "col": ref["col"],
                    "enclosingSymbol": idx.enclosing_symbol_name(rel_file, line_no),
                    "snippet": line_text,
                }
            )
        return sorted(results, key=lambda r: (r["file"], r["line"]))

    def _classify_access(
        self,
        content: str,
        ref: dict[str, Any],
        target_sym: dict[str, Any],
        line_text: str,
    ) -> str:
        end_pos = ref["offset"] + ref["length"]
        after = content[end_pos : end_pos + 32]
        before = content[max(0, ref["offset"] - 24) : ref["offset"]]

        if target_sym["kind"] == "enum":
            stripped_before = before.rstrip()
            if stripped_before.endswith("match"):
                brace = content.find("{", end_pos)
                if brace != -1:
                    match_block = content[ref["offset"] : _find_matching_brace(content, brace)]
                    if _has_wildcard_arm(match_block):
                        return "wildcard_match"
            if ref.get("target_kind") == "variant":
                after_variant = after.lstrip()
                if after_variant.startswith("=>") or (
                    after_variant.startswith("(")
                    and "=>" in content[end_pos : min(len(content), end_pos + 64)]
                ):
                    return "read"
                before_prefix = content[max(0, ref["offset"] - 32) : ref["offset"]]
                if re.search(r"(?<![=!<>+\-*/%&|^])=\s*[A-Za-z_][A-Za-z0-9_]*\.\s*$", before_prefix) and not line_text.startswith("let "):
                    return "mutate"
                return "construct"

        if ASSIGN_OP_RE.match(after):
            return "mutate"
        if target_sym["kind"] == "struct" and after.lstrip().startswith("{"):
            return "construct"
        if "mut " in before[-8:]:
            return "mutate"
        return "read"

    def impls(self, trait_or_type: str) -> list[dict[str, Any]]:
        idx = self._engine.index
        short = trait_or_type.split(".")[-1]
        bindings: list[dict[str, Any]] = []
        for sym in idx.top_symbols:
            if sym["kind"] != "impl" or " for " not in sym["name"]:
                continue
            trait_part, type_part = [p.strip() for p in sym["name"].split(" for ", 1)]
            if short not in (trait_part, type_part) and trait_or_type not in sym["qualified_name"]:
                continue
            methods = []
            for m in idx.top_symbols:
                if m["file"] == sym["file"] and m.get("owner") == sym["name"] and m["kind"] == "fn":
                    eff = idx.effects_by_fn.get(m["qualified_name"], {})
                    methods.append(
                        {
                            "name": m["name"],
                            "qualifiedName": m["qualified_name"],
                            "signature": m["signature"],
                            "line": m["line"],
                            "maySuspend": bool(eff.get("may_suspend", False)),
                        }
                    )
            bindings.append(
                {
                    "traitName": trait_part,
                    "forType": type_part,
                    "qualifiedImpl": sym["qualified_name"],
                    "file": sym["file"],
                    "line": sym["line"],
                    "endLine": sym["end_line"],
                    "methods": methods,
                }
            )
        return bindings


class TxFacade:
    def __init__(self, engine: "KeelReplEngine") -> None:
        self._engine = engine

    def begin(self, label: str = "") -> OverlayTx:
        return OverlayTx(self._engine, label=label)


class RefactorFacade:
    def __init__(self, engine: "KeelReplEngine") -> None:
        self._engine = engine

    def rename(self, tx: OverlayTx, target: str, new_name: str) -> int:
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", new_name):
            raise ReplTransactionError(f"invalid identifier `{new_name}`")
        idx = self._engine.index
        sym = idx.resolve_symbol(target)
        edits_by_file: dict[str, list[tuple[int, int]]] = {}
        edits_by_file.setdefault(sym["file"], []).append(
            (sym["offset"], sym["offset"] + sym["length"])
        )
        for ref in idx.user_refs:
            if (
                ref.get("target_file") == sym["file"]
                and ref.get("target_offset") == sym["offset"]
            ):
                edits_by_file.setdefault(ref["file"], []).append(
                    (ref["offset"], ref["offset"] + ref["length"])
                )

        total_sites = 0
        for rel_file, spans in edits_by_file.items():
            unique_spans = sorted(set(spans), key=lambda pair: pair[0], reverse=True)
            buf = tx._current_file_text(rel_file)
            for start, end in unique_spans:
                buf = buf[:start] + new_name + buf[end:]
                total_sites += 1
            tx.apply_raw_file(rel_file, buf, symbol_hint=sym["qualified_name"])
        return total_sites


class VerifyFacade:
    def __init__(self, engine: "KeelReplEngine") -> None:
        self._engine = engine

    def testAffected(self, symbols: list[str] | None = None) -> dict[str, Any]:
        idx = self._engine.index
        all_test_files = sorted(f for f, blocks in idx.tests_by_file.items() if blocks)
        if not symbols:
            selected_files = all_test_files
            selected_tests = [
                f"{f}:{tb.name}" for f in selected_files for tb in idx.tests_by_file[f]
            ]
        else:
            impacted_qnames: set[str] = set()
            impacted_short_names: set[str] = set()
            impacted_files: set[str] = set()
            frontier: set[str] = set()
            for raw in symbols:
                if raw in idx.files_content:
                    impacted_files.add(raw)
                    continue
                if raw in idx.tests_by_name:
                    impacted_files.add(idx.tests_by_name[raw].file)
                    continue
                try:
                    resolved = idx.resolve_symbol(raw)
                    frontier.add(resolved["qualified_name"])
                    impacted_short_names.add(resolved["name"])
                    impacted_files.add(resolved["file"])
                except KeyError:
                    short = raw.split(".")[-1].split("/")[-1]
                    impacted_short_names.add(short)
            while frontier:
                cur = frontier.pop()
                if cur in impacted_qnames:
                    continue
                impacted_qnames.add(cur)
                if cur in idx.by_qualified:
                    impacted_short_names.add(idx.by_qualified[cur]["name"])
                    impacted_files.add(idx.by_qualified[cur]["file"])
                for caller in idx.reverse_calls.get(cur, set()):
                    if caller not in impacted_qnames:
                        frontier.add(caller)

            for ref in idx.user_refs:
                if (
                    ref.get("target_name") in impacted_short_names
                    or ref.get("name") in impacted_short_names
                    or ref.get("type") in impacted_short_names
                ):
                    impacted_files.add(ref["file"])

            selected_files = sorted(f for f in all_test_files if f in impacted_files)
            selected_tests = [
                f"{f}:{tb.name}" for f in selected_files for tb in idx.tests_by_file[f]
            ]

        skipped = len(all_test_files) - len(selected_files)
        return self._engine.run_test_files(selected_files, selected_tests, skipped)

    def test_affected(self, symbols: list[str] | None = None) -> dict[str, Any]:
        return self.testAffected(symbols)


class ReplRootFacade:
    """Global `k` entrypoint exposed inside metered REPL cells."""

    def __init__(self, engine: "KeelReplEngine", session: "KeelReplSession") -> None:
        self._engine = engine
        self._session = session
        self.sym = engine.sym_facade
        self.hir = engine.hir_facade
        self.tx = engine.tx_facade
        self.refactor = engine.refactor_facade
        self.verify = engine.verify_facade

    def info(self, *targets: str) -> str:
        return self._engine.describe_contract(targets)

    def vars(self) -> list[str]:
        return sorted(k for k in self._session.variables if k != "k")

    def clear(self, name: str = "") -> None:
        self._session.clear_variable(name)


class KeelReplEngine:
    """Compiler-backed engine powering the 12 core P0 REPL primitives."""

    def __init__(self, keelc: Path, workspace: Path, entry_rel: str = "src/main.keel") -> None:
        self.keelc = keelc.resolve()
        self.workspace = workspace.resolve()
        self.entry_rel = entry_rel
        self.telemetry = ReplTelemetry()
        self._exec_tmp = ensure_exec_tmpdir(self.workspace)
        self.dts_path = Path(__file__).with_name("keel-repl.d.ts")
        self.dts_text = self.dts_path.read_text(encoding="utf-8")
        self.sym_facade = SymFacade(self)
        self.hir_facade = HirFacade(self)
        self.tx_facade = TxFacade(self)
        self.refactor_facade = RefactorFacade(self)
        self.verify_facade = VerifyFacade(self)
        self.index = self._load_semantic_index(self.workspace)

    def _exec_env(self) -> dict[str, str]:
        env = dict(os.environ)
        self._exec_tmp.mkdir(parents=True, exist_ok=True)
        env["TMPDIR"] = str(self._exec_tmp)
        return env

    def _run_keelc(
        self, args: list[str], stdin_text: str | None = None, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        started = time.perf_counter()
        completed = subprocess.run(
            [str(self.keelc), *args],
            input=stdin_text,
            capture_output=True,
            text=True,
            cwd=str(cwd or self.workspace),
            env=self._exec_env(),
            timeout=60,
        )
        self.telemetry.compiler_invocations += 1
        self.telemetry.compiler_wall_ms += (time.perf_counter() - started) * 1000.0
        return completed

    def _read_workspace_sources(self, root: Path) -> dict[str, str]:
        files: dict[str, str] = {}
        for path in sorted((root / "src").rglob("*.keel")):
            rel = path.relative_to(root).as_posix()
            files[rel] = path.read_text(encoding="utf-8")
        return files

    def _load_semantic_index(self, root: Path) -> SemanticIndex:
        files = self._read_workspace_sources(root)
        completed = self._run_keelc(
            ["check", str(root / self.entry_rel), "--emit-sema-json"], cwd=root
        )
        lines = [ln for ln in completed.stdout.splitlines() if ln.strip().startswith("{")]
        if not lines:
            raise RuntimeError(
                f"keelc check --emit-sema-json produced no JSON payload: {completed.stderr}"
            )
        payload = json.loads(lines[0])
        return SemanticIndex(root, self.entry_rel, files, payload)

    def reload_index(self) -> None:
        self.index = self._load_semantic_index(self.workspace)

    def format_fragment(self, code: str) -> str:
        completed = self._run_keelc(["fmt", "--stdin"], stdin_text=code + "\n")
        if completed.returncode == 0 and completed.stdout.strip():
            return completed.stdout.rstrip()
        return code.rstrip()

    def _normalize_scratch_diag_file(self, raw_file: str, scratch_root: Path) -> str:
        if not raw_file:
            return self.entry_rel
        p = Path(raw_file)
        if raw_file.startswith(str(scratch_root)):
            return p.relative_to(scratch_root).as_posix()
        cand = f"src/{p.name}"
        if cand in self.index.files_content:
            return cand
        return raw_file

    def check_overlay(
        self, overlays: dict[str, str], touched_symbols: list[str]
    ) -> dict[str, Any]:
        baseline_diags = {
            (
                d.get("code", ""),
                self.index._normalize_file(d.get("file", "")),
                d.get("line", 0),
                d.get("message", ""),
            )
            for d in self.index.sema.get("diagnostics", [])
        }
        started = time.perf_counter()
        with tempfile.TemporaryDirectory(dir=str(self._exec_tmp)) as scratch:
            scratch_root = Path(scratch)
            shutil.copy2(self.workspace / "keel.mod", scratch_root / "keel.mod")
            (scratch_root / "src").mkdir(parents=True, exist_ok=True)
            for rel, orig_text in self.index.files_content.items():
                dest = scratch_root / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(overlays.get(rel, orig_text), encoding="utf-8")
            for rel, text in overlays.items():
                dest = scratch_root / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(text, encoding="utf-8")

            completed = self._run_keelc(
                ["check", str(scratch_root / self.entry_rel), "--emit-sema-json"],
                cwd=scratch_root,
            )
            wall_ms = (time.perf_counter() - started) * 1000.0
            lines = [ln for ln in completed.stdout.splitlines() if ln.strip().startswith("{")]
            diags: list[dict[str, Any]] = []
            if lines:
                parsed = json.loads(lines[0])
                for d in parsed.get("diagnostics", []):
                    norm_file = self._normalize_scratch_diag_file(
                        d.get("file", ""), scratch_root
                    )
                    key = (
                        d.get("code", ""),
                        norm_file,
                        d.get("line", 0),
                        d.get("message", ""),
                    )
                    if key not in baseline_diags:
                        diags.append(
                            {
                                "code": d.get("code", "E0000"),
                                "severity": d.get("severity", "error"),
                                "file": norm_file,
                                "line": d.get("line", 0),
                                "col": d.get("col", 0),
                                "message": d.get("message", ""),
                                "hint": d.get("hint", ""),
                            }
                        )
            elif completed.returncode != 0:
                diags.append(
                    {
                        "code": "E_PARSE",
                        "severity": "error",
                        "file": self.entry_rel,
                        "line": 1,
                        "col": 1,
                        "message": (completed.stderr or completed.stdout).strip()[:240],
                    }
                )
        return {
            "ok": len(diags) == 0 and (completed.returncode == 0 or (bool(lines) and len(baseline_diags) > 0)),
            "snapshotId": self.index.snapshot_id,
            "touchedFiles": sorted(overlays.keys()),
            "touchedSymbols": list(touched_symbols),
            "newDiagnostics": diags,
            "preExistingCount": len(baseline_diags),
            "checkWallMs": round(wall_ms, 2),
        }

    def run_test_files(
        self, selected_files: list[str], selected_tests: list[str], skipped_files: int
    ) -> dict[str, Any]:
        started = time.perf_counter()
        passed = 0
        outputs: list[str] = []
        all_ok = True
        for rel in selected_files:
            completed = self._run_keelc(["test", str(self.workspace / rel), "--json"])
            raw = completed.stdout.strip().splitlines()
            json_line = next((ln for ln in reversed(raw) if ln.startswith("{")), "")
            if json_line:
                payload = json.loads(json_line)
                data = payload.get("data", {})
                out_text = data.get("output", "")
                outputs.append(out_text)
                passed += out_text.count("[PASS]")
                if payload.get("status") != "ok" or data.get("exit_code", 1) != 0:
                    all_ok = False
            else:
                all_ok = False
                outputs.append(completed.stderr)
        wall_ms = (time.perf_counter() - started) * 1000.0
        return {
            "ok": all_ok,
            "selectedFiles": selected_files,
            "selectedTests": selected_tests,
            "skippedFiles": skipped_files,
            "passedCount": passed,
            "wallMs": round(wall_ms, 2),
            "output": "".join(outputs).strip(),
        }

    def _find_type_or_iface(self, name: str) -> str | None:
        iface_match = re.search(
            rf"(export\s+interface\s+{re.escape(name)}\b\s*\{{.*?\n\}})",
            self.dts_text,
            re.DOTALL,
        )
        if iface_match:
            return iface_match.group(1)
        type_match = re.search(
            rf"(export\s+type\s+{re.escape(name)}\b[^;]*;)",
            self.dts_text,
            re.DOTALL,
        )
        if type_match:
            return type_match.group(1)
        return None

    def describe_contract(self, targets: tuple[str, ...]) -> str:
        if not targets:
            return TIER0_OVERVIEW
        sections: list[str] = []
        seen: set[str] = set()
        for target in targets:
            decl = self._find_type_or_iface(target)
            if decl and target not in seen:
                seen.add(target)
                sections.append(decl)
                continue
            facade_match = re.search(
                rf"(readonly\s+{re.escape(target)}:\s*\{{.*?\}};)",
                self.dts_text,
                re.DOTALL,
            )
            if facade_match:
                block = facade_match.group(1)
                sections.append(block)
                for ref_type in re.findall(r"\b([A-Z][A-Za-z0-9_]+)\b", block):
                    if ref_type not in seen:
                        sub_decl = self._find_type_or_iface(ref_type)
                        if sub_decl:
                            seen.add(ref_type)
                            sections.append(sub_decl)
                continue
            sections.append(f"// Unknown info target `{target}`; call k.info() for Tier 0 index.")
        return "\n\n".join(sections)


class KeelReplSession:
    """Metered, expression-oriented REPL session with persistent bindings and max_chars cap."""

    def __init__(
        self,
        engine: KeelReplEngine,
        *,
        default_fuel: int = 10_000,
        default_max_chars: int = 4_000,
    ) -> None:
        self.engine = engine
        self.default_fuel = default_fuel
        self.default_max_chars = default_max_chars
        self.variables: dict[str, Any] = {}
        self._active_ns: dict[str, Any] | None = None
        self.root = ReplRootFacade(engine, self)

    def clear_variable(self, name: str = "") -> None:
        if name:
            self.variables.pop(name, None)
            if self._active_ns is not None and name != "k" and not name.startswith("_"):
                self._active_ns.pop(name, None)
        else:
            self.variables.clear()
            if self._active_ns is not None:
                for key in list(self._active_ns.keys()):
                    if key != "k" and not key.startswith("_"):
                        self._active_ns.pop(key, None)

    def _validate_ast(self, tree: ast.AST) -> int:
        node_count = 0
        for node in ast.walk(tree):
            node_count += 1
            if isinstance(node, FORBIDDEN_AST_NODES):
                raise ReplSandboxError(
                    f"forbidden syntax `{type(node).__name__}` in Keel REPL sandbox"
                )
            if isinstance(node, ast.Name) and node.id.startswith("__"):
                raise ReplSandboxError("dunder identifiers are forbidden in Keel REPL sandbox")
            if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
                raise ReplSandboxError(
                    f"private/dunder attribute `{node.attr}` is forbidden in Keel REPL sandbox"
                )
        return node_count

    def eval_cell(
        self, code: str, *, fuel: int | None = None, max_chars: int | None = None
    ) -> str:
        budget = fuel if fuel is not None else self.default_fuel
        char_limit = max_chars if max_chars is not None else self.default_max_chars
        tree = ast.parse(code, filename="<keel_repl>", mode="exec")
        static_cost = self._validate_ast(tree)
        if static_cost > budget:
            raise ReplSandboxError(f"REPL cell static AST cost ({static_cost}) exceeds fuel ({budget})")

        steps = 0

        def _tracer(frame: Any, event: str, arg: Any) -> Any:
            nonlocal steps
            if event == "line" and frame.f_code.co_filename == "<keel_repl>":
                steps += 1
                if steps > budget:
                    raise ReplSandboxError(f"REPL execution exceeded fuel budget ({budget})")
            return _tracer

        cell_ns: dict[str, Any] = {"__builtins__": SAFE_BUILTINS}
        cell_ns.update(self.variables)
        cell_ns["k"] = self.root
        self._active_ns = cell_ns

        last_expr: ast.Expression | None = None
        if tree.body and isinstance(tree.body[-1], ast.Expr):
            expr_stmt = tree.body.pop()
            last_expr = ast.Expression(expr_stmt.value)
            ast.fix_missing_locations(last_expr)

        prev_trace = sys.gettrace()
        sys.settrace(_tracer)
        try:
            if tree.body:
                exec(compile(tree, "<keel_repl>", "exec"), cell_ns)
            result = (
                eval(compile(last_expr, "<keel_repl>", "eval"), cell_ns)
                if last_expr is not None
                else "OK"
            )
        finally:
            sys.settrace(prev_trace)
            self._active_ns = None

        self.variables = {
            key: value
            for key, value in cell_ns.items()
            if key != "k" and not key.startswith("_")
        }

        self.engine.telemetry.cells_executed += 1
        self.engine.telemetry.fuel_consumed += max(1, steps)
        return self._render_bounded(result, char_limit)

    def _render_bounded(self, value: Any, max_chars: int) -> str:
        if isinstance(value, OverlayTx):
            rendered = json.dumps({"tx": value.label, "diff_bytes": len(value.diff())})
        elif isinstance(value, str):
            rendered = value
        else:
            rendered = json.dumps(value, ensure_ascii=False, sort_keys=True)
        if len(rendered) <= max_chars:
            return rendered
        if isinstance(value, list):
            return json.dumps(
                {
                    "truncated": True,
                    "totalItems": len(value),
                    "hint": "Result exceeded max_chars; filter or project fields inside the REPL cell.",
                    "sample": value[:3],
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        return rendered[: max_chars - 32] + "...[truncated; refine query]"


class NativeMcpReplSession:
    """Persistent JSON-RPC client driving `keelc mcp --line-json` in-process engine."""

    def __init__(self, keelc: Path, workspace: Path, entry_rel: str = "src/main.keel") -> None:
        self.keelc = keelc.resolve()
        self.workspace = workspace.resolve()
        self.entry_rel = entry_rel
        self._next_id = 1
        env = dict(os.environ)
        env["TMPDIR"] = str(ensure_exec_tmpdir(self.workspace))
        self._proc = subprocess.Popen(
            [
                str(self.keelc),
                "mcp",
                "--workspace",
                str(self.workspace),
                "--entry",
                self.entry_rel,
                "--line-json",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=str(self.workspace),
            env=env,
            bufsize=1,
        )
        init_resp = self._rpc(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "b14-ablation", "version": "1.0.0"},
            },
        )
        if "error" in init_resp:
            self.close()
            raise ReplTransactionError(f"keelc mcp initialize failed: {init_resp['error']}")

    def _rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert self._proc.stdin is not None and self._proc.stdout is not None
        req_id = self._next_id
        self._next_id += 1
        payload = json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        self._proc.stdin.write(payload + "\n")
        self._proc.stdin.flush()
        line = self._proc.stdout.readline()
        if not line:
            stderr_out = self._proc.stderr.read() if self._proc.stderr else ""
            raise ReplTransactionError(f"keelc mcp closed stream unexpectedly: {stderr_out}")
        return json.loads(line)

    def eval_cell(
        self, code: str, *, fuel: int = 20_000, max_chars: int = 8_000
    ) -> str:
        resp = self._rpc(
            "tools/call",
            {
                "name": "keel_repl",
                "arguments": {
                    "code": code,
                    "fuel": fuel,
                    "max_chars": max_chars,
                },
            },
        )
        if "error" in resp:
            raise ReplTransactionError(str(resp["error"]))
        result = resp.get("result", {})
        content = result.get("content", [])
        text = content[0].get("text", "") if content else ""
        if result.get("isError"):
            if "fuel" in text.lower() or "forbidden" in text.lower() or "sandbox" in text.lower():
                raise ReplSandboxError(text)
            raise ReplTransactionError(text)
        try:
            decoded = json.loads(text)
            if isinstance(decoded, str):
                return decoded
        except json.JSONDecodeError:
            pass
        return text

    def close(self) -> None:
        if getattr(self, "_proc", None) is not None and self._proc.poll() is None:
            try:
                if self._proc.stdin:
                    self._proc.stdin.close()
                self._proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=2)

    def __enter__(self) -> "NativeMcpReplSession":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()
