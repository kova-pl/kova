#!/usr/bin/env python3
"""Typed verification-condition backends for RFC-0012.

This module deliberately has no dependency on a Python SMT solver.  The Z3
backend drives the command-line binary as a subprocess and treats its complete
stdout/stderr/exit-status tuple as untrusted solver evidence.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any


VC_VERSION = 1
RESULT_VERSION = 1

PROGRAM_SCOPE = "program"
TRACE_SCOPE = "trace"
ALLOWED_SCOPES = frozenset({PROGRAM_SCOPE, TRACE_SCOPE})

ALLOWED_SORTS = frozenset({"Int", "Bool"})
ALLOWED_BASES = frozenset(
    {"semantics", "path", "contract", "proved", "observation"}
)

ALLOWED_STATUSES = frozenset(
    {
        "proved",
        "countermodel",
        "witness",
        "no_witness_within_bound",
        "infeasible",
        "unknown",
        "unsupported",
        "error",
    }
)

ZERO_EXIT_STATUSES = frozenset({"proved", "no_witness_within_bound"})
ONE_EXIT_STATUSES = frozenset({"countermodel", "witness"})
TWO_EXIT_STATUSES = frozenset({"infeasible", "unknown", "unsupported"})

SUPPORTED_PROFILES = frozenset({"QF_LIA"})

_VC_KEYS = frozenset(
    {
        "version",
        "id",
        "scope",
        "profile",
        "origin",
        "symbols",
        "premises",
        "goal",
        "bound",
    }
)
_PREMISE_KEYS = frozenset({"id", "basis", "ref", "expr"})
_DECIMAL_RE = re.compile(r"-?[0-9]+\Z")

Expr = tuple[Any, ...]


class VCValidationError(ValueError):
    """A stable, path-aware error raised for malformed VCV1 records."""

    def __init__(self, message: str, path: str = "$") -> None:
        self.message = message
        self.path = path
        super().__init__(f"{path}: {message}")

    def as_dict(self) -> dict[str, str]:
        return {"path": self.path, "message": self.message}


class DuplicateJSONKeyError(VCValidationError):
    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__(f"duplicate JSON object key {key!r}", "$")


@dataclass(frozen=True)
class Premise:
    id: str
    basis: str
    ref: Any
    expr: Expr


@dataclass(frozen=True)
class ValidatedVC:
    """A VCV1 whose schema, references, and expression sorts are checked."""

    version: int
    id: str
    scope: str
    profile: str
    origin: Mapping[str, Any]
    symbols: Mapping[str, str]
    premises: tuple[Premise, ...]
    goal: Expr
    bound: Any

    @property
    def normalized_profile(self) -> str:
        return str(self.profile).upper().replace("-", "_")


def _fail(message: str, path: str = "$") -> None:
    raise VCValidationError(message, path)


def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise DuplicateJSONKeyError(key)
        result[key] = value
    return result


def loads_json_strict(text: str) -> Any:
    """Parse JSON while rejecting duplicate object keys.

    Python's default decoder silently keeps the last duplicate key, which would
    violate VCV1's unique-symbol and unique-premise-ID requirements.
    """

    try:
        return json.loads(text, object_pairs_hook=_reject_duplicate_pairs)
    except DuplicateJSONKeyError:
        raise
    except json.JSONDecodeError as exc:
        raise VCValidationError(
            f"invalid JSON: {exc.msg}", f"$[line {exc.lineno}, column {exc.colno}]"
        ) from exc


def _expect_mapping(value: Any, path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        _fail("expected an object", path)
    return value


def _expect_list(value: Any, path: str) -> list[Any]:
    if not isinstance(value, list):
        _fail("expected an array", path)
    return value


def _expect_nonempty_string(value: Any, path: str) -> str:
    if not isinstance(value, str) or not value:
        _fail("expected a non-empty string", path)
    return value


def _check_origin(origin: Any, path: str) -> Mapping[str, Any]:
    origin = _expect_mapping(origin, path)
    if not origin:
        _fail("origin must identify at least one build/input/operation source", path)

    for key in ("build_id", "input_digest"):
        if key in origin and origin[key] is not None:
            _expect_nonempty_string(origin[key], f"{path}.{key}")

    for key in ("operation_ids", "event_ids", "compiler_operation_ids"):
        if key not in origin:
            continue
        values = _expect_list(origin[key], f"{path}.{key}")
        for index, value in enumerate(values):
            _expect_nonempty_string(value, f"{path}.{key}[{index}]")

    return origin


def _check_bound(bound: Any, scope: str, path: str) -> Any:
    if scope == PROGRAM_SCOPE:
        if bound is not None:
            _fail("program-scope VCV1 requires bound to be null", path)
        return None

    if bound is None:
        _fail("trace-scope VCV1 requires an explicit non-empty bound object", path)
    bound = _expect_mapping(bound, path)
    if not bound:
        _fail("trace-scope VCV1 requires an explicit non-empty bound object", path)

    numeric_limits = {
        "max_depth",
        "max_steps",
        "max_events",
        "max_witnesses",
        "max_iterations",
    }
    for key in numeric_limits & set(bound):
        value = bound[key]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            _fail("expected a non-negative integer", f"{path}.{key}")

    if "timeout_ms" in bound:
        value = bound["timeout_ms"]
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            _fail("expected a positive integer", f"{path}.timeout_ms")

    return dict(bound)


def _check_symbols(symbols: Any, path: str) -> dict[str, str]:
    symbols = _expect_mapping(symbols, path)
    checked: dict[str, str] = {}
    for name, sort in symbols.items():
        _expect_nonempty_string(name, path)
        if not isinstance(sort, str) or sort not in ALLOWED_SORTS:
            _fail(
                f"unsupported symbol sort {sort!r}; expected 'Int' or 'Bool'",
                f"{path}.{name}",
            )
        if name in checked:
            _fail(f"duplicate symbol name {name!r}", f"{path}.{name}")
        checked[name] = sort
    return checked


def _literal_int(value: Any, path: str) -> int:
    if not isinstance(value, str) or _DECIMAL_RE.fullmatch(value) is None:
        _fail("expected a decimal integer string", path)
    return int(value, 10)


def _mul_const_coefficient(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and _DECIMAL_RE.fullmatch(value) is not None:
        return int(value, 10)
    if (
        isinstance(value, (list, tuple))
        and len(value) == 2
        and value[0] == "int"
    ):
        return _literal_int(value[1], "$")
    return None


def _check_expr(
    value: Any,
    symbols: Mapping[str, str],
    path: str,
) -> tuple[str, Expr]:
    if not isinstance(value, (list, tuple)):
        _fail("expression must be an array", path)
    if not value:
        _fail("empty expression array", path)

    op = value[0]
    if not isinstance(op, str):
        _fail("expression operator must be a string", f"{path}[0]")

    if op == "v":
        if len(value) != 2:
            _fail("'v' expects exactly 1 argument", path)
        name = value[1]
        if not isinstance(name, str) or name not in symbols:
            _fail(f"unresolved symbol reference {name!r}", f"{path}[1]")
        return symbols[name], ("v", name)

    if op == "int":
        if len(value) != 2:
            _fail("'int' expects exactly 1 argument", path)
        number = _literal_int(value[1], f"{path}[1]")
        return "Int", ("int", str(number))

    if op == "bool":
        if len(value) != 2:
            _fail("'bool' expects exactly 1 argument", path)
        if type(value[1]) is not bool:
            _fail("expected a JSON boolean", f"{path}[1]")
        return "Bool", ("bool", value[1])

    if op == "not":
        if len(value) != 2:
            _fail("'not' expects exactly 1 argument", path)
        operand_sort, operand = _check_expr(value[1], symbols, f"{path}[1]")
        if operand_sort != "Bool":
            _fail("'not' requires a Bool operand", f"{path}[1]")
        return "Bool", ("not", operand)

    if op == "ite":
        if len(value) != 4:
            _fail("'ite' expects exactly 3 arguments", path)
        cond_sort, cond = _check_expr(value[1], symbols, f"{path}[1]")
        then_sort, then_expr = _check_expr(value[2], symbols, f"{path}[2]")
        else_sort, else_expr = _check_expr(value[3], symbols, f"{path}[3]")
        if cond_sort != "Bool":
            _fail("'ite' condition must be Bool", f"{path}[1]")
        if then_sort != else_sort:
            _fail(
                f"'ite' branch sort mismatch ({then_sort} vs {else_sort})",
                path,
            )
        return then_sort, ("ite", cond, then_expr, else_expr)

    if op == "mul_const":
        if len(value) != 3:
            _fail("'mul_const' expects exactly 2 arguments", path)

        first_coefficient = _mul_const_coefficient(value[1])
        if first_coefficient is not None:
            coefficient = first_coefficient
            operand_path = f"{path}[2]"
            operand_value = value[2]
        else:
            second_coefficient = _mul_const_coefficient(value[2])
            if second_coefficient is None:
                _fail(
                    "'mul_const' requires one integer literal coefficient",
                    path,
                )
            coefficient = second_coefficient
            operand_path = f"{path}[1]"
            operand_value = value[1]

        operand_sort, operand = _check_expr(
            operand_value, symbols, operand_path
        )
        if operand_sort != "Int":
            _fail("'mul_const' requires an Int operand", operand_path)
        return "Int", ("mul_const", coefficient, operand)

    binary_bool = {"and", "or", "implies"}
    binary_int = {"lt", "le", "add", "sub"}
    binary_compare = {"eq"}
    binary = binary_bool | binary_int | binary_compare
    if op in binary:
        if len(value) != 3:
            _fail(f"{op!r} expects exactly 2 arguments", path)
        left_sort, left = _check_expr(value[1], symbols, f"{path}[1]")
        right_sort, right = _check_expr(value[2], symbols, f"{path}[2]")

        if op in binary_bool:
            if left_sort != "Bool" or right_sort != "Bool":
                _fail(f"{op!r} requires Bool operands", path)
            return "Bool", (op, left, right)

        if op in binary_int:
            if left_sort != "Int" or right_sort != "Int":
                _fail(f"{op!r} requires Int operands", path)
            return ("Bool" if op in {"lt", "le"} else "Int"), (op, left, right)

        if left_sort != right_sort:
            _fail(
                f"'eq' sort mismatch ({left_sort} vs {right_sort})",
                path,
            )
        return "Bool", (op, left, right)

    if op == "in_bounds":
        if len(value) != 3:
            _fail("'in_bounds' expects exactly 2 arguments", path)
        i_sort, i_expr = _check_expr(value[1], symbols, f"{path}[1]")
        len_sort, len_expr = _check_expr(value[2], symbols, f"{path}[2]")
        if i_sort != "Int" or len_sort != "Int":
            _fail("'in_bounds' requires Int arguments", path)
        return "Bool", ("in_bounds", i_expr, len_expr)

    if op == "in_slice":
        if len(value) != 4:
            _fail("'in_slice' expects exactly 3 arguments", path)
        lo_sort, lo_expr = _check_expr(value[1], symbols, f"{path}[1]")
        hi_sort, hi_expr = _check_expr(value[2], symbols, f"{path}[2]")
        len_sort, len_expr = _check_expr(value[3], symbols, f"{path}[3]")
        if lo_sort != "Int" or hi_sort != "Int" or len_sort != "Int":
            _fail("'in_slice' requires Int arguments", path)
        return "Bool", ("in_slice", lo_expr, hi_expr, len_expr)

    _fail(f"unknown operator {op!r}", f"{path}[0]")


def _check_premises(
    premises: Any,
    scope: str,
    symbols: Mapping[str, str],
    path: str,
) -> tuple[Premise, ...]:
    premises = _expect_list(premises, path)
    checked: list[Premise] = []
    seen_ids: set[str] = set()

    for index, raw_premise in enumerate(premises):
        premise_path = f"{path}[{index}]"
        raw_premise = _expect_mapping(raw_premise, premise_path)

        missing = _PREMISE_KEYS - set(raw_premise)
        if missing:
            _fail(
                f"missing required premise field(s): {', '.join(sorted(missing))}",
                premise_path,
            )
        unknown = set(raw_premise) - _PREMISE_KEYS
        if unknown:
            _fail(
                f"unknown premise field(s): {', '.join(sorted(unknown))}",
                premise_path,
            )

        premise_id = _expect_nonempty_string(
            raw_premise["id"], f"{premise_path}.id"
        )
        if premise_id in seen_ids:
            _fail(f"duplicate premise id {premise_id!r}", f"{premise_path}.id")
        seen_ids.add(premise_id)

        basis = raw_premise["basis"]
        if not isinstance(basis, str) or basis not in ALLOWED_BASES:
            _fail(
                f"unknown premise basis {basis!r}",
                f"{premise_path}.basis",
            )
        if basis == "observation" and scope == PROGRAM_SCOPE:
            _fail(
                "observation premises are only legal in trace scope",
                f"{premise_path}.basis",
            )

        ref = raw_premise["ref"]
        if basis == "proved" and not _has_validated_dependency(ref):
            _fail(
                "a 'proved' premise requires a non-empty validated dependency ref",
                f"{premise_path}.ref",
            )

        expr_sort, expr = _check_expr(
            raw_premise["expr"], symbols, f"{premise_path}.expr"
        )
        if expr_sort != "Bool":
            _fail("premise expression must be Bool", f"{premise_path}.expr")

        checked.append(
            Premise(id=premise_id, basis=basis, ref=ref, expr=expr)
        )

    return tuple(checked)


def _has_validated_dependency(ref: Any) -> bool:
    if isinstance(ref, str):
        return bool(ref)
    if isinstance(ref, Mapping):
        return bool(ref)
    if isinstance(ref, (list, tuple)):
        return bool(ref)
    return False


def validate_vc(vc: Any) -> ValidatedVC:
    """Validate a raw VCV1 object and return its typed representation.

    Invalid records raise :class:`VCValidationError`.  Callers that need a
    ``ResultV1(status="error")`` should use :func:`validation_error_result`.
    """

    vc = _expect_mapping(vc, "$")

    missing = _VC_KEYS - set(vc)
    if missing:
        _fail(f"missing required field(s): {', '.join(sorted(missing))}")
    unknown = set(vc) - _VC_KEYS
    if unknown:
        _fail(f"unknown top-level field(s): {', '.join(sorted(unknown))}")

    version = vc["version"]
    if type(version) is not int or version != VC_VERSION:
        _fail("version must be the integer 1", "$.version")

    vc_id = _expect_nonempty_string(vc["id"], "$.id")

    scope = vc["scope"]
    if not isinstance(scope, str) or scope not in ALLOWED_SCOPES:
        _fail("scope must be 'program' or 'trace'", "$.scope")

    profile = _expect_nonempty_string(vc["profile"], "$.profile")
    origin = _check_origin(vc["origin"], "$.origin")
    symbols = _check_symbols(vc["symbols"], "$.symbols")
    premises = _check_premises(
        vc["premises"], scope, symbols, "$.premises"
    )

    goal_sort, goal = _check_expr(vc["goal"], symbols, "$.goal")
    if goal_sort != "Bool":
        _fail("goal expression must be Bool", "$.goal")

    bound = _check_bound(vc["bound"], scope, "$.bound")

    return ValidatedVC(
        version=VC_VERSION,
        id=vc_id,
        scope=scope,
        profile=profile,
        origin=origin,
        symbols=symbols,
        premises=premises,
        goal=goal,
        bound=bound,
    )


def make_result(
    vc_id: str,
    scope: str,
    status: str,
    reason: str,
    evidence: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a schema-valid ResultV1 record."""

    if not isinstance(vc_id, str) or not vc_id:
        raise ValueError("vc_id must be a non-empty string")
    if scope not in ALLOWED_SCOPES:
        raise ValueError(f"invalid result scope {scope!r}")
    if status not in ALLOWED_STATUSES:
        raise ValueError(f"invalid result status {status!r}")
    if status == "proved" and scope != PROGRAM_SCOPE:
        raise ValueError("'proved' is legal only in program scope")
    if not isinstance(reason, str) or not reason:
        raise ValueError("reason must be a non-empty string")

    return {
        "version": RESULT_VERSION,
        "vc_id": vc_id,
        "scope": scope,
        "status": status,
        "reason": reason,
        "evidence": dict(evidence or {}),
    }


