#!/usr/bin/env python3
"""Lexer, recursive-descent parser, and typechecker for typed contracts (TRV-R3 / KOV-845)."""

from __future__ import annotations

from dataclasses import dataclass

from research.trv_formal_verif.r3_contract_ast.contract_ast import (
    BinaryOp,
    BoolLit,
    ClauseKind,
    ContractClause,
    ContractDiagnostic,
    ContractType,
    Expr,
    FunctionContract,
    IntLit,
    PureCall,
    ResultRef,
    SourceSpan,
    UnaryOp,
    VarRef,
)

# Built-in pure specification predicates (never side-effecting runtime calls)
PURE_SPEC_SIGNATURES: dict[str, tuple[tuple[ContractType, ...], ContractType]] = {
    "AllowedRefSubtype": ((ContractType.I64, ContractType.I64), ContractType.BOOL),
    "SpecAdaptRef": ((ContractType.I64, ContractType.I64), ContractType.I64),
    "to_math": ((ContractType.I64,), ContractType.MATH_INT),
}

UNSUPPORTED_KEYWORDS = frozenset({"forall", "exists", "old", "unsafe", "mut"})


@dataclass(frozen=True)
class Token:
    kind: str
    text: str
    col: int
    end_col: int


class ContractParseError(Exception):
    def __init__(self, diag: ContractDiagnostic) -> None:
        super().__init__(f"{diag.code}: {diag.message}")
        self.diag = diag


def tokenize(src: str, file: str, line: int) -> list[Token]:
    tokens: list[Token] = []
    i = 0
    n = len(src)
    while i < n:
        ch = src[i]
        if ch.isspace():
            i += 1
            continue
        start = i
        # Multi-char operators
        for op in ("<==>", "==>", "&&", "||", "==", "!=", "<=", ">="):
            if src.startswith(op, i):
                tokens.append(Token("OP", op, start + 1, start + len(op) + 1))
                i += len(op)
                break
        else:
            if ch in "+-<>!(),":
                kind = ch if ch in "()," else "OP"
                tokens.append(Token(kind, ch, start + 1, start + 2))
                i += 1
            elif ch.isdigit():
                while i < n and src[i].isdigit():
                    i += 1
                tokens.append(Token("INT", src[start:i], start + 1, i + 1))
            elif ch.isalpha() or ch == "_":
                while i < n and (src[i].isalnum() or src[i] == "_"):
                    i += 1
                word = src[start:i]
                if word in UNSUPPORTED_KEYWORDS:
                    raise ContractParseError(
                        ContractDiagnostic(
                            "E_UNSUPPORTED_EXPR",
                            SourceSpan(file, line, start + 1, i + 1),
                            f"unsupported contract construct '{word}' in minimal PoC fragment",
                        )
                    )
                tokens.append(Token("IDENT", word, start + 1, i + 1))
            else:
                raise ContractParseError(
                    ContractDiagnostic(
                        "E_UNSUPPORTED_EXPR",
                        SourceSpan(file, line, start + 1, start + 2),
                        f"unexpected character '{ch}' in contract expression",
                    )
                )
    tokens.append(Token("EOF", "", n + 1, n + 1))
    return tokens


