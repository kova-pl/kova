#!/usr/bin/env python3
"""Extract real Kovar functions from stage1/*.keel into Verification IR with explicit coverage tracking (TRV-R4 / KOV-846).

Strict rules:
- Parses actual source files from the repository; never substitutes a hand-written copy.
- Records source_sha256, symbol, line span, IR digest, and per-construct coverage.
- Any unmodeled call, loop, or mutation marks coverage incomplete and status='unsupported' (never silently skipped).
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class CoverageRecord:
    supported_ops: tuple[str, ...]
    unmodeled_constructs: tuple[str, ...]
    complete: bool


@dataclass(frozen=True)
class ExtractedFunction:
    symbol: str
    source_file: str
    line_start: int
    line_end: int
    source_sha256: str
    params: dict[str, str]
    return_type: str
    raw_body: str
    ir: dict[str, Any] | None
    coverage: CoverageRecord
    semantic_profile: str = "trv.scalar_enum.v1"

    def ir_digest(self) -> str:
        payload = {
            "symbol": self.symbol,
            "source_sha256": self.source_sha256,
            "params": self.params,
            "return_type": self.return_type,
            "ir": self.ir,
            "coverage_complete": self.coverage.complete,
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


def load_hir_constants(repo_root: Path) -> dict[str, int]:
    """Read real `const HIR_REF_*: i64 = N` definitions directly from stage1/hir.keel."""
    hir_path = repo_root / "stage1/hir.keel"
    consts: dict[str, int] = {}
    pat = re.compile(r"^\s*const\s+(HIR_[A-Z0-9_]+)\s*:\s*i64\s*=\s*(-?\d+)\s*$")
    for line in hir_path.read_text(encoding="utf-8").splitlines():
        m = pat.match(line)
        if m:
            consts[m.group(1)] = int(m.group(2))
    return consts


def _locate_fn_slice(source_text: str, symbol: str) -> tuple[int, int, str, str, str]:
    """Locate `fn <symbol>(...) -> <ret> { ... }` by balanced braces and return line span & raw parts."""
    lines = source_text.splitlines()
    header_pat = re.compile(rf"^\s*fn\s+{re.escape(symbol)}\s*\(([^)]*)\)\s*(?:->\s*([A-Za-z0-9_\[\]]+))?\s*\{{")
    start_idx = -1
    params_raw = ""
    ret_type = "void"
    for idx, line in enumerate(lines):
        m = header_pat.match(line)
        if m:
            start_idx = idx
            params_raw = m.group(1).strip()
            ret_type = (m.group(2) or "void").strip()
            break
    if start_idx < 0:
        raise KeyError(f"Function '{symbol}' not found")

    depth = 0
    end_idx = start_idx
    for idx in range(start_idx, len(lines)):
        for ch in lines[idx]:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
        if depth == 0:
            end_idx = idx
            break
    body_lines = lines[start_idx + 1 : end_idx]
    return start_idx + 1, end_idx + 1, params_raw, ret_type, "\n".join(body_lines)


def _tokenize_expr(expr: str) -> list[str]:
    pat = re.compile(r"\s*(==|!=|<=|>=|&&|\|\||[()<>!+\-]|-?\d+|[A-Za-z_][A-Za-z0-9_]*|.)")
    toks = [m.group(1) for m in pat.finditer(expr) if m.group(1).strip()]
    return toks


class _ExprParser:
    def __init__(self, toks: list[str], consts: dict[str, int], params: set[str], unmodeled: list[str]) -> None:
        self.toks = toks
        self.pos = 0
        self.consts = consts
        self.params = params
        self.unmodeled = unmodeled

    def peek(self) -> str | None:
        return self.toks[self.pos] if self.pos < len(self.toks) else None

    def eat(self, expected: str | None = None) -> str:
        tok = self.peek()
        if tok is None:
            self.unmodeled.append("unexpected_eof_in_expr")
            return ""
        if expected is not None and tok != expected:
            self.unmodeled.append(f"expected_{expected}_got_{tok}")
        self.pos += 1
        return tok

    def parse(self) -> dict[str, Any]:
        node = self.parse_or()
        if self.peek() is not None:
            self.unmodeled.append(f"trailing_token:{self.peek()}")
        return node

    def parse_or(self) -> dict[str, Any]:
        left = self.parse_and()
        while self.peek() == "||":
            self.eat("||")
            left = {"op": "or", "left": left, "right": self.parse_and()}
        return left

    def parse_and(self) -> dict[str, Any]:
        left = self.parse_cmp()
        while self.peek() == "&&":
            self.eat("&&")
            left = {"op": "and", "left": left, "right": self.parse_cmp()}
        return left

    def parse_cmp(self) -> dict[str, Any]:
        left = self.parse_primary()
        if self.peek() in ("==", "!=", "<", "<=", ">", ">="):
            op = self.eat()
            right = self.parse_primary()
            return {"op": op, "left": left, "right": right}
        return left

    def parse_primary(self) -> dict[str, Any]:
        tok = self.peek()
        if tok == "(":
            self.eat("(")
            inner = self.parse_or()
            self.eat(")")
            return inner
        if tok == "!":
            self.eat("!")
            return {"op": "not", "arg": self.parse_primary()}
        if tok is None:
            self.unmodeled.append("empty_primary")
            return {"op": "const_int", "value": 0}
        self.eat()
        if tok in ("true", "false"):
            return {"op": "const_bool", "value": tok == "true"}
        if re.fullmatch(r"-?\d+", tok):
            return {"op": "const_int", "value": int(tok)}
        if tok in self.consts:
            return {"op": "const_int", "value": self.consts[tok], "const_name": tok}
        if tok in self.params:
            return {"op": "var", "name": tok}
        self.unmodeled.append(f"unknown_or_call_symbol:{tok}")
        return {"op": "unmodeled", "symbol": tok}


def _parse_block_to_ite(
    lines: list[str],
    idx: int,
    consts: dict[str, int],
    params: set[str],
    supported_ops: list[str],
    unmodeled: list[str],
) -> tuple[dict[str, Any] | None, int]:
    """Lower structured `if <cond> { ... }` + `return <expr>` blocks into pure ITE Verification IR."""
    n = len(lines)
    while idx < n:
        line = lines[idx].strip()
        if not line or line.startswith("//"):
            idx += 1
            continue
        if line == "}":
            return None, idx + 1
        if line.startswith("while ") or line.startswith("let ") or "(" in line.split(" ")[0]:
            unmodeled.append(f"unsupported_stmt:{line[:48]}")
            return None, n
        if line.startswith("return "):
            # Join multi-line return expression until balanced parens
            expr_parts = [line[len("return ") :].strip()]
            open_p = expr_parts[0].count("(") - expr_parts[0].count(")")
            idx += 1
            while open_p > 0 and idx < n:
                nxt = lines[idx].strip()
                expr_parts.append(nxt)
                open_p += nxt.count("(") - nxt.count(")")
                idx += 1
            full_expr = " ".join(expr_parts)
            supported_ops.append("return")
            node = _ExprParser(_tokenize_expr(full_expr), consts, params, unmodeled).parse()
            return node, idx
        m_if = re.match(r"^if\s+(.+)\s*\{$", line)
        if m_if:
            supported_ops.append("if")
            cond = _ExprParser(_tokenize_expr(m_if.group(1)), consts, params, unmodeled).parse()
            then_expr, next_idx = _parse_block_to_ite(lines, idx + 1, consts, params, supported_ops, unmodeled)
            while next_idx < n and (not lines[next_idx].strip() or lines[next_idx].strip().startswith("//")):
                next_idx += 1
            if next_idx < n and lines[next_idx].strip() == "}":
                next_idx += 1
            fallthrough_expr, end_idx = _parse_block_to_ite(lines, next_idx, consts, params, supported_ops, unmodeled)
            if then_expr is None:
                unmodeled.append("if_branch_without_return")
                return None, end_idx
            if fallthrough_expr is None:
                # Inner if that may fall through to outer block: wrap partial ITE
                return {"op": "partial_if", "cond": cond, "then": then_expr}, end_idx
            return {"op": "ite", "cond": cond, "then": _resolve_partial_ite(then_expr, fallthrough_expr), "else": fallthrough_expr}, end_idx
        unmodeled.append(f"unrecognized_stmt:{line[:48]}")
        return None, n
    return None, idx


def _resolve_partial_ite(node: dict[str, Any], fallback: dict[str, Any]) -> dict[str, Any]:
    if node.get("op") == "partial_if":
        return {
            "op": "ite",
            "cond": node["cond"],
            "then": _resolve_partial_ite(node["then"], fallback),
            "else": fallback,
        }
    if node.get("op") == "ite":
        resolved_else = _resolve_partial_ite(node["else"], fallback)
        return {
            "op": "ite",
            "cond": node["cond"],
            "then": _resolve_partial_ite(node["then"], resolved_else),
            "else": resolved_else,
        }
    return node


def extract_function_from_keel(repo_root: Path, rel_path: str, symbol: str) -> ExtractedFunction:
    """Extract a real function from `rel_path` inside `repo_root` into Verification IR."""
    full_path = repo_root / rel_path
    src_bytes = full_path.read_bytes()
    source_sha256 = hashlib.sha256(src_bytes).hexdigest()
    source_text = src_bytes.decode("utf-8")

    line_start, line_end, params_raw, ret_type, raw_body = _locate_fn_slice(source_text, symbol)
    params: dict[str, str] = {}
    if params_raw:
        for chunk in params_raw.split(","):
            name, ty = [p.strip() for p in chunk.split(":", 1)]
            params[name] = ty

    consts = load_hir_constants(repo_root)
    supported_ops: list[str] = []
    unmodeled: list[str] = []

    ir, _ = _parse_block_to_ite(raw_body.splitlines(), 0, consts, set(params.keys()), supported_ops, unmodeled)
    if ir is not None and ir.get("op") == "partial_if":
        unmodeled.append("missing_fallthrough_return")
        ir = None

    complete = (ir is not None) and (len(unmodeled) == 0)
    return ExtractedFunction(
        symbol=symbol,
        source_file=rel_path,
        line_start=line_start,
        line_end=line_end,
        source_sha256=source_sha256,
        params=params,
        return_type=ret_type,
        raw_body=raw_body,
        ir=ir if complete else None,
        coverage=CoverageRecord(
            supported_ops=tuple(supported_ops),
            unmodeled_constructs=tuple(unmodeled),
            complete=complete,
        ),
    )