def _fallback_result_identity(
    raw_vc: Any,
    fallback_vc_id: str | None,
) -> tuple[str, str]:
    vc_id = fallback_vc_id or "<invalid>"
    scope = PROGRAM_SCOPE
    if isinstance(raw_vc, Mapping):
        raw_id = raw_vc.get("id")
        if isinstance(raw_id, str) and raw_id:
            vc_id = raw_id
        raw_scope = raw_vc.get("scope")
        if raw_scope in ALLOWED_SCOPES:
            scope = raw_scope
    return vc_id, scope


def validation_error_result(
    raw_vc: Any,
    error: VCValidationError | str,
    *,
    fallback_vc_id: str | None = None,
) -> dict[str, Any]:
    """Translate a validation failure into ResultV1(status='error')."""

    vc_id, scope = _fallback_result_identity(raw_vc, fallback_vc_id)
    if isinstance(error, VCValidationError):
        detail = error.as_dict()
        reason = f"invalid VCV1: {error}"
    else:
        detail = {"path": "$", "message": str(error)}
        reason = f"invalid VCV1: {error}"
    return make_result(
        vc_id,
        scope,
        "error",
        reason,
        {"kind": "validation", "errors": [detail]},
    )


def result_exit_code(status: str) -> int:
    if status in ZERO_EXIT_STATUSES:
        return 0
    if status in ONE_EXIT_STATUSES:
        return 1
    if status in TWO_EXIT_STATUSES:
        return 2
    if status == "error":
        return 3
    raise ValueError(f"unknown result status {status!r}")


def aggregate_exit_code(results: Sequence[Mapping[str, Any]]) -> int:
    """Apply RFC-0012 batch precedence: error > witness > unknown > proof."""

    codes = {result_exit_code(str(result["status"])) for result in results}
    for code in (3, 1, 2, 0):
        if code in codes:
            return code
    return 0