class _Parser:
    def __init__(self, tokens: list[Token], file: str, line: int) -> None:
        self.tokens = tokens
        self.pos = 0
        self.file = file
        self.line = line

    def peek(self) -> Token:
        return self.tokens[self.pos]

    def eat(self, expected_kind: str | None = None, expected_text: str | None = None) -> Token:
        tok = self.peek()
        if expected_kind and tok.kind != expected_kind:
            raise ContractParseError(
                ContractDiagnostic(
                    "E_SYNTAX",
                    SourceSpan(self.file, self.line, tok.col, tok.end_col),
                    f"expected {expected_kind}, got '{tok.text}'",
                )
            )
        if expected_text and tok.text != expected_text:
            raise ContractParseError(
                ContractDiagnostic(
                    "E_SYNTAX",
                    SourceSpan(self.file, self.line, tok.col, tok.end_col),
                    f"expected '{expected_text}', got '{tok.text}'",
                )
            )
        self.pos += 1
        return tok

    def parse(self) -> Expr:
        expr = self.parse_iff()
        if self.peek().kind != "EOF":
            tok = self.peek()
            raise ContractParseError(
                ContractDiagnostic(
                    "E_SYNTAX",
                    SourceSpan(self.file, self.line, tok.col, tok.end_col),
                    f"unexpected trailing token '{tok.text}'",
                )
            )
        return expr

    def parse_iff(self) -> Expr:
        left = self.parse_implies()
        while self.peek().kind == "OP" and self.peek().text == "<==>":
            op = self.eat().text
            right = self.parse_implies()
            left = BinaryOp(span=SourceSpan(self.file, self.line, left.span.col, right.span.end_col), op=op, left=left, right=right)
        return left

    def parse_implies(self) -> Expr:
        left = self.parse_or()
        if self.peek().kind == "OP" and self.peek().text == "==>":
            op = self.eat().text
            right = self.parse_implies()
            return BinaryOp(span=SourceSpan(self.file, self.line, left.span.col, right.span.end_col), op=op, left=left, right=right)
        return left

    def parse_or(self) -> Expr:
        left = self.parse_and()
        while self.peek().kind == "OP" and self.peek().text == "||":
            op = self.eat().text
            right = self.parse_and()
            left = BinaryOp(span=SourceSpan(self.file, self.line, left.span.col, right.span.end_col), op=op, left=left, right=right)
        return left

    def parse_and(self) -> Expr:
        left = self.parse_cmp()
        while self.peek().kind == "OP" and self.peek().text == "&&":
            op = self.eat().text
            right = self.parse_cmp()
            left = BinaryOp(span=SourceSpan(self.file, self.line, left.span.col, right.span.end_col), op=op, left=left, right=right)
        return left

    def parse_cmp(self) -> Expr:
        left = self.parse_add()
        if self.peek().kind == "OP" and self.peek().text in ("==", "!=", "<", "<=", ">", ">="):
            op = self.eat().text
            right = self.parse_add()
            return BinaryOp(span=SourceSpan(self.file, self.line, left.span.col, right.span.end_col), op=op, left=left, right=right)
        return left

    def parse_add(self) -> Expr:
        left = self.parse_unary()
        while self.peek().kind == "OP" and self.peek().text in ("+", "-"):
            op = self.eat().text
            right = self.parse_unary()
            left = BinaryOp(span=SourceSpan(self.file, self.line, left.span.col, right.span.end_col), op=op, left=left, right=right)
        return left

    def parse_unary(self) -> Expr:
        if self.peek().kind == "OP" and self.peek().text in ("!", "-"):
            tok = self.eat()
            operand = self.parse_unary()
            return UnaryOp(span=SourceSpan(self.file, self.line, tok.col, operand.span.end_col), op=tok.text, operand=operand)
        return self.parse_primary()

    def parse_primary(self) -> Expr:
        tok = self.peek()
        if tok.kind == "(":
            self.eat("(")
            inner = self.parse_iff()
            self.eat(")")
            return inner
        if tok.kind == "INT":
            self.eat()
            return IntLit(span=SourceSpan(self.file, self.line, tok.col, tok.end_col), value=int(tok.text))
        if tok.kind == "IDENT":
            self.eat()
            if tok.text in ("true", "false"):
                return BoolLit(span=SourceSpan(self.file, self.line, tok.col, tok.end_col), value=(tok.text == "true"))
            if tok.text == "result":
                return ResultRef(span=SourceSpan(self.file, self.line, tok.col, tok.end_col))
            if self.peek().kind == "(":
                self.eat("(")
                args: list[Expr] = []
                if self.peek().kind != ")":
                    args.append(self.parse_iff())
                    while self.peek().kind == ",":
                        self.eat(",")
                        args.append(self.parse_iff())
                end_tok = self.eat(")")
                return PureCall(
                    span=SourceSpan(self.file, self.line, tok.col, end_tok.end_col),
                    callee=tok.text,
                    args=tuple(args),
                )
            return VarRef(span=SourceSpan(self.file, self.line, tok.col, tok.end_col), name=tok.text)
        raise ContractParseError(
            ContractDiagnostic(
                "E_SYNTAX",
                SourceSpan(self.file, self.line, tok.col, tok.end_col),
                f"unexpected token '{tok.text}'",
            )
        )


