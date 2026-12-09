#!/usr/bin/env python3
"""FV-F5 (KOV-864) & CPA-C9 (KOV-888) real-source extractor from compiler/*.kova.

Supports:
  - S0_SCALAR_ENUM
  - S1_SEQ_LOOP
  - S2_LOCAL_STATE_CLEANUP
  - S3_RECURSIVE_TYPE_GRAPH (enabled via `enable_s3_type_graph=True` / `extract_stage1_unit_v3`
    for `hir_modal_type_facts` & `hir_modal_field_facts` with DFS `visiting` cycle guard)
  - Explicit UNSUPPORTED fallback for unmodeled general heap/multi-pass functions.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ExtractedUnitV2:
    symbol: str
    source_file: str
    line_start: int
    line_end: int
    source_sha256: str
    profile: str
    modeled_constructs: tuple[str, ...]
    external_call_deps: tuple[str, ...]
    unmodeled_constructs: tuple[str, ...]
    coverage_complete: bool
    vc_obligations: tuple[str, ...]

    def ir_digest(self) -> str:
        raw = json.dumps(
            {
                "symbol": self.symbol,
                "source_sha256": self.source_sha256,
                "profile": self.profile,
                "modeled_constructs": list(self.modeled_constructs),
                "external_call_deps": list(self.external_call_deps),
                "unmodeled_constructs": list(self.unmodeled_constructs),
                "vc_obligations": list(self.vc_obligations),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


def _extract_fn_lines(source_text: str, symbol: str) -> tuple[int, int, list[str]]:
    lines = source_text.splitlines()
    pat = re.compile(rf"^\s*fn\s+{re.escape(symbol)}\s*\(")
    start = -1
    for i, line in enumerate(lines):
        if pat.match(line):
            start = i
            break
    if start < 0:
        raise KeyError(f"symbol not found: {symbol}")
    depth = 0
    end = start
    for i in range(start, len(lines)):
        depth += lines[i].count("{") - lines[i].count("}")
        if depth == 0:
            end = i
            break
    return start + 1, end + 1, lines[start + 1 : end]


def extract_stage1_unit_v2(
    repo_root: Path,
    rel_path: str,
    symbol: str,
    *,
    enable_s3_type_graph: bool = False,
) -> ExtractedUnitV2:
    """Extract S0/S1/S2 (and optional S3 type-graph) verification IR from real compiler/*.kova source."""
    full = repo_root / rel_path
    raw_bytes = full.read_bytes()
    sha = hashlib.sha256(raw_bytes).hexdigest()
    line_start, line_end, body = _extract_fn_lines(raw_bytes.decode("utf-8"), symbol)

    modeled: list[str] = []
    ext_deps: list[str] = []
    unmodeled: list[str] = []
    obligations: list[str] = []
    has_loop = False
    has_field_index = False
    has_cleanup_op = False
    has_recursive_type_graph = False

    for raw in body:
        line = raw.strip()
        if not line or line.startswith("//") or line in ("}", "})"):
            continue
        if line.startswith("while "):
            has_loop = True
            modeled.append("structured_while")
            if ".index_get(" in line or ".slot" in line or ".len(" in line:
                has_field_index = True
                modeled.append("field_or_index_guard")
            obligations.extend(["loop_init", "loop_preserve", "loop_exit", "loop_safety", "loop_decreases"])
        elif line.startswith("let ") or line.startswith("if ") or line.startswith("return") or line == "continue":
            modeled.append(line.split()[0])
            if ".index_get(" in line or ".slot" in line or ".parent" in line:
                has_field_index = True
                modeled.append("field_or_index_read")
            if "ivec_get(visiting," in line and enable_s3_type_graph:
                has_recursive_type_graph = True
                modeled.append("dfs_visiting_cycle_guard")
            if "HIR_STMT_ERRDEFER" in line or "HIR_STMT_DEFER" in line or "HIR_STMT_USING" in line:
                has_cleanup_op = True
                modeled.append("cleanup_kind_dispatch")
        elif "index_get(" in line and "=" in line and "hir_modal_field_facts" not in line and "hir_modal_type_facts" not in line:
            has_field_index = True
            modeled.append("loop_cursor_update_via_index")
        elif re.match(r"^[a-z_][a-z0-9_.]*\s*\+?=", line):
            if "hir_cfg_body(" in line or "hir_cfg_open(" in line:
                ext_deps.append("hir_cfg_body_summary")
                has_cleanup_op = True
            elif "hir_modal_type_facts(" in line or "hir_modal_field_facts(" in line:
                if enable_s3_type_graph:
                    has_recursive_type_graph = True
                    modeled.append("mutual_recursive_type_graph_join")
                    ext_deps.append("type_graph_dfs_summary")
                else:
                    unmodeled.append(f"recursive_graph_walk:{line[:40]}")
            else:
                modeled.append("local_assign")
        elif line.startswith("hir_cfg_op(") or line.startswith("hir_cfg_goto(") or line.startswith("hir_cfg_term(") or line.startswith("hir_cfg_edge("):
            has_cleanup_op = True
            modeled.append("cfg_cleanup_emit")
        elif line.startswith("ivec_set(visiting,") and enable_s3_type_graph:
            has_recursive_type_graph = True
            modeled.append("dfs_visiting_mark_unmark")
        elif line.startswith("ivec_set("):
            unmodeled.append(f"mutable_host_vec_mutation:{line[:40]}")
        elif line.startswith("kind:") or line.startswith("HirCfg"):
            modeled.append("struct_lit_arg")
        elif line.startswith("} else"):
            modeled.append("else_branch")
        else:
            if any(tok in line for tok in ("actual ==", "expected ==", "HIR_", "||", "&&", "pos:", "stmt:", "binding:")):
                modeled.append("expr_continuation")
            else:
                unmodeled.append(f"unmodeled_line:{line[:40]}")

    if not obligations:
        obligations.append("fn_postcondition_exact")
    if has_cleanup_op:
        obligations.append("cleanup_trace_lifo_and_errdefer_filter")
    if has_recursive_type_graph:
        obligations.extend(
            [
                "dfs_unvisited_measure_decreases",
                "visiting_cycle_returns_opaque",
                "visiting_restored_on_exit",
                "bitmask_join_monotone",
            ]
        )

    complete = len(unmodeled) == 0
    if not complete:
        profile = "UNSUPPORTED"
    elif has_recursive_type_graph:
        profile = "S3_RECURSIVE_TYPE_GRAPH"
    elif has_cleanup_op:
        profile = "S2_LOCAL_STATE_CLEANUP"
    elif has_loop or has_field_index:
        profile = "S1_SEQ_LOOP"
    else:
        profile = "S0_SCALAR_ENUM"

    return ExtractedUnitV2(
        symbol=symbol,
        source_file=rel_path,
        line_start=line_start,
        line_end=line_end,
        source_sha256=sha,
        profile=profile,
        modeled_constructs=tuple(sorted(set(modeled))),
        external_call_deps=tuple(sorted(set(ext_deps))),
        unmodeled_constructs=tuple(unmodeled),
        coverage_complete=complete,
        vc_obligations=tuple(dict.fromkeys(obligations)),
    )


def extract_stage1_unit_v3(repo_root: Path, rel_path: str, symbol: str) -> ExtractedUnitV2:
    """S3-enabled stage1 real-source extractor covering recursive type-graph modal facts."""
    return extract_stage1_unit_v2(repo_root, rel_path, symbol, enable_s3_type_graph=True)
