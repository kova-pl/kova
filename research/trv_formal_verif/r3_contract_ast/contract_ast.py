#!/usr/bin/env python3
"""Typed Contract AST with full source spans, versioned schema, and JSON round-trip (TRV-R3 / KOV-845)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from enum import Enum
from typing import Any

CONTRACT_AST_VERSION = "trv.contract_ast.v1"


class ContractType(str, Enum):
    BOOL = "bool"
    MATH_INT = "math_int"
    I64 = "i64"
    U64 = "u64"


class ClauseKind(str, Enum):
    REQUIRES = "requires"          # caller obligation
    ENSURES = "ensures"            # implementation obligation
    LOOP_INVARIANT = "invariant"   # loop-local induction obligation (init/preserve/exit)
    DECREASES = "decreases"        # independent termination obligation


@dataclass(frozen=True)
class SourceSpan:
    file: str
    line: int
    col: int
    end_col: int

    def to_dict(self) -> dict[str, Any]:
        return {"file": self.file, "line": self.line, "col": self.col, "end_col": self.end_col}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "SourceSpan":
        return cls(file=d["file"], line=d["line"], col=d["col"], end_col=d["end_col"])


@dataclass(frozen=True)
class ContractDiagnostic:
    code: str
    span: SourceSpan
    message: str


@dataclass(frozen=True)
class Expr:
    span: SourceSpan
    ty: ContractType | None = None

    def to_dict(self) -> dict[str, Any]:
        raise NotImplementedError


@dataclass(frozen=True)
class BoolLit(Expr):
    value: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"node": "BoolLit", "value": self.value, "ty": self.ty.value if self.ty else None, "span": self.span.to_dict()}


@dataclass(frozen=True)
class IntLit(Expr):
    value: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"node": "IntLit", "value": self.value, "ty": self.ty.value if self.ty else None, "span": self.span.to_dict()}


@dataclass(frozen=True)
class VarRef(Expr):
    name: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"node": "VarRef", "name": self.name, "ty": self.ty.value if self.ty else None, "span": self.span.to_dict()}


@dataclass(frozen=True)
class ResultRef(Expr):
    def to_dict(self) -> dict[str, Any]:
        return {"node": "ResultRef", "ty": self.ty.value if self.ty else None, "span": self.span.to_dict()}


@dataclass(frozen=True)
class UnaryOp(Expr):
    op: str = ""
    operand: Expr = None  # type: ignore

    def to_dict(self) -> dict[str, Any]:
        return {
            "node": "UnaryOp",
            "op": self.op,
            "operand": self.operand.to_dict(),
            "ty": self.ty.value if self.ty else None,
            "span": self.span.to_dict(),
        }


@dataclass(frozen=True)
class BinaryOp(Expr):
    op: str = ""
    left: Expr = None   # type: ignore
    right: Expr = None  # type: ignore

    def to_dict(self) -> dict[str, Any]:
        return {
            "node": "BinaryOp",
            "op": self.op,
            "left": self.left.to_dict(),
            "right": self.right.to_dict(),
            "ty": self.ty.value if self.ty else None,
            "span": self.span.to_dict(),
        }


@dataclass(frozen=True)
class PureCall(Expr):
    callee: str = ""
    args: tuple[Expr, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "node": "PureCall",
            "callee": self.callee,
            "args": [a.to_dict() for a in self.args],
            "ty": self.ty.value if self.ty else None,
            "span": self.span.to_dict(),
        }


def expr_from_dict(d: dict[str, Any]) -> Expr:
    span = SourceSpan.from_dict(d["span"])
    ty = ContractType(d["ty"]) if d.get("ty") else None
    node = d["node"]
    if node == "BoolLit":
        return BoolLit(span=span, ty=ty, value=bool(d["value"]))
    if node == "IntLit":
        return IntLit(span=span, ty=ty, value=int(d["value"]))
    if node == "VarRef":
        return VarRef(span=span, ty=ty, name=str(d["name"]))
    if node == "ResultRef":
        return ResultRef(span=span, ty=ty)
    if node == "UnaryOp":
        return UnaryOp(span=span, ty=ty, op=str(d["op"]), operand=expr_from_dict(d["operand"]))
    if node == "BinaryOp":
        return BinaryOp(span=span, ty=ty, op=str(d["op"]), left=expr_from_dict(d["left"]), right=expr_from_dict(d["right"]))
    if node == "PureCall":
        return PureCall(span=span, ty=ty, callee=str(d["callee"]), args=tuple(expr_from_dict(a) for a in d["args"]))
    raise ValueError(f"Unknown AST node: {node}")


@dataclass(frozen=True)
class ContractClause:
    kind: ClauseKind
    expr: Expr
    span: SourceSpan
    loop_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "expr": self.expr.to_dict(),
            "span": self.span.to_dict(),
            "loop_id": self.loop_id,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ContractClause":
        return cls(
            kind=ClauseKind(d["kind"]),
            expr=expr_from_dict(d["expr"]),
            span=SourceSpan.from_dict(d["span"]),
            loop_id=d.get("loop_id"),
        )


@dataclass(frozen=True)
class FunctionContract:
    symbol: str
    params: dict[str, ContractType]
    return_type: ContractType
    clauses: tuple[ContractClause, ...]
    contract_version: str = CONTRACT_AST_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_version": self.contract_version,
            "symbol": self.symbol,
            "params": {k: v.value for k, v in self.params.items()},
            "return_type": self.return_type.value,
            "clauses": [c.to_dict() for c in self.clauses],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "FunctionContract":
        return cls(
            symbol=d["symbol"],
            params={k: ContractType(v) for k, v in d["params"].items()},
            return_type=ContractType(d["return_type"]),
            clauses=tuple(ContractClause.from_dict(c) for c in d["clauses"]),
            contract_version=d["contract_version"],
        )

    def digest(self) -> str:
        raw = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()