def _typecheck_expr(
    expr: Expr,
    kind: ClauseKind,
    env: dict[str, ContractType],
    return_type: ContractType,
    pure_specs: dict[str, tuple[tuple[ContractType, ...], ContractType]],
    diags: list[ContractDiagnostic],
) -> Expr:
    if isinstance(expr, BoolLit):
        return BoolLit(span=expr.span, ty=ContractType.BOOL, value=expr.value)
    if isinstance(expr, IntLit):
        return IntLit(span=expr.span, ty=ContractType.I64, value=expr.value)
    if isinstance(expr, ResultRef):
        if kind != ClauseKind.ENSURES:
            diags.append(
                ContractDiagnostic(
                    "E_RESULT_OUT_OF_ENSURES",
                    expr.span,
                    f"'result' is only valid in @ensures, not @{kind.value}",
                )
            )
        return ResultRef(span=expr.span, ty=return_type)
    if isinstance(expr, VarRef):
        if expr.name not in env:
            diags.append(
                ContractDiagnostic(
                    "E_UNKNOWN_SYMBOL",
                    expr.span,
                    f"unknown symbol '{expr.name}' in contract",
                )
            )
            return VarRef(span=expr.span, ty=ContractType.I64, name=expr.name)
        return VarRef(span=expr.span, ty=env[expr.name], name=expr.name)
    if isinstance(expr, UnaryOp):
        inner = _typecheck_expr(expr.operand, kind, env, return_type, pure_specs, diags)
        if expr.op == "!":
            if inner.ty != ContractType.BOOL:
                diags.append(ContractDiagnostic("E_TYPE_MISMATCH", expr.span, f"'!' requires bool, got {inner.ty}"))
            return UnaryOp(span=expr.span, ty=ContractType.BOOL, op=expr.op, operand=inner)
        if expr.op == "-":
            if inner.ty not in (ContractType.I64, ContractType.MATH_INT):
                diags.append(ContractDiagnostic("E_TYPE_MISMATCH", expr.span, f"unary '-' requires signed int, got {inner.ty}"))
            return UnaryOp(span=expr.span, ty=inner.ty, op=expr.op, operand=inner)
    if isinstance(expr, BinaryOp):
        lhs = _typecheck_expr(expr.left, kind, env, return_type, pure_specs, diags)
        rhs = _typecheck_expr(expr.right, kind, env, return_type, pure_specs, diags)
        if expr.op in ("&&", "||", "==>", "<==>"):
            if lhs.ty != ContractType.BOOL or rhs.ty != ContractType.BOOL:
                diags.append(ContractDiagnostic("E_TYPE_MISMATCH", expr.span, f"'{expr.op}' requires bool operands"))
            return BinaryOp(span=expr.span, ty=ContractType.BOOL, op=expr.op, left=lhs, right=rhs)
        if expr.op in ("==", "!="):
            if lhs.ty != rhs.ty:
                diags.append(
                    ContractDiagnostic(
                        "E_TYPE_MISMATCH",
                        expr.span,
                        f"'{expr.op}' operand mismatch: {lhs.ty} vs {rhs.ty} (use to_math() for MathInt projection)",
                    )
                )
            return BinaryOp(span=expr.span, ty=ContractType.BOOL, op=expr.op, left=lhs, right=rhs)
        if expr.op in ("<", "<=", ">", ">="):
            if lhs.ty != rhs.ty or lhs.ty not in (ContractType.I64, ContractType.U64, ContractType.MATH_INT):
                diags.append(
                    ContractDiagnostic(
                        "E_TYPE_MISMATCH",
                        expr.span,
                        f"'{expr.op}' requires matching numeric types, got {lhs.ty} vs {rhs.ty}",
                    )
                )
            return BinaryOp(span=expr.span, ty=ContractType.BOOL, op=expr.op, left=lhs, right=rhs)
        if expr.op in ("+", "-"):
            if lhs.ty != rhs.ty or lhs.ty not in (ContractType.I64, ContractType.U64, ContractType.MATH_INT):
                diags.append(
                    ContractDiagnostic(
                        "E_TYPE_MISMATCH",
                        expr.span,
                        f"'{expr.op}' requires matching numeric types, got {lhs.ty} vs {rhs.ty}",
                    )
                )
            return BinaryOp(span=expr.span, ty=lhs.ty, op=expr.op, left=lhs, right=rhs)
    if isinstance(expr, PureCall):
        checked_args = tuple(_typecheck_expr(a, kind, env, return_type, pure_specs, diags) for a in expr.args)
        if expr.callee not in pure_specs:
            diags.append(
                ContractDiagnostic(
                    "E_IMPURE_OR_UNKNOWN_CALL",
                    expr.span,
                    f"callee '{expr.callee}' is not a registered @pure_spec predicate",
                )
            )
            return PureCall(span=expr.span, ty=ContractType.BOOL, callee=expr.callee, args=checked_args)
        param_tys, ret_ty = pure_specs[expr.callee]
        if len(checked_args) != len(param_tys):
            diags.append(
                ContractDiagnostic(
                    "E_ARITY_MISMATCH",
                    expr.span,
                    f"'{expr.callee}' expects {len(param_tys)} args, got {len(checked_args)}",
                )
            )
        else:
            for idx, (arg, expected_ty) in enumerate(zip(checked_args, param_tys)):
                if arg.ty != expected_ty:
                    diags.append(
                        ContractDiagnostic(
                            "E_TYPE_MISMATCH",
                            arg.span,
                            f"arg {idx} of '{expr.callee}' expects {expected_ty}, got {arg.ty}",
                        )
                    )
        return PureCall(span=expr.span, ty=ret_ty, callee=expr.callee, args=checked_args)
    raise ValueError(f"Unhandled expr: {expr}")


def parse_and_check_contract(
    symbol: str,
    params: dict[str, ContractType],
    return_type: ContractType,
    raw_clauses: list[tuple[ClauseKind, str, int, str | None]],
    file: str = "<contract>",
    extra_pure_specs: dict[str, tuple[tuple[ContractType, ...], ContractType]] | None = None,
) -> tuple[FunctionContract | None, list[ContractDiagnostic]]:
    """Parse and typecheck a function's contract clauses with full diagnostics."""
    diags: list[ContractDiagnostic] = []
    if "result" in params:
        diags.append(
            ContractDiagnostic(
                "E_SHADOWING_RESULT",
                SourceSpan(file, 1, 1, 7),
                "parameter name 'result' shadows reserved @ensures return binding",
            )
        )
    pure_specs = dict(PURE_SPEC_SIGNATURES)
    if extra_pure_specs:
        pure_specs.update(extra_pure_specs)

    typed_clauses: list[ContractClause] = []
    for kind, text, line, loop_id in raw_clauses:
        try:
            tokens = tokenize(text, file, line)
            ast = _Parser(tokens, file, line).parse()
        except ContractParseError as exc:
            diags.append(exc.diag)
            continue
        typed = _typecheck_expr(ast, kind, params, return_type, pure_specs, diags)
        if kind == ClauseKind.DECREASES:
            if typed.ty not in (ContractType.I64, ContractType.U64, ContractType.MATH_INT):
                diags.append(
                    ContractDiagnostic(
                        "E_TYPE_MISMATCH",
                        typed.span,
                        f"@decreases requires integer measure, got {typed.ty}",
                    )
                )
        else:
            if typed.ty != ContractType.BOOL:
                diags.append(
                    ContractDiagnostic(
                        "E_TYPE_MISMATCH",
                        typed.span,
                        f"@{kind.value} requires bool expression, got {typed.ty}",
                    )
                )
        typed_clauses.append(ContractClause(kind=kind, expr=typed, span=typed.span, loop_id=loop_id))

    if diags:
        return None, diags
    return (
        FunctionContract(
            symbol=symbol,
            params=dict(params),
            return_type=return_type,
            clauses=tuple(typed_clauses),
        ),
        [],
    )
