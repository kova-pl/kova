#!/usr/bin/env python3
"""Typed verification-condition backends for RFC-0012.

This module deliberately has no dependency on a Python SMT solver.  The Z3
backend drives the command-line binary as a subprocess and treats its complete
stdout/stderr/exit-status tuple as untrusted solver evidence.
"""

from __future__ import annotations

import codecs
import hashlib
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    from . import proof_artifacts
except ImportError:  # pragma: no cover - direct script execution
    import proof_artifacts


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
TWO_EXIT_STATUSES = frozenset({"infeasible", "unsupported"})
THREE_EXIT_STATUSES = frozenset({"unknown", "error"})
INPUT_ERROR_KINDS = frozenset({"validation", "configuration"})

SUPPORTED_PROFILES = frozenset({"QF_LIA"})

DEFAULT_Z3_PATH = "/opt/homebrew/bin/z3"
DEFAULT_TIMEOUT_SECONDS = 10.0
SOLVER_PROBE_TIMEOUT_SECONDS = 2.0

GOAL_ASSERTION_NAME = "rfc12_goal_negated"

_SMT_SIMPLE_SYMBOL_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_SMT_RESERVED_NAMES = frozenset(
    {
        "!",
        "_",
        "and",
        "as",
        "assert",
        "check-sat",
        "declare-const",
        "define-fun",
        "exists",
        "false",
        "forall",
        "get-model",
        "get-unsat-core",
        "=>",
        "ite",
        "let",
        "not",
        "or",
        "set-logic",
        "set-option",
        "true",
        "xor",
        "Int",
        "Bool",
        "rfc12_in_bounds",
        "rfc12_in_slice",
    }
)
_WHY3_SIMPLE_NAME_RE = re.compile(r"[a-z_][A-Za-z0-9_']*\Z")
_WHY3_RESERVED_NAMES = frozenset(
    {
        "as",
        "axiom",
        "bool",
        "by",
        "div",
        "else",
        "end",
        "ensures",
        "epsilon",
        "exists",
        "false",
        "forall",
        "function",
        "ghost",
        "goal",
        "if",
        "in",
        "int",
        "invariant",
        "lemma",
        "let",
        "match",
        "module",
        "not",
        "old",
        "predicate",
        "private",
        "pure",
        "raises",
        "reads",
        "requires",
        "result",
        "then",
        "true",
        "type",
        "use",
        "val",
        "variant",
        "writes",
        "in_bounds",
        "in_slice",
    }
)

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

    if "file_digest" in origin:
        _expect_nonempty_string(origin["file_digest"], f"{path}.file_digest")
    for key in ("operation_ids", "event_ids", "compiler_operation_ids"):
        if key not in origin:
            continue
        values = _expect_list(origin[key], f"{path}.{key}")
        for index, value in enumerate(values):
            _expect_nonempty_string(value, f"{path}.{key}[{index}]")

    return origin


def _validate_shared_vc_contract(vc: Mapping[str, Any]) -> None:
    try:
        proof_artifacts.validate_vc_v1(vc)
    except proof_artifacts.ContractValidationError as exc:
        path, _, message = str(exc).partition(": ")
        raise VCValidationError(message, path) from exc


def _check_bound(bound: Any, scope: str, path: str) -> Any:
    if scope == PROGRAM_SCOPE:
        if bound is not None:
            _fail("program-scope VCV1 requires bound to be null", path)
        return None

    if bound is None:
        _fail("trace-scope VCV1 requires an explicit bound object", path)
    bound = _expect_mapping(bound, path)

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
        if basis == "proved" and (
            not isinstance(ref, str) or not ref
        ):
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


def _conjunctive_terms(expr: Expr) -> tuple[Expr, ...]:
    if expr and expr[0] == "and" and len(expr) == 3:
        return _conjunctive_terms(expr[1]) + _conjunctive_terms(expr[2])
    return (expr,)


def _dependency_premise_requirements(
    dependency: ValidatedVC,
) -> tuple[tuple[int, Premise, Expr], ...]:
    return tuple(
        (index, required, term)
        for index, required in enumerate(dependency.premises)
        for term in _conjunctive_terms(required.expr)
    )


def _check_proof_dependency_context(
    dependency: ValidatedVC,
    checked: ValidatedVC,
    premise: Premise,
    path: str,
) -> None:
    if dependency.id == checked.id:
        _fail("cyclic 'proved' dependency", path)
    if dependency.scope != PROGRAM_SCOPE:
        _fail(
            "a 'proved' premise requires a program-scope dependency",
            path,
        )
    if dependency.normalized_profile != checked.normalized_profile:
        _fail(
            "proof dependency has a different semantic profile",
            path,
        )
    if dict(dependency.symbols) != dict(checked.symbols):
        _fail(
            "proof dependency has a different symbol context",
            path,
        )
    if dependency.origin.get("build_id") != checked.origin.get("build_id"):
        _fail(
            "proof dependency has a different semantic origin",
            path,
        )
    checked_file_digest = checked.origin.get("file_digest")
    dependency_file_digest = dependency.origin.get("file_digest")
    if checked_file_digest is not None or dependency_file_digest is not None:
        if checked_file_digest != dependency_file_digest:
            _fail(
                "proof dependency has a different semantic origin",
                path,
            )
    elif dependency.origin.get("input_digest") != checked.origin.get(
        "input_digest"
    ):
        _fail(
            "proof dependency has a different semantic origin",
            path,
        )
    if dependency.goal != premise.expr:
        _fail(
            "proof dependency does not bind the exact premise expression",
            path,
        )


def _resolve_proved_dependency(
    checked: ValidatedVC,
    premise: Premise,
    *,
    proof_registry: Mapping[str, Any],
    proof_stack: tuple[str, ...],
    path: str,
) -> ValidatedVC:
    ref = premise.ref
    if not isinstance(ref, str) or not ref:
        _fail(
            "a 'proved' premise requires a non-empty validated dependency ref",
            f"{path}.ref",
        )
    if ref == checked.id or ref in proof_stack:
        _fail(f"cyclic 'proved' dependency {ref!r}", f"{path}.ref")

    entry = proof_registry.get(ref)
    if entry is None:
        _fail(
            f"unresolved 'proved' dependency {ref!r}",
            f"{path}.ref",
        )
    entry = _expect_mapping(entry, f"{path}.dependency")
    raw_dependency = entry.get("vc")
    result = entry.get("result")
    if raw_dependency is None or result is None:
        _fail(
            "proof dependency must provide both 'vc' and 'result'",
            f"{path}.dependency",
        )

    dependency_stack = proof_stack + (checked.id, ref)
    dependency = validate_vc(
        raw_dependency,
        proof_registry=proof_registry,
        _proof_stack=dependency_stack,
    )
    if dependency.id != ref:
        _fail(
            "proof dependency key does not match its VCV1 id",
            f"{path}.dependency.vc.id",
        )
    if dependency.id in proof_stack:
        _fail(f"cyclic 'proved' dependency {ref!r}", f"{path}.ref")

    _check_proof_dependency_context(
        dependency, checked, premise, f"{path}.dependency"
    )
    # A registry may store the artifact itself or wrap it with the VC/result.
    artifact = entry.get("artifact", entry)
    try:
        proof_artifacts.validate_proof_artifact(artifact)
        if artifact is not entry and (
            proof_artifacts.canonical_json(raw_dependency)
            != proof_artifacts.canonical_json(artifact["vc"])
            or proof_artifacts.canonical_json(result)
            != proof_artifacts.canonical_json(artifact["result"])
        ):
            _fail("proof artifact does not match the registered VC and result", path)
    except proof_artifacts.ContractValidationError as exc:
        raise VCValidationError(str(exc), f"{path}.dependency.artifact") from exc
    if artifact["result"]["status"] != "proved":
        _fail("proof dependency result is not proved", f"{path}.dependency.result.status")
    return dependency


def _validate_proved_premises(
    checked: ValidatedVC,
    proof_registry: Mapping[str, Any] | None,
    proof_stack: tuple[str, ...],
) -> None:
    established: set[Expr] = {("bool", True)}
    unresolved: dict[int, tuple[Premise, tuple[tuple[int, Premise, Expr], ...]]] = {}
    for index, premise in enumerate(checked.premises):
        if premise.basis in {"semantics", "path", "contract"}:
            established.update(_conjunctive_terms(premise.expr))
        if premise.basis != "proved":
            continue
        path = f"$.premises[{index}]"
        if proof_registry is None:
            _fail(
                f"unresolved 'proved' dependency {premise.ref!r}",
                f"{path}.ref",
            )
        dependency = _resolve_proved_dependency(
            checked,
            premise,
            proof_registry=proof_registry,
            proof_stack=proof_stack,
            path=path,
        )
        unresolved[index] = (premise, _dependency_premise_requirements(dependency))

    # Admit siblings only after all of their assumptions have been established.
    while unresolved:
        pending = len(unresolved)
        for index, (premise, requirements) in list(unresolved.items()):
            if all(term in established for _, _, term in requirements):
                established.update(_conjunctive_terms(premise.expr))
                del unresolved[index]
        if len(unresolved) == pending:
            index, (_, requirements) = next(iter(unresolved.items()))
            required_index, required, _ = next(
                item for item in requirements if item[2] not in established
            )
            _fail(
                "proof dependency has an unestablished "
                f"{required.basis!r} premise {required.id!r} "
                "(cyclic or unresolved proved premises)",
                f"$.premises[{index}].dependency.vc.premises[{required_index}]",
            )


def validate_vc(
    vc: Any,
    *,
    proof_registry: Mapping[str, Any] | None = None,
    _proof_stack: tuple[str, ...] = (),
) -> ValidatedVC:
    """Validate a raw VCV1 object and return its typed representation.

    Invalid records raise :class:`VCValidationError`.  Callers that need a
    ``ResultV1(status="error")`` should use :func:`validation_error_result`.

    ``proof_registry`` resolves ``basis="proved"`` premise refs to established
    program proof artifacts (optionally wrapped with their VC and result). A proof must target the
    exact premise expression in the same program semantic context, and its
    dependency graph must be acyclic.
    """

    vc = _expect_mapping(vc, "$")
    if proof_registry is not None and not isinstance(proof_registry, Mapping):
        _fail("proof_registry must be an object", "$")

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
    _validate_shared_vc_contract(vc)

    checked = ValidatedVC(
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
    _validate_proved_premises(checked, proof_registry, _proof_stack)
    return checked


validate_vc_v1 = validate_vc
type_check_vc = validate_vc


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
        if isinstance(raw_scope, str) and raw_scope in ALLOWED_SCOPES:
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


def result_exit_code(result: str | Mapping[str, Any]) -> int:
    evidence: Mapping[str, Any] = {}
    if isinstance(result, Mapping):
        status = result.get("status")
        raw_evidence = result.get("evidence")
        if isinstance(raw_evidence, Mapping):
            evidence = raw_evidence
        if not isinstance(status, str):
            raise ValueError("result is missing a string status")
    elif isinstance(result, str):
        status = result
    else:
        raise ValueError(f"invalid result value {result!r}")

    if status in ZERO_EXIT_STATUSES:
        return 0
    if status in ONE_EXIT_STATUSES:
        return 1
    if (
        status == "error"
        and evidence.get("kind") in INPUT_ERROR_KINDS
    ):
        return 2
    if status in TWO_EXIT_STATUSES:
        return 2
    if status in THREE_EXIT_STATUSES:
        return 3
    raise ValueError(f"unknown result status {status!r}")


def aggregate_exit_code(results: Sequence[Mapping[str, Any]]) -> int:
    """Apply batch precedence: counterexample > input error > solver issue > proof."""

    if not results:
        return 2
    codes = {result_exit_code(result) for result in results}
    priority = {1: 0, 2: 1, 3: 2, 0: 3}
    return min(codes, key=priority.__getitem__)


class SolverUnavailableError(RuntimeError):
    """The requested solver executable cannot be used."""


class SolverOutputError(RuntimeError):
    """The solver response is malformed or internally inconsistent."""


@dataclass(frozen=True)
class SolverRun:
    status: str
    stdout: str
    stderr: str
    exit_code: int | None
    timed_out: bool
    elapsed_ms: float
    errors: tuple[str, ...] = ()
    reason: str = ""

    @property
    def has_smt_error(self) -> bool:
        return bool(self.errors) or "(error" in (self.stdout + self.stderr)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "smt_errors": list(self.errors),
            "reason": self.reason,
        }

    def summary(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "smt_errors": list(self.errors),
            "reason": self.reason,
        }


def _as_validated_vc(
    vc: ValidatedVC | Mapping[str, Any],
) -> ValidatedVC:
    if isinstance(vc, ValidatedVC):
        return vc
    return validate_vc(vc)


def _validated_vc_as_dict(vc: ValidatedVC) -> dict[str, Any]:
    return {
        "version": vc.version,
        "id": vc.id,
        "scope": vc.scope,
        "profile": vc.profile,
        "origin": dict(vc.origin),
        "symbols": dict(vc.symbols),
        "premises": [
            {
                "id": premise.id,
                "basis": premise.basis,
                "ref": premise.ref,
                "expr": premise.expr,
            }
            for premise in vc.premises
        ],
        "goal": vc.goal,
        "bound": vc.bound,
    }


def _smt_symbol_map(vc: ValidatedVC) -> dict[str, str]:
    result: dict[str, str] = {}
    used: set[str] = set()
    for index, name in enumerate(vc.symbols):
        if (
            _SMT_SIMPLE_SYMBOL_RE.fullmatch(name)
            and name not in _SMT_RESERVED_NAMES
            and name not in used
            and not name.startswith("rfc12_premise_")
            and name != GOAL_ASSERTION_NAME
        ):
            candidate = name
        else:
            candidate = f"rfc12_symbol_{index}"
        while candidate in used:
            candidate = f"{candidate}_x"
        used.add(candidate)
        result[name] = candidate
    return result


def _smt_int(value: int) -> str:
    if value >= 0:
        return str(value)
    return f"(- {abs(value)})"


def _emit_smt_expr(expr: Expr, symbols: Mapping[str, str]) -> str:
    op = expr[0]
    if op == "v":
        return symbols[expr[1]]
    if op == "int":
        return _smt_int(int(expr[1], 10))
    if op == "bool":
        return "true" if expr[1] else "false"
    if op == "not":
        return f"(not {_emit_smt_expr(expr[1], symbols)})"
    if op == "ite":
        return (
            f"(ite {_emit_smt_expr(expr[1], symbols)} "
            f"{_emit_smt_expr(expr[2], symbols)} "
            f"{_emit_smt_expr(expr[3], symbols)})"
        )
    if op == "mul_const":
        coefficient = int(expr[1])
        operand = _emit_smt_expr(expr[2], symbols)
        if coefficient == 1:
            return operand
        return f"(* {_smt_int(coefficient)} {operand})"
    if op == "and":
        return (
            f"(and {_emit_smt_expr(expr[1], symbols)} "
            f"{_emit_smt_expr(expr[2], symbols)})"
        )
    if op == "or":
        return (
            f"(or {_emit_smt_expr(expr[1], symbols)} "
            f"{_emit_smt_expr(expr[2], symbols)})"
        )
    if op == "implies":
        return (
            f"(=> {_emit_smt_expr(expr[1], symbols)} "
            f"{_emit_smt_expr(expr[2], symbols)})"
        )
    if op == "eq":
        return (
            f"(= {_emit_smt_expr(expr[1], symbols)} "
            f"{_emit_smt_expr(expr[2], symbols)})"
        )
    if op == "lt":
        return (
            f"(< {_emit_smt_expr(expr[1], symbols)} "
            f"{_emit_smt_expr(expr[2], symbols)})"
        )
    if op == "le":
        return (
            f"(<= {_emit_smt_expr(expr[1], symbols)} "
            f"{_emit_smt_expr(expr[2], symbols)})"
        )
    if op == "add":
        return (
            f"(+ {_emit_smt_expr(expr[1], symbols)} "
            f"{_emit_smt_expr(expr[2], symbols)})"
        )
    if op == "sub":
        return (
            f"(- {_emit_smt_expr(expr[1], symbols)} "
            f"{_emit_smt_expr(expr[2], symbols)})"
        )
    if op == "in_bounds":
        return (
            f"(rfc12_in_bounds {_emit_smt_expr(expr[1], symbols)} "
            f"{_emit_smt_expr(expr[2], symbols)})"
        )
    if op == "in_slice":
        return (
            f"(rfc12_in_slice {_emit_smt_expr(expr[1], symbols)} "
            f"{_emit_smt_expr(expr[2], symbols)} "
            f"{_emit_smt_expr(expr[3], symbols)})"
        )
    raise AssertionError(f"validated expression has unknown operator {op!r}")


def emit_smtlib2(
    vc: ValidatedVC | Mapping[str, Any],
    *,
    premise_indices: Sequence[int] | None = None,
    include_goal_negation: bool = True,
    request: str | None = None,
) -> str:
    """Emit a complete QF_LIA SMT-LIB2 query for one phase.

    ``request`` must be ``None``, ``"get-model"``, or ``"get-unsat-core"``.
    The caller only appends a model/core request after observing the matching
    satisfiability result, so an ``(error ...)`` response can never be hidden
    behind an apparently successful ``sat``/``unsat`` line. Unsat-core
    production is enabled only for the dedicated core query.
    """

    checked = _as_validated_vc(vc)
    if request not in {None, "get-model", "get-unsat-core"}:
        raise ValueError(f"unsupported SMT query request {request!r}")

    if premise_indices is None:
        selected = tuple(range(len(checked.premises)))
    else:
        selected = tuple(premise_indices)
        if len(set(selected)) != len(selected):
            raise ValueError("premise_indices contains duplicates")
        for index in selected:
            if (
                isinstance(index, bool)
                or not isinstance(index, int)
                or index < 0
                or index >= len(checked.premises)
            ):
                raise ValueError(f"premise index out of range: {index!r}")

    symbol_map = _smt_symbol_map(checked)
    lines = [
        "; RFC-0012 VCV1 QF_LIA query",
        f"; vc_id={json.dumps(checked.id)} scope={checked.scope}",
        "(set-option :print-success false)",
        "(set-option :produce-models true)",
        "(set-logic QF_LIA)",
        "(define-fun rfc12_in_bounds ((i Int) (len Int)) Bool",
        "  (and (<= 0 i) (< i len)))",
        "(define-fun rfc12_in_slice ((lo Int) (hi Int) (len Int)) Bool",
        "  (and (<= 0 lo) (<= lo hi) (<= hi len)))",
    ]
    if request == "get-unsat-core":
        lines.insert(4, "(set-option :produce-unsat-cores true)")

    for name, sort in checked.symbols.items():
        lines.append(f"(declare-const {symbol_map[name]} {sort})")

    if selected:
        lines.append("")
    for index in selected:
        premise = checked.premises[index]
        label = f"rfc12_premise_{index}"
        comment = json.dumps(
            {"id": premise.id, "basis": premise.basis, "ref": premise.ref},
            ensure_ascii=True,
        )
        lines.append(f"; premise[{index}] {comment}")
        lines.append(
            f"(assert (! {_emit_smt_expr(premise.expr, symbol_map)} "
            f":named {label}))"
        )

    if include_goal_negation:
        if selected:
            lines.append("")
        goal_expr = _emit_smt_expr(checked.goal, symbol_map)
        lines.append(
            f"(assert (! (not {goal_expr}) :named {GOAL_ASSERTION_NAME}))"
        )

    lines.append("")
    lines.append("(check-sat)")
    if request == "get-model":
        lines.append("(get-model)")
    elif request == "get-unsat-core":
        lines.append("(get-unsat-core)")
    lines.append("")
    return "\n".join(lines)


emit_smt_lib2 = emit_smtlib2
emit_smt_query = emit_smtlib2


def _why3_symbol_map(vc: ValidatedVC) -> dict[str, str]:
    result: dict[str, str] = {}
    used: set[str] = set()
    for index, name in enumerate(vc.symbols):
        if (
            _WHY3_SIMPLE_NAME_RE.fullmatch(name)
            and name not in _WHY3_RESERVED_NAMES
            and name not in used
        ):
            candidate = name
        else:
            candidate = f"rfc12_symbol_{index}"
        while candidate in used:
            candidate = f"{candidate}_x"
        used.add(candidate)
        result[name] = candidate
    return result


def _why3_int(value: int) -> str:
    if value >= 0:
        return str(value)
    return f"(0 - {abs(value)})"


def _emit_why3_expr(expr: Expr, symbols: Mapping[str, str]) -> str:
    op = expr[0]
    if op == "v":
        return symbols[expr[1]]
    if op == "int":
        return _why3_int(int(expr[1], 10))
    if op == "bool":
        return "true" if expr[1] else "false"
    if op == "not":
        return f"(not {_emit_why3_expr(expr[1], symbols)})"
    if op == "ite":
        return (
            f"(if {_emit_why3_expr(expr[1], symbols)} "
            f"then {_emit_why3_expr(expr[2], symbols)} "
            f"else {_emit_why3_expr(expr[3], symbols)})"
        )
    if op == "mul_const":
        coefficient = int(expr[1])
        operand = _emit_why3_expr(expr[2], symbols)
        if coefficient == 1:
            return operand
        if coefficient == 0:
            return "0"
        return f"({_why3_int(coefficient)} * {operand})"
    if op == "and":
        return (
            f"({_emit_why3_expr(expr[1], symbols)} /\\ "
            f"{_emit_why3_expr(expr[2], symbols)})"
        )
    if op == "or":
        return (
            f"({_emit_why3_expr(expr[1], symbols)} \\/ "
            f"{_emit_why3_expr(expr[2], symbols)})"
        )
    if op == "implies":
        return (
            f"({_emit_why3_expr(expr[1], symbols)} -> "
            f"{_emit_why3_expr(expr[2], symbols)})"
        )
    if op == "eq":
        return (
            f"({_emit_why3_expr(expr[1], symbols)} = "
            f"{_emit_why3_expr(expr[2], symbols)})"
        )
    if op == "lt":
        return (
            f"({_emit_why3_expr(expr[1], symbols)} < "
            f"{_emit_why3_expr(expr[2], symbols)})"
        )
    if op == "le":
        return (
            f"({_emit_why3_expr(expr[1], symbols)} <= "
            f"{_emit_why3_expr(expr[2], symbols)})"
        )
    if op == "add":
        return (
            f"({_emit_why3_expr(expr[1], symbols)} + "
            f"{_emit_why3_expr(expr[2], symbols)})"
        )
    if op == "sub":
        return (
            f"({_emit_why3_expr(expr[1], symbols)} - "
            f"{_emit_why3_expr(expr[2], symbols)})"
        )
    if op == "in_bounds":
        return (
            f"(in_bounds {_emit_why3_expr(expr[1], symbols)} "
            f"{_emit_why3_expr(expr[2], symbols)})"
        )
    if op == "in_slice":
        return (
            f"(in_slice {_emit_why3_expr(expr[1], symbols)} "
            f"{_emit_why3_expr(expr[2], symbols)} "
            f"{_emit_why3_expr(expr[3], symbols)})"
        )
    raise AssertionError(f"validated expression has unknown operator {op!r}")


def _why3_identifier_fragment(value: str, fallback: str) -> str:
    fragment = re.sub(r"[^A-Za-z0-9_]+", "_", value).strip("_")
    if not fragment:
        fragment = fallback
    if fragment[0].isdigit():
        fragment = f"x_{fragment}"
    if len(fragment) > 72:
        fragment = fragment[:56] + "_" + _sha256(value)[:12]
    return fragment


def _why3_comment_text(value: str) -> str:
    printable = "".join(
        char
        if char not in "\r\n" and ord(char) >= 0x20 and ord(char) != 0x7F
        else " "
        for char in value
    )
    return printable.replace("(*", "( *").replace("*)", "* )")


def emit_why3(
    vc: ValidatedVC | Mapping[str, Any],
    *,
    module_name: str | None = None,
    goal_name: str | None = None,
) -> str:
    """Emit a self-contained Why3 ``.mlw`` goal for ``A => G``."""

    checked = _as_validated_vc(vc)
    default_module = (
        "Rfc12Vc_"
        + _why3_identifier_fragment(checked.id, "vc").replace(
            "-", "_"
        )
    )
    module = module_name or default_module
    if re.fullmatch(r"[A-Z][A-Za-z0-9_']*\Z", module) is None:
        raise ValueError(f"invalid Why3 module name {module!r}")
    goal = goal_name or (
        "vc_" + _why3_identifier_fragment(checked.id, "goal").lower()
    )
    if re.fullmatch(r"[a-z_][A-Za-z0-9_']*\Z", goal) is None:
        raise ValueError(f"invalid Why3 goal name {goal!r}")

    symbol_map = _why3_symbol_map(checked)
    premise_exprs = [
        _emit_why3_expr(premise.expr, symbol_map)
        for premise in checked.premises
    ]
    goal_expr = _emit_why3_expr(checked.goal, symbol_map)
    safe_vc_id = _why3_comment_text(checked.id)

    lines = [
        f"(* RFC-0012 VCV1 Why3 goal: {safe_vc_id} *)",
        f"module {module}",
        "  use int.Int",
        "  use bool.Bool",
        "",
        "  predicate in_bounds (i len: int) =",
        "    0 <= i /\\ i < len",
        "",
        "  predicate in_slice (lo hi len: int) =",
        "    0 <= lo /\\ lo <= hi /\\ hi <= len",
        "",
        f"  goal {goal}:",
    ]

    if symbol_map:
        binders = ", ".join(
            f"{why3_name}: {'int' if sort == 'Int' else 'bool'}"
            for (_, sort), why3_name in zip(
                checked.symbols.items(), symbol_map.values()
            )
        )
        lines.append(f"    forall {binders}.")
        indent = "      "
    else:
        indent = "    "

    if premise_exprs:
        lines.append(f"{indent}({premise_exprs[0]})")
        for premise in premise_exprs[1:]:
            lines.append(f"{indent}/\\ ({premise})")
        lines.append(f"{indent}->")
    else:
        lines.append(f"{indent}true ->")
    lines.append(f"{indent}({goal_expr})")
    lines.append("end")
    lines.append("")
    return "\n".join(lines)


emit_mlw = emit_why3
emit_why3_goal = emit_why3
emit_mlw_goal = emit_why3


def write_why3(
    vc: ValidatedVC | Mapping[str, Any],
    path: str | Path,
) -> Path:
    checked = _as_validated_vc(vc)
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(emit_why3(checked), encoding="utf-8")
    return destination


def _coerce_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _extract_smt_errors(text: str) -> tuple[str, ...]:
    errors: list[str] = []
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if "(error" in line:
            errors.append(line.strip())
            if index + 1 < len(lines) and lines[index + 1].strip():
                errors.append(lines[index + 1].strip())
    return tuple(errors)


def _infer_z3_request(smtlib2: str) -> str | None:
    if re.search(r"(?m)^[ \t]*\(get-model\)[ \t]*$", smtlib2):
        return "get-model"
    if re.search(r"(?m)^[ \t]*\(get-unsat-core\)[ \t]*$", smtlib2):
        return "get-unsat-core"
    return None


def _resolve_z3_executable(z3_path: str | None) -> str | None:
    return z3_path or os.environ.get("RFC12_Z3") or _default_z3_path()


def _classify_z3_output(
    stdout: str,
    stderr: str,
    returncode: int | None,
    expected_request: str | None,
) -> tuple[str, str]:
    combined = stdout + "\n" + stderr
    errors = _extract_smt_errors(combined)
    unsupported = re.search(
        r"(?m)^[ \t]*unsupported[ \t]*$", combined
    ) is not None

    if errors:
        return "error", "Z3 emitted an SMT (error ...) response"
    if returncode != 0:
        return "error", f"Z3 exited with status {returncode}"
    if unsupported:
        if stdout.strip() == "unsupported" and not stderr.strip():
            return "unsupported", "Z3 reported an unsupported operation"
        return "unknown", "Z3 emitted unsupported together with another response"
    if stderr.strip():
        return "unknown", "Z3 wrote unrecognized data to stderr"
    try:
        status, _payload = _validate_z3_response(
            stdout, expected_request
        )
    except (SolverOutputError, RecursionError) as exc:
        return "unknown", f"malformed Z3 response: {exc}"
    return status, f"Z3 returned {status}"


def _validate_z3_response(
    stdout: str,
    request: str | None,
) -> tuple[str, Any]:
    if request not in {None, "get-model", "get-unsat-core"}:
        raise ValueError(f"unsupported SMT response request {request!r}")

    expressions = _parse_smt_sexprs(stdout)
    if not expressions:
        raise SolverOutputError("Z3 emitted an empty response")
    status = expressions[0]
    if not isinstance(status, str) or status not in {"sat", "unsat", "unknown"}:
        raise SolverOutputError(
            "Z3 response did not start with exactly sat, unsat, or unknown"
        )

    if request is None:
        if len(expressions) != 1:
            raise SolverOutputError(
                "Z3 emitted unexpected data after the satisfiability result"
            )
        return status, None

    if request == "get-model":
        if status != "sat":
            if len(expressions) != 1:
                raise SolverOutputError(
                    "Z3 emitted a model without a sat result"
                )
            return status, None
        if len(expressions) != 2:
            raise SolverOutputError(
                "Z3 sat response did not contain exactly one model"
            )
        model = expressions[1]
        if not isinstance(model, list):
            raise SolverOutputError("Z3 model response is not an S-expression")
        definitions = model[1:] if model and model[0] == "model" else model
        checked_definitions: list[list[Any]] = []
        for definition in definitions:
            if (
                not isinstance(definition, list)
                or len(definition) != 5
                or definition[0] != "define-fun"
                or not isinstance(definition[1], str)
                or not isinstance(definition[2], list)
                or definition[2]
                or not isinstance(definition[3], str)
            ):
                raise SolverOutputError(
                    "Z3 model contained an unexpected expression"
                )
            checked_definitions.append(definition)
        return status, tuple(checked_definitions)

    if status != "unsat":
        if len(expressions) != 1:
            raise SolverOutputError(
                "Z3 emitted an unsat core without an unsat result"
            )
        return status, None
    if len(expressions) != 2:
        raise SolverOutputError(
            "Z3 unsat response did not contain exactly one unsat core"
        )
    core = expressions[1]
    if not isinstance(core, list) or any(
        not isinstance(label, str) for label in core
    ):
        raise SolverOutputError("Z3 unsat core is not a flat symbol list")
    return status, tuple(core)


def run_z3(
    smtlib2: str,
    *,
    z3_path: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    request: str | None = None,
) -> SolverRun:
    """Run one complete SMT-LIB2 script through the direct Z3 CLI."""

    executable = _resolve_z3_executable(z3_path)
    if not executable:
        raise SolverUnavailableError("no z3 executable was found")
    if request not in {None, "get-model", "get-unsat-core"}:
        raise ValueError(f"unsupported SMT request {request!r}")
    expected_request = request or _infer_z3_request(smtlib2)

    command = (executable, "-smt2", "-in")
    started = time.monotonic()
    try:
        completed = subprocess.run(
            list(command),
            input=smtlib2,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout if timeout > 0 else 0.000001,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        elapsed_ms = (time.monotonic() - started) * 1000.0
        stdout = _coerce_text(exc.stdout)
        stderr = _coerce_text(exc.stderr)
        errors = _extract_smt_errors(stdout + "\n" + stderr)
        return SolverRun(
            status="error" if errors else "unknown",
            stdout=stdout,
            stderr=stderr,
            exit_code=None,
            timed_out=True,
            elapsed_ms=elapsed_ms,
            errors=errors,
            reason="Z3 timed out",
        )
    except Exception as exc:
        elapsed_ms = (time.monotonic() - started) * 1000.0
        return SolverRun(
            status="error",
            stdout="",
            stderr=str(exc),
            exit_code=None,
            timed_out=False,
            elapsed_ms=elapsed_ms,
            errors=(str(exc),),
            reason=f"failed to execute Z3: {exc}",
        )

    elapsed_ms = (time.monotonic() - started) * 1000.0
    stdout = completed.stdout or ""
    stderr = completed.stderr or ""
    errors = _extract_smt_errors(stdout + "\n" + stderr)
    status, reason = _classify_z3_output(
        stdout,
        stderr,
        completed.returncode,
        expected_request,
    )

    return SolverRun(
        status=status,
        stdout=stdout,
        stderr=stderr,
        exit_code=completed.returncode,
        timed_out=False,
        elapsed_ms=elapsed_ms,
        errors=errors,
        reason=reason,
    )


run_z3_cli = run_z3
run_smt_query = run_z3


_SAFE_PERSISTENT_OPTIONS = frozenset(
    {
        ("print-success", "false"),
        ("produce-models", "true"),
    }
)
_SAFE_PERSISTENT_OPTION_RE = re.compile(
    r"^\s*\(set-option\s+:(print-success|produce-models)\s+"
    r"(false|true)\s*\)\s*$",
    re.IGNORECASE,
)


def _requires_fresh_z3_context(
    smtlib2: str,
    expected_request: str | None,
) -> bool:
    """Return whether a script contains state Z3 does not clear on reset.

    Z3 preserves several global options, including
    ``:produce-unsat-cores``, across ``(reset)``. Running such scripts in a
    disposable process is the only way to prevent the option from changing the
    cost or semantics of later verification conditions.
    """

    if expected_request == "get-unsat-core":
        return True
    for line in smtlib2.splitlines():
        if "set-option" not in line:
            continue
        match = _SAFE_PERSISTENT_OPTION_RE.fullmatch(line)
        if match is None:
            return True
        if (
            match.group(1).lower(),
            match.group(2).lower(),
        ) not in _SAFE_PERSISTENT_OPTIONS:
            return True
    return False


class PersistentZ3Worker:
    """A reusable ``z3 -in -smt2`` process with query-boundary isolation.

    Every query is preceded by ``(reset)`` and an internal readiness marker.
    Output produced by the reset/setup protocol is discarded, while the exact
    stdout/stderr of the requested SMT script is returned for artifact capture.
    A dead, timed-out, crashed, or EOF-terminated process is retired and a
    fresh one is spawned by the next query.
    """

    def __init__(self, z3_path: str | None = None) -> None:
        self.z3_path = _resolve_z3_executable(z3_path)
        self._process: subprocess.Popen[bytes] | None = None
        self._events: queue.Queue[tuple[str, str | None]] | None = None
        self._readers: list[threading.Thread] = []
        self._stop_event: threading.Event | None = None
        self._stderr_drain_request: threading.Event | None = None
        self._closed = False
        self._generation = 0
        self._queries = 0

    @property
    def pid(self) -> int | None:
        process = self._process
        if process is None or process.poll() is not None:
            return None
        return process.pid

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def query_count(self) -> int:
        return self._queries

    def __enter__(self) -> "PersistentZ3Worker":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._closed = True
        self._retire_process()

    def _spawn(self) -> None:
        executable = self.z3_path
        if not executable:
            raise SolverUnavailableError("no z3 executable was found")
        self._retire_process()
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
        else:
            kwargs["start_new_session"] = True
        process = subprocess.Popen(
            [executable, "-smt2", "-in"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            **kwargs,
        )
        events: queue.Queue[tuple[str, str | None]] = queue.Queue()
        stop_event = threading.Event()
        stderr_drain_request = threading.Event()
        readers = [
            threading.Thread(
                target=self._pump_stream,
                args=(process.stdout.fileno(), "stdout", events, stop_event),
                daemon=True,
            ),
            threading.Thread(
                target=self._pump_stream,
                args=(
                    process.stderr.fileno(),
                    "stderr",
                    events,
                    stop_event,
                    stderr_drain_request,
                ),
                daemon=True,
            ),
        ]
        for reader in readers:
            reader.start()
        self._process = process
        self._events = events
        self._readers = readers
        self._stop_event = stop_event
        self._stderr_drain_request = stderr_drain_request
        self._generation += 1

    @staticmethod
    def _pump_stream(
        fd: int,
        kind: str,
        events: queue.Queue[tuple[str, str | None]],
        stop_event: threading.Event,
        drain_request: threading.Event | None = None,
    ) -> None:
        try:
            os.set_blocking(fd, False)
        except (AttributeError, OSError):
            pass
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        pending = ""

        def emit_pending() -> None:
            nonlocal pending
            if pending:
                events.put((kind, pending))
                pending = ""

        def request_is_due() -> None:
            if drain_request is None or not drain_request.is_set():
                return
            emit_pending()
            events.put(("drain", kind))
            drain_request.clear()

        try:
            while not stop_event.is_set():
                try:
                    chunk = os.read(fd, 65536)
                except BlockingIOError:
                    request_is_due()
                    stop_event.wait(0.01)
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                pending += decoder.decode(chunk)
                while "\n" in pending:
                    line, pending = pending.split("\n", 1)
                    events.put((kind, line + "\n"))
        finally:
            pending += decoder.decode(b"", final=True)
            emit_pending()
            if drain_request is not None and drain_request.is_set():
                events.put(("drain", kind))
                drain_request.clear()
            events.put(("eof", kind))

    @staticmethod
    def _signal_process_group(
        process: subprocess.Popen[bytes],
        sig: signal.Signals,
    ) -> None:
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=0.5,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
            return
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                process.send_signal(sig)
            except OSError:
                pass

    def _retire_process(self) -> None:
        process = self._process
        readers = self._readers
        stop_event = self._stop_event
        self._process = None
        self._events = None
        self._readers = []
        self._stop_event = None
        self._stderr_drain_request = None
        if process is None:
            return

        try:
            if process.stdin is not None:
                process.stdin.close()
        except OSError:
            pass
        self._signal_process_group(process, signal.SIGTERM)
        try:
            process.wait(timeout=0.2)
        except (OSError, subprocess.TimeoutExpired):
            pass
        self._signal_process_group(process, signal.SIGKILL)
        try:
            process.wait(timeout=0.2)
        except (OSError, subprocess.TimeoutExpired):
            try:
                process.kill()
            except OSError:
                pass
        join_deadline = time.monotonic() + 0.25
        for reader in readers:
            reader.join(timeout=max(0.0, join_deadline - time.monotonic()))
        if stop_event is not None and any(
            reader.is_alive() for reader in readers
        ):
            stop_event.set()
            join_deadline = time.monotonic() + 0.5
            for reader in readers:
                reader.join(
                    timeout=max(0.0, join_deadline - time.monotonic())
                )
        for stream in (process.stdout, process.stderr):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass

    @staticmethod
    def _drain_events(
        events: queue.Queue[tuple[str, str | None]],
        *,
        ready_seen: bool,
        stdout_parts: list[str],
        stderr_parts: list[str],
        ready_marker: str,
        end_marker: str,
    ) -> None:
        while True:
            try:
                kind, line = events.get_nowait()
            except queue.Empty:
                return
            if kind == "drain":
                continue
            if kind == "eof" or line is None:
                continue
            if kind == "stderr":
                if ready_seen:
                    stderr_parts.append(line)
                continue
            if not ready_seen:
                if line.rstrip("\r\n") == ready_marker:
                    ready_seen = True
                continue
            if line.rstrip("\r\n") == end_marker:
                continue
            stdout_parts.append(line)

    @staticmethod
    def _write_wire(
        fd: int,
        payload: bytes,
        deadline: float,
    ) -> tuple[str, str | None]:
        try:
            os.set_blocking(fd, False)
        except (AttributeError, OSError):
            pass
        view = memoryview(payload)
        while view:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "timeout", None
            try:
                written = os.write(fd, view[:65536])
            except BlockingIOError:
                time.sleep(min(0.005, remaining))
                continue
            except (BrokenPipeError, OSError) as exc:
                return "error", str(exc)
            if written <= 0:
                return "error", "Z3 closed stdin before accepting the query"
            view = view[written:]
        return "ok", None

    def query(
        self,
        smtlib2: str,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        request: str | None = None,
    ) -> SolverRun:
        """Run one SMT-LIB2 script, preserving its complete authentic output."""

        if self._closed:
            raise RuntimeError("persistent Z3 worker is closed")
        if request not in {None, "get-model", "get-unsat-core"}:
            raise ValueError(f"unsupported SMT request {request!r}")
        expected_request = request or _infer_z3_request(smtlib2)
        self._queries += 1
        if _requires_fresh_z3_context(smtlib2, expected_request):
            return run_z3(
                smtlib2,
                z3_path=self.z3_path,
                timeout=timeout,
                request=request,
            )

        started = time.monotonic()
        deadline = started + (timeout if timeout > 0 else 0.000001)
        if self._process is None or self._process.poll() is not None:
            self._retire_process()
            try:
                self._spawn()
            except Exception as exc:
                return SolverRun(
                    status="error",
                    stdout="",
                    stderr=str(exc),
                    exit_code=None,
                    timed_out=False,
                    elapsed_ms=(time.monotonic() - started) * 1000.0,
                    errors=(str(exc),),
                    reason=f"failed to execute Z3: {exc}",
                )

        process = self._process
        events = self._events
        drain_request = self._stderr_drain_request
        assert process is not None and process.stdin is not None
        assert events is not None and drain_request is not None

        ready_marker = f"rfc12-ready-{uuid.uuid4().hex}"
        end_marker = f"rfc12-end-{uuid.uuid4().hex}"
        script = smtlib2 if smtlib2.endswith("\n") else smtlib2 + "\n"
        setup_wire = (
            "(reset)\n"
            "(set-option :print-success false)\n"
            "(set-option :produce-models false)\n"
            f"(echo {json.dumps(ready_marker)})\n"
        )
        query_wire = script + f"(echo {json.dumps(end_marker)})\n"
        stdout_parts: list[str] = []
        stderr_parts: list[str] = []
        setup_stdout_parts: list[str] = []
        setup_stderr_parts: list[str] = []
        ready_seen = False
        end_seen = False
        stderr_drained = False
        stderr_eof = False
        timed_out = False
        setup_failed = False

        def failed_write_result(
            write_status: str,
            write_error: str | None,
        ) -> SolverRun:
            self._retire_process()
            elapsed_ms = (time.monotonic() - started) * 1000.0
            self._drain_events(
                events,
                ready_seen=ready_seen,
                stdout_parts=stdout_parts,
                stderr_parts=stderr_parts,
                ready_marker=ready_marker,
                end_marker=end_marker,
            )
            stdout = "".join(stdout_parts)
            stderr = "".join(stderr_parts)
            errors = _extract_smt_errors(stdout + "\n" + stderr)
            if write_status == "timeout":
                return SolverRun(
                    status="error" if errors else "unknown",
                    stdout=stdout,
                    stderr=stderr,
                    exit_code=None,
                    timed_out=True,
                    elapsed_ms=elapsed_ms,
                    errors=errors,
                    reason="Z3 timed out",
                )
            error_text = write_error or "failed to write to Z3"
            return SolverRun(
                status="error",
                stdout=stdout,
                stderr=stderr or error_text,
                exit_code=None,
                timed_out=False,
                elapsed_ms=elapsed_ms,
                errors=(error_text,),
                reason=f"failed to write to Z3: {error_text}",
            )

        write_status, write_error = self._write_wire(
            process.stdin.fileno(),
            setup_wire.encode("utf-8"),
            deadline,
        )
        if write_status != "ok":
            return failed_write_result(write_status, write_error)

        while not (ready_seen and (stderr_drained or stderr_eof)):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            try:
                kind, line = events.get(timeout=remaining)
            except queue.Empty:
                timed_out = True
                break
            if kind == "drain":
                if line == "stderr":
                    stderr_drained = True
                continue
            if kind == "eof":
                if line == "stderr":
                    stderr_eof = True
                    continue
                if line == "stdout":
                    break
                continue
            assert line is not None
            if kind == "stderr":
                setup_stderr_parts.append(line)
                continue
            if line.rstrip("\r\n") == ready_marker:
                ready_seen = True
                if not stderr_eof:
                    drain_request.set()
                continue
            setup_stdout_parts.append(line)

        if ready_seen:
            setup_text = "".join(setup_stdout_parts)
            setup_failed = bool(
                _extract_smt_errors(setup_text)
                or re.search(
                    r"(?m)^[ \t]*unsupported[ \t]*$",
                    setup_text,
                )
                or "".join(setup_stderr_parts).strip()
            )

        if not (setup_failed or timed_out or not ready_seen):
            stderr_drained = False
            write_status, write_error = self._write_wire(
                process.stdin.fileno(),
                query_wire.encode("utf-8"),
                deadline,
            )
            if write_status != "ok":
                return failed_write_result(write_status, write_error)

            while not (
                end_seen and (stderr_drained or stderr_eof)
            ):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                try:
                    kind, line = events.get(timeout=remaining)
                except queue.Empty:
                    timed_out = True
                    break
                if kind == "drain":
                    if line == "stderr":
                        stderr_drained = True
                    continue
                if kind == "eof":
                    if line == "stderr":
                        stderr_eof = True
                        continue
                    if line == "stdout":
                        break
                    continue
                assert line is not None
                if kind == "stderr":
                    stderr_parts.append(line)
                    continue
                if line.rstrip("\r\n") == end_marker:
                    end_seen = True
                    if not stderr_eof:
                        drain_request.set()
                    continue
                stdout_parts.append(line)

        elapsed_ms = (time.monotonic() - started) * 1000.0
        exit_code = process.poll()
        if setup_failed or timed_out or not end_seen:
            self._retire_process()
            self._drain_events(
                events,
                ready_seen=ready_seen,
                stdout_parts=stdout_parts,
                stderr_parts=stderr_parts,
                ready_marker=ready_marker,
                end_marker=end_marker,
            )
            stdout = "".join(stdout_parts)
            stderr = "".join(stderr_parts)
            if setup_failed:
                stdout = "".join(setup_stdout_parts) + stdout
                stderr = (
                    "".join(setup_stderr_parts)
                    + stderr
                    or "Z3 failed while resetting the query context"
                )
            errors = _extract_smt_errors(stdout + "\n" + stderr)
            if timed_out:
                return SolverRun(
                    status="error" if errors else "unknown",
                    stdout=stdout,
                    stderr=stderr,
                    exit_code=None,
                    timed_out=True,
                    elapsed_ms=elapsed_ms,
                    errors=errors,
                    reason="Z3 timed out",
                )
            if setup_failed:
                return SolverRun(
                    status="error",
                    stdout=stdout,
                    stderr=stderr,
                    exit_code=exit_code,
                    timed_out=False,
                    elapsed_ms=elapsed_ms,
                    errors=errors,
                    reason="Z3 failed while resetting the query context",
                )
            if not stderr:
                stderr = (
                    "Z3 closed stdin/stdout before completing the query"
                )
            status, reason = _classify_z3_output(
                stdout,
                stderr,
                exit_code,
                expected_request,
            )
            if exit_code is None and not errors:
                status = "error"
                reason = "Z3 closed stdin/stdout before completing the query"
            return SolverRun(
                status=status,
                stdout=stdout,
                stderr=stderr,
                exit_code=exit_code,
                timed_out=False,
                elapsed_ms=elapsed_ms,
                errors=errors,
                reason=reason,
            )

        self._drain_events(
            events,
            ready_seen=True,
            stdout_parts=stdout_parts,
            stderr_parts=stderr_parts,
            ready_marker=ready_marker,
            end_marker=end_marker,
        )
        stdout = "".join(stdout_parts)
        stderr = "".join(stderr_parts)
        errors = _extract_smt_errors(stdout + "\n" + stderr)
        if exit_code is not None:
            self._retire_process()
        else:
            exit_code = 0
        status, reason = _classify_z3_output(
            stdout,
            stderr,
            exit_code,
            expected_request,
        )
        return SolverRun(
            status=status,
            stdout=stdout,
            stderr=stderr,
            exit_code=exit_code,
            timed_out=False,
            elapsed_ms=elapsed_ms,
            errors=errors,
            reason=reason,
        )

    run = query
    run_query = query


def _default_z3_path() -> str | None:
    if Path(DEFAULT_Z3_PATH).is_file():
        return DEFAULT_Z3_PATH
    return shutil.which("z3")


def _probe_tool(name: str, path: str | None, version_flag: str) -> dict[str, Any]:
    info: dict[str, Any] = {
        "name": name,
        "path": path,
        "available": False,
        "version": None,
    }
    if not path:
        return info

    try:
        completed = subprocess.run(
            [path, version_flag],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=SOLVER_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        info["error"] = str(exc)
        return info

    version_text = "\n".join(
        part.strip()
        for part in (completed.stdout, completed.stderr)
        if part.strip()
    )
    info["exit_code"] = completed.returncode
    if completed.returncode == 0 and version_text:
        info["available"] = True
        info["version"] = version_text.splitlines()[0]
    elif completed.returncode == 0:
        info["error"] = "empty version output"
    else:
        info["error"] = version_text or f"exit status {completed.returncode}"
    return info


def _find_optional_tool(
    command: str,
    env_names: Sequence[str],
) -> str | None:
    for env_name in env_names:
        value = os.environ.get(env_name)
        if value:
            return value
    return shutil.which(command)


def discover_tools(z3_path: str | None = None) -> dict[str, dict[str, Any]]:
    """Probe Z3 and record optional Why3/cvc5/Alt-Ergo availability."""

    z3_candidate = (
        z3_path
        or os.environ.get("RFC12_Z3")
        or _default_z3_path()
    )
    why3_candidate = _find_optional_tool(
        "why3", ("RFC12_WHY3", "WHY3")
    )
    cvc5_candidate = _find_optional_tool(
        "cvc5", ("RFC12_CVC5", "CVC5")
    )
    alt_ergo_candidate = _find_optional_tool(
        "alt-ergo", ("RFC12_ALT_ERGO", "ALT_ERGO")
    )

    return {
        "z3": _probe_tool("z3", z3_candidate, "--version"),
        "why3": _probe_tool("why3", why3_candidate, "--version"),
        "cvc5": _probe_tool("cvc5", cvc5_candidate, "--version"),
        "alt-ergo": _probe_tool("alt-ergo", alt_ergo_candidate, "--version"),
    }


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _safe_path_component(value: str, fallback: str = "vc") -> str:
    sanitized = re.sub(r"[^A-Za-z0-9_.-]+", "_", value).strip("._")
    if not sanitized:
        sanitized = fallback
    if len(sanitized) > 96:
        sanitized = sanitized[:72] + "-" + _sha256(value)[:16]
    return sanitized


class _ArtifactStore:
    def __init__(self, root: Path, vc_id: str, *, publish_result: bool) -> None:
        self.publish_result = publish_result
        root.mkdir(parents=True, exist_ok=True)
        stem = _safe_path_component(vc_id)
        candidate = root / stem
        suffix = 2
        while candidate.exists():
            candidate = root / f"{stem}-{suffix}"
            suffix += 1
        candidate.mkdir(parents=True)
        self.root = root
        self.vc_dir = candidate
        self.queries: dict[str, dict[str, str]] = {}
        self.transcripts: dict[str, dict[str, str]] = {}
        self.vc_file: str | None = None
        self.why3: dict[str, Any] | None = None

    def relative(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def write_vc(self, vc: ValidatedVC) -> str:
        path = self.vc_dir / "vc.json"
        text = json.dumps(
            _validated_vc_as_dict(vc),
            indent=2,
            sort_keys=True,
            ensure_ascii=False,
        )
        path.write_text(text + "\n", encoding="utf-8")
        self.vc_file = self.relative(path)
        return self.vc_file

    def write_why3_goal(self, vc: ValidatedVC) -> dict[str, Any]:
        text = emit_why3(vc)
        path = self.vc_dir / "goal.mlw"
        path.write_text(text, encoding="utf-8")
        self.why3 = {
            "path": self.relative(path),
            "sha256": _sha256(text),
            "emitter": "rfc12-why3-mlw-v1",
        }
        return self.why3

    def record_query(self, label: str, script: str) -> str:
        path = self.vc_dir / f"{_safe_path_component(label)}.smt2"
        suffix = 2
        while path.exists():
            path = self.vc_dir / (
                f"{_safe_path_component(label)}-{suffix}.smt2"
            )
            suffix += 1
        path.write_text(script, encoding="utf-8")
        record = {
            "path": self.relative(path),
            "sha256": _sha256(script),
        }
        self.queries[label] = record
        return record["path"]

    def record_run(
        self,
        label: str,
        run: SolverRun,
        *,
        query_path: str,
        solver_path: str,
    ) -> dict[str, Any]:
        path = self.vc_dir / f"{_safe_path_component(label)}.transcript.json"
        suffix = 2
        while path.exists():
            path = self.vc_dir / (
                f"{_safe_path_component(label)}-{suffix}.transcript.json"
            )
            suffix += 1
        payload = {
            "query": query_path,
            "solver": {"name": "z3", "path": solver_path},
            **run.to_dict(),
        }
        path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        record = {
            "path": self.relative(path),
            "sha256": _sha256(
                json.dumps(payload, sort_keys=True, ensure_ascii=False)
            ),
        }
        self.transcripts[label] = record
        return record


def _parse_smt_tokens(text: str) -> list[str]:
    tokens: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char.isspace():
            index += 1
            continue
        if char == ";":
            newline = text.find("\n", index)
            index = length if newline < 0 else newline + 1
            continue
        if char in "()":
            tokens.append(char)
            index += 1
            continue
        if char == "|":
            end = text.find("|", index + 1)
            if end < 0:
                raise SolverOutputError("unterminated quoted SMT symbol")
            tokens.append(text[index + 1 : end])
            index = end + 1
            continue
        if char == '"':
            cursor = index + 1
            value: list[str] = []
            while cursor < length:
                if text[cursor] == '"':
                    if cursor + 1 < length and text[cursor + 1] == '"':
                        value.append('"')
                        cursor += 2
                        continue
                    break
                value.append(text[cursor])
                cursor += 1
            else:
                raise SolverOutputError("unterminated SMT string")
            tokens.append("".join(value))
            index = cursor + 1
            continue

        cursor = index
        while (
            cursor < length
            and not text[cursor].isspace()
            and text[cursor] not in "();"
        ):
            cursor += 1
        tokens.append(text[index:cursor])
        index = cursor
    return tokens


def _parse_smt_sexprs(text: str) -> list[Any]:
    tokens = _parse_smt_tokens(text)
    index = 0

    def parse_one() -> Any:
        nonlocal index
        if index >= len(tokens):
            raise SolverOutputError("unexpected end of SMT response")
        token = tokens[index]
        index += 1
        if token == "(":
            values: list[Any] = []
            while True:
                if index >= len(tokens):
                    raise SolverOutputError("unterminated SMT list")
                if tokens[index] == ")":
                    index += 1
                    return values
                values.append(parse_one())
        if token == ")":
            raise SolverOutputError("unexpected ')' in SMT response")
        return token

    expressions: list[Any] = []
    while index < len(tokens):
        expressions.append(parse_one())
    return expressions


def parse_unsat_core(stdout: str) -> tuple[str, ...]:
    """Parse the symbol list from a ``(get-unsat-core)`` response."""

    status, core = _validate_z3_response(stdout, "get-unsat-core")
    if status != "unsat":
        raise SolverOutputError(
            f"Z3 unsat-core response had status {status!r}"
        )
    return tuple(str(label) for label in core)


def _parse_solver_int(value: str, *, context: str) -> int:
    try:
        return int(value, 10)
    except ValueError as exc:
        raise SolverOutputError(
            f"{context} is malformed or exceeds the supported integer range"
        ) from exc


def _parse_model_value(value: Any, sort: str) -> Any:
    if sort == "Bool":
        if value == "true":
            return True
        if value == "false":
            return False
        raise SolverOutputError(f"non-Boolean Bool model value {value!r}")

    if isinstance(value, str) and re.fullmatch(r"-?[0-9]+", value):
        return _parse_solver_int(value, context="Int model value")
    if (
        isinstance(value, list)
        and len(value) == 2
        and value[0] == "-"
        and isinstance(value[1], str)
        and re.fullmatch(r"[0-9]+", value[1])
    ):
        return -_parse_solver_int(
            value[1], context="negated Int model value"
        )
    raise SolverOutputError(f"unsupported Int model value {value!r}")


def _is_z3_assertion_name(name: str) -> bool:
    return (
        name == GOAL_ASSERTION_NAME
        or re.fullmatch(r"rfc12_premise_[0-9]+", name) is not None
    )


def parse_model(
    stdout: str,
    symbols: Mapping[str, str] | ValidatedVC | None = None,
) -> dict[str, Any]:
    """Parse a Z3 model and map SMT identifiers back to VCV1 symbol names."""

    if isinstance(symbols, ValidatedVC):
        checked = symbols
        symbol_map = _smt_symbol_map(checked)
        sorts = dict(checked.symbols)
        allowed_assertions = {
            *(f"rfc12_premise_{index}" for index in range(len(checked.premises))),
            GOAL_ASSERTION_NAME,
        }
    elif symbols is not None:
        symbol_map = dict(symbols)
        sorts = {}
        allowed_assertions = None
    else:
        symbol_map = {}
        sorts = {}
        allowed_assertions = None

    status, raw_definitions = _validate_z3_response(stdout, "get-model")
    if status != "sat":
        raise SolverOutputError(f"Z3 model response had status {status!r}")

    definitions: dict[str, list[Any]] = {}
    for definition in raw_definitions:
        name = str(definition[1])
        if name in definitions:
            raise SolverOutputError(
                f"Z3 model defined {name!r} more than once"
            )
        definitions[name] = definition

    if symbol_map:
        reverse_map = {
            smt_name: name for name, smt_name in symbol_map.items()
        }
    else:
        reverse_map = {
            name: name
            for name in definitions
            if not name.startswith("rfc12_premise_")
            and name != GOAL_ASSERTION_NAME
        }
    unexpected: set[str] = set()
    for name in set(definitions) - set(reverse_map):
        if not _is_z3_assertion_name(name):
            unexpected.add(name)
        elif allowed_assertions is not None and name not in allowed_assertions:
            unexpected.add(name)
    if unexpected:
        raise SolverOutputError(
            "Z3 model contained unexpected definition(s): "
            + ", ".join(repr(name) for name in sorted(unexpected))
        )
    model: dict[str, Any] = {}
    for smt_name, original_name in reverse_map.items():
        definition = definitions.get(smt_name)
        if definition is None:
            raise SolverOutputError(
                f"Z3 model omitted declared symbol {original_name!r}"
            )
        sort = str(definition[3])
        expected_sort = sorts.get(original_name)
        if expected_sort is not None and sort != expected_sort:
            raise SolverOutputError(
                f"model sort mismatch for {original_name!r}: "
                f"expected {expected_sort}, got {sort}"
            )
        model[original_name] = _parse_model_value(definition[4], sort)
    return model


parse_z3_model = parse_model


def _evaluate_expr(expr: Expr, assignment: Mapping[str, Any]) -> Any:
    op = expr[0]
    if op == "v":
        name = expr[1]
        if name not in assignment:
            raise SolverOutputError(f"model omitted symbol {name!r}")
        return assignment[name]
    if op == "int":
        return int(expr[1], 10)
    if op == "bool":
        return expr[1]
    if op == "not":
        return not _evaluate_expr(expr[1], assignment)
    if op == "ite":
        return (
            _evaluate_expr(expr[2], assignment)
            if _evaluate_expr(expr[1], assignment)
            else _evaluate_expr(expr[3], assignment)
        )
    if op == "mul_const":
        return int(expr[1]) * _evaluate_expr(expr[2], assignment)
    if op == "and":
        return _evaluate_expr(expr[1], assignment) and _evaluate_expr(
            expr[2], assignment
        )
    if op == "or":
        return _evaluate_expr(expr[1], assignment) or _evaluate_expr(
            expr[2], assignment
        )
    if op == "implies":
        return (not _evaluate_expr(expr[1], assignment)) or _evaluate_expr(
            expr[2], assignment
        )
    if op == "eq":
        return _evaluate_expr(expr[1], assignment) == _evaluate_expr(
            expr[2], assignment
        )
    if op == "lt":
        return _evaluate_expr(expr[1], assignment) < _evaluate_expr(
            expr[2], assignment
        )
    if op == "le":
        return _evaluate_expr(expr[1], assignment) <= _evaluate_expr(
            expr[2], assignment
        )
    if op == "add":
        return _evaluate_expr(expr[1], assignment) + _evaluate_expr(
            expr[2], assignment
        )
    if op == "sub":
        return _evaluate_expr(expr[1], assignment) - _evaluate_expr(
            expr[2], assignment
        )
    if op == "in_bounds":
        index = _evaluate_expr(expr[1], assignment)
        length = _evaluate_expr(expr[2], assignment)
        return 0 <= index < length
    if op == "in_slice":
        lo = _evaluate_expr(expr[1], assignment)
        hi = _evaluate_expr(expr[2], assignment)
        length = _evaluate_expr(expr[3], assignment)
        return 0 <= lo <= hi <= length
    raise SolverOutputError(
        f"validated expression has unknown operator {op!r}"
    )


def validate_countermodel(
    vc: ValidatedVC,
    model: Mapping[str, Any],
) -> dict[str, Any]:
    """Evaluate all premises and the negated goal on a decoded Z3 model."""

    errors: list[str] = []
    assignment = dict(model)
    expected_names = set(vc.symbols)
    actual_names = set(assignment)
    if actual_names != expected_names:
        missing = sorted(expected_names - actual_names)
        extra = sorted(actual_names - expected_names)
        if missing:
            errors.append(f"missing model variable(s): {', '.join(missing)}")
        if extra:
            errors.append(f"unexpected model variable(s): {', '.join(extra)}")

    for name, sort in vc.symbols.items():
        if name not in assignment:
            continue
        value = assignment[name]
        if sort == "Bool" and type(value) is not bool:
            errors.append(f"symbol {name!r} is not Boolean in the model")
        if sort == "Int" and (
            isinstance(value, bool) or not isinstance(value, int)
        ):
            errors.append(f"symbol {name!r} is not an integer in the model")

    premise_results: dict[str, Any] = {}
    assignment_valid = not errors
    if assignment_valid:
        for premise in vc.premises:
            try:
                value = _evaluate_expr(premise.expr, assignment)
            except (SolverOutputError, TypeError, ValueError) as exc:
                errors.append(
                    f"premise {premise.id!r} could not be evaluated: {exc}"
                )
                premise_results[premise.id] = None
                continue
            premise_results[premise.id] = value
            if type(value) is not bool or not value:
                errors.append(f"model violates premise {premise.id!r}")

    goal_value: Any = None
    if assignment_valid:
        try:
            goal_value = _evaluate_expr(vc.goal, assignment)
        except (SolverOutputError, TypeError, ValueError) as exc:
            errors.append(f"goal could not be evaluated: {exc}")
        else:
            if type(goal_value) is not bool:
                errors.append("goal did not evaluate to Bool")
            elif goal_value:
                errors.append("model satisfies the goal instead of negating it")

    return {
        "valid": not errors,
        "premises": premise_results,
        "goal": goal_value,
        "negated_goal": goal_value is False,
        "errors": errors,
    }


def _labels_to_selection(
    vc: ValidatedVC,
    labels: Sequence[str],
) -> tuple[tuple[int, ...], bool]:
    selected: list[int] = []
    includes_goal = False
    for label in labels:
        if label == GOAL_ASSERTION_NAME:
            if includes_goal:
                raise SolverOutputError("duplicate negated-goal label in unsat core")
            includes_goal = True
            continue
        match = re.fullmatch(r"rfc12_premise_([0-9]+)", label)
        if match is None:
            raise SolverOutputError(f"unknown assertion label in unsat core: {label!r}")
        index = _parse_solver_int(
            match.group(1), context="unsat-core premise index"
        )
        if index >= len(vc.premises):
            raise SolverOutputError(f"out-of-range premise label in unsat core: {label!r}")
        if index not in selected:
            selected.append(index)
    return tuple(selected), includes_goal


class _MinimizationFailure(RuntimeError):
    def __init__(self, status: str, reason: str) -> None:
        self.status = status
        self.reason = reason
        super().__init__(reason)


class _SolverSession:
    def __init__(
        self,
        vc: ValidatedVC,
        store: _ArtifactStore,
        z3_info: Mapping[str, Any],
        timeout: float,
        z3_worker: Any | None = None,
    ) -> None:
        self.vc = vc
        self.store = store
        self.z3_info = z3_info
        self.z3_path = str(z3_info["path"])
        self.timeout = timeout
        self.z3_worker = z3_worker
        self.phase_summaries: dict[str, dict[str, Any]] = {}

    def query(
        self,
        label: str,
        *,
        premise_indices: Sequence[int],
        include_goal_negation: bool,
        request: str | None = None,
    ) -> SolverRun:
        script = emit_smtlib2(
            self.vc,
            premise_indices=premise_indices,
            include_goal_negation=include_goal_negation,
            request=request,
        )
        query_path = self.store.record_query(label, script)
        if self.z3_worker is None:
            run = run_z3(
                script,
                z3_path=self.z3_path,
                timeout=self.timeout,
                request=request,
            )
        else:
            run = self.z3_worker.query(
                script,
                timeout=self.timeout,
                request=request,
            )
        self.store.record_run(
            label,
            run,
            query_path=query_path,
            solver_path=self.z3_path,
        )
        return run

    def _query_selection(
        self,
        label: str,
        labels: Sequence[str],
        *,
        request: str | None = None,
    ) -> SolverRun:
        premise_indices, includes_goal = _labels_to_selection(self.vc, labels)
        return self.query(
            label,
            premise_indices=premise_indices,
            include_goal_negation=includes_goal,
            request=request,
        )

    def minimize_core(
        self,
        phase: str,
        initial_core: Sequence[str],
    ) -> dict[str, Any]:
        current = list(initial_core)
        if not current:
            raise _MinimizationFailure(
                "error", "Z3 returned an empty unsat core"
            )

        try:
            validation = self._query_selection(
                f"{phase}-core-validate",
                current,
            )
        except SolverOutputError as exc:
            raise _MinimizationFailure(
                "unknown", f"malformed Z3 unsat core: {exc}"
            ) from exc
        if validation.status == "error":
            raise _MinimizationFailure("error", validation.reason)
        if validation.timed_out:
            raise _MinimizationFailure(
                "unknown", "timeout while validating the initial unsat core"
            )
        if validation.status == "unknown":
            raise _MinimizationFailure(
                "unknown", "Z3 returned unknown while validating the unsat core"
            )
        if validation.status == "unsupported":
            raise _MinimizationFailure("unsupported", validation.reason)
        if validation.status != "unsat":
            raise _MinimizationFailure(
                "error",
                "the reported unsat core was satisfiable when checked independently",
            )

        deletion_checks: list[dict[str, Any]] = []
        counter = 0
        for label in list(current):
            trial = [item for item in current if item != label]
            counter += 1
            label_text = (
                f"{phase}-minimize-{counter:02d}-"
                f"{_safe_path_component(label, 'assertion')}"
            )
            try:
                trial_run = self._query_selection(label_text, trial)
            except SolverOutputError as exc:
                raise _MinimizationFailure(
                    "unknown",
                    f"malformed Z3 unsat core at {label}: {exc}",
                ) from exc
            deletion_checks.append(
                {
                    "removed": label,
                    "remaining": list(trial),
                    "status": trial_run.status,
                }
            )
            if trial_run.status == "unsat":
                current = trial
                continue
            if trial_run.status == "sat":
                continue
            if trial_run.status == "error":
                raise _MinimizationFailure(
                    "error",
                    f"unsat-core minimization failed at {label}: "
                    f"{trial_run.reason}",
                )
            if trial_run.timed_out:
                raise _MinimizationFailure(
                    "unknown",
                    f"timeout during unsat-core minimization at {label}",
                )
            if trial_run.status == "unknown":
                raise _MinimizationFailure(
                    "unknown",
                    f"Z3 returned unknown during unsat-core minimization at {label}",
                )
            if trial_run.status == "unsupported":
                raise _MinimizationFailure("unsupported", trial_run.reason)
            raise _MinimizationFailure(
                "error",
                f"unexpected minimization result at {label}: {trial_run.status}",
            )

        try:
            premise_indices, includes_goal = _labels_to_selection(
                self.vc, current
            )
        except SolverOutputError as exc:
            raise _MinimizationFailure(
                "unknown", f"malformed Z3 unsat core: {exc}"
            ) from exc
        return {
            "assertions": list(current),
            "premise_ids": [
                self.vc.premises[index].id for index in premise_indices
            ],
            "includes_negated_goal": includes_goal,
            "minimal": True,
            "deletion_checks": deletion_checks,
        }

    def retrieve_minimal_core(
        self,
        phase: str,
        *,
        premise_indices: Sequence[int],
        include_goal_negation: bool,
    ) -> dict[str, Any]:
        core_run = self.query(
            f"{phase}-core",
            premise_indices=premise_indices,
            include_goal_negation=include_goal_negation,
            request="get-unsat-core",
        )
        if core_run.status == "error":
            raise _MinimizationFailure("error", core_run.reason)
        if core_run.timed_out:
            raise _MinimizationFailure(
                "unknown", "timeout while retrieving the unsat core"
            )
        if core_run.status == "unknown":
            raise _MinimizationFailure(
                "unknown", "Z3 returned unknown while retrieving the unsat core"
            )
        if core_run.status == "unsupported":
            raise _MinimizationFailure("unsupported", core_run.reason)
        if core_run.status != "unsat":
            raise _MinimizationFailure(
                "error",
                "Z3 did not reproduce unsat while retrieving the unsat core",
            )
        try:
            initial_core = parse_unsat_core(core_run.stdout)
        except SolverOutputError as exc:
            raise _MinimizationFailure(
                "unknown", f"malformed Z3 unsat core: {exc}"
            ) from exc
        return self.minimize_core(phase, initial_core)


def _base_backend_evidence(
    vc: ValidatedVC,
    store: _ArtifactStore,
    tools: Mapping[str, Mapping[str, Any]],
    timeout: float,
) -> dict[str, Any]:
    solver = dict(tools["z3"])
    if solver.get("binary") is None and solver.get("path") is not None:
        solver["binary"] = solver["path"]
    solver.setdefault("options", ["-smt2", "-in"])
    solver.setdefault("timeout_seconds", timeout)
    return {
        "backend": "z3-cli",
        "emitter": "rfc12-smtlib2-qf-lia-v1",
        "solver": solver,
        "tools": {name: dict(info) for name, info in tools.items()},
        "timeout_seconds": timeout,
        "vc": store.vc_file,
        "queries": {},
        "transcripts": {},
    }


def _failure_status(run: SolverRun) -> str:
    if run.status == "error":
        return "error"
    if run.timed_out:
        return "unknown"
    if run.status == "unsupported":
        return "unsupported"
    if run.status == "unknown":
        return "unknown"
    return "error"


def _failure_reason(phase: str, run: SolverRun) -> str:
    if run.status == "error" and run.has_smt_error:
        return f"{phase}: Z3 emitted an SMT error: {run.reason}"
    if run.timed_out:
        return f"{phase}: Z3 timed out"
    if run.status == "unsupported":
        return f"{phase}: Z3 reported an unsupported query"
    if run.status == "unknown":
        return f"{phase}: {run.reason}"
    return f"{phase}: {run.reason}"


def _finalize_result(
    vc: ValidatedVC,
    store: _ArtifactStore,
    status: str,
    reason: str,
    evidence: dict[str, Any],
    tools: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    evidence["queries"] = dict(store.queries)
    evidence["transcripts"] = dict(store.transcripts)
    if store.why3 is not None:
        evidence["why3"] = dict(store.why3)
    verdict_dir = store.vc_dir / "verdict"
    paths = {
        "vc": store.vc_file,
        "manifest": store.relative(verdict_dir / "manifest.json"),
        "result": store.relative(verdict_dir / "result.json"),
    }
    evidence.update(paths)
    result = make_result(vc.id, vc.scope, status, reason, evidence)
    raw_vc = _validated_vc_as_dict(vc)
    try:
        proof_artifacts.validate_result_evidence(result, raw_vc)
    except proof_artifacts.ContractValidationError as exc:
        result = make_result(
            vc.id, vc.scope, "error", f"result contract validation failed: {exc}",
            {**paths, "kind": "internal", "errors": [{"path": "ResultV1", "message": str(exc)}]},
        )
        proof_artifacts.validate_result_evidence(result, raw_vc)
    if store.publish_result:
        write_result_artifacts(result, store.root, vc.profile, tools)
    return result


def write_result_artifacts(
    result: Mapping[str, Any],
    root: Path,
    profile: str | None,
    tools: Mapping[str, Mapping[str, Any]],
) -> None:
    """Publish the verdict and its manifest together in a new directory."""
    evidence = result["evidence"]
    if "manifest" not in evidence or "result" not in evidence:
        return
    manifest = {
        "version": 1,
        "vc_id": result["vc_id"],
        "scope": result["scope"],
        "profile": profile,
        "status": result["status"],
        "reason": result["reason"],
        "emitter": "rfc12-smtlib2-qf-lia-v1",
        "vc": evidence["vc"],
        "result": evidence["result"],
        "queries": evidence.get("queries", {}),
        "transcripts": evidence.get("transcripts", {}),
        "why3": evidence.get("why3"),
        "solver": dict(tools["z3"]),
        "tools": {name: dict(info) for name, info in tools.items()},
    }
    for field in ("source", "differential"):
        if field in evidence:
            manifest[field] = evidence[field]
    manifest_path = root / evidence["manifest"]
    result_path = root / evidence["result"]
    verdict_dir = manifest_path.parent
    if result_path.parent != verdict_dir:
        raise ValueError("manifest and result must share a publication directory")

    with tempfile.TemporaryDirectory(dir=verdict_dir.parent, prefix=".publish-") as stage:
        staged_verdict = Path(stage) / verdict_dir.name
        staged_verdict.mkdir()
        for name, record in ((manifest_path.name, manifest), (result_path.name, result)):
            (staged_verdict / name).write_text(
                json.dumps(record, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )

        # A published directory is nonempty, so a second rename cannot overwrite it.
        staged_verdict.rename(verdict_dir)


def check_vc(
    vc: ValidatedVC | Mapping[str, Any],
    out_dir: str | Path | None = None,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    z3_path: str | None = None,
    tools: Mapping[str, Mapping[str, Any]] | None = None,
    fallback_vc_id: str | None = None,
    proof_registry: Mapping[str, Any] | None = None,
    publish_result: bool = True,
    z3_worker: Any | None = None,
) -> dict[str, Any]:
    """Type-check and check one VCV1 using the direct Z3 CLI backend.

    The returned object is a complete ResultV1 record.  Every emitted query and
    full solver transcript is retained below ``out_dir``.
    """

    raw_vc = _validated_vc_as_dict(vc) if isinstance(vc, ValidatedVC) else vc
    try:
        checked = validate_vc(raw_vc, proof_registry=proof_registry)
    except VCValidationError as exc:
        return validation_error_result(
            raw_vc, exc, fallback_vc_id=fallback_vc_id
        )

    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        return make_result(
            checked.id,
            checked.scope,
            "error",
            "timeout must be a positive number",
            {"kind": "configuration", "timeout": timeout},
        )
    if timeout <= 0:
        return make_result(
            checked.id,
            checked.scope,
            "error",
            "timeout must be positive",
            {"kind": "configuration", "timeout": timeout},
        )
    timeout = float(timeout)

    if checked.scope == TRACE_SCOPE and checked.origin.get("complete") is not True:
        return make_result(
            checked.id,
            checked.scope,
            "unknown",
            "missing_trace_evidence",
            {
                "kind": "trace_incomplete",
                "complete": checked.origin.get("complete"),
            },
        )

    root = (
        Path(out_dir)
        if out_dir is not None
        else Path(tempfile.mkdtemp(prefix="rfc12-vc-"))
    )
    root = root.resolve()
    store = _ArtifactStore(root, checked.id, publish_result=publish_result)
    store.write_vc(checked)
    store.write_why3_goal(checked)

    tool_map: Mapping[str, Mapping[str, Any]]
    if tools is None:
        tool_map = discover_tools(z3_path)
    else:
        tool_map = tools
    evidence = _base_backend_evidence(checked, store, tool_map, timeout)
    evidence["why3"] = dict(store.why3 or {})

    if checked.normalized_profile not in SUPPORTED_PROFILES:
        return _finalize_result(
            checked,
            store,
            "unsupported",
            f"unsupported VC profile {checked.profile!r}; supported: QF_LIA",
            evidence,
            tool_map,
        )

    z3_info = tool_map["z3"]
    if not z3_info.get("available"):
        if z3_info.get("path") is None:
            reason = "Z3 CLI is not installed or discoverable"
        else:
            reason = (
                "Z3 CLI failed its version probe: "
                f"{z3_info.get('error') or z3_info.get('version')}"
            )
        return _finalize_result(
            checked, store, "error", reason, evidence, tool_map
        )

    session = _SolverSession(
        checked,
        store,
        z3_info,
        timeout,
        z3_worker=z3_worker,
    )
    all_premises = tuple(range(len(checked.premises)))

    feasibility = session.query(
        "feasibility",
        premise_indices=all_premises,
        include_goal_negation=False,
    )
    evidence["feasibility"] = {
        **feasibility.summary(),
        "query": store.queries["feasibility"]["path"],
        "transcript": store.transcripts["feasibility"]["path"],
    }
    if feasibility.status != "sat":
        status = _failure_status(feasibility)
        if feasibility.status == "unsat":
            status = "infeasible"
        if status == "infeasible":
            try:
                core = session.retrieve_minimal_core(
                    "feasibility",
                    premise_indices=all_premises,
                    include_goal_negation=False,
                )
            except _MinimizationFailure as exc:
                return _finalize_result(
                    checked,
                    store,
                    exc.status,
                    exc.reason,
                    evidence,
                    tool_map,
                )
            evidence["unsat_core"] = core
            return _finalize_result(
                checked,
                store,
                "infeasible",
                "the premise conjunction is unsatisfiable",
                evidence,
                tool_map,
            )
        return _finalize_result(
            checked,
            store,
            status,
            _failure_reason("feasibility", feasibility),
            evidence,
            tool_map,
        )

    refutation = session.query(
        "refutation",
        premise_indices=all_premises,
        include_goal_negation=True,
    )
    evidence["refutation"] = {
        **refutation.summary(),
        "query": store.queries["refutation"]["path"],
        "transcript": store.transcripts["refutation"]["path"],
    }

    if refutation.status == "sat":
        model_run = session.query(
            "model",
            premise_indices=all_premises,
            include_goal_negation=True,
            request="get-model",
        )
        evidence["model_query"] = {
            **model_run.summary(),
            "query": store.queries["model"]["path"],
            "transcript": store.transcripts["model"]["path"],
        }
        if model_run.status != "sat":
            status = _failure_status(model_run)
            if model_run.status == "unsat":
                status = "error"
                reason = (
                    "backend disagreement: refutation was sat but model "
                    "retrieval was unsat"
                )
            else:
                reason = _failure_reason("model", model_run)
            return _finalize_result(
                checked, store, status, reason, evidence, tool_map
            )
        try:
            model = parse_model(model_run.stdout, checked)
        except (SolverOutputError, ValueError) as exc:
            return _finalize_result(
                checked,
                store,
                "unknown",
                f"malformed Z3 countermodel response: {exc}",
                evidence,
                tool_map,
            )
        evidence["model"] = model
        model_validation = validate_countermodel(checked, model)
        evidence["model_validation"] = model_validation
        if not model_validation["valid"]:
            reason = (
                "Z3 model failed obligation validation: "
                + "; ".join(model_validation["errors"])
            )
            return _finalize_result(
                checked,
                store,
                "unknown",
                reason,
                evidence,
                tool_map,
            )
        if checked.scope == PROGRAM_SCOPE:
            return _finalize_result(
                checked,
                store,
                "countermodel",
                "Z3 found a model satisfying the premises and negating the goal",
                evidence,
                tool_map,
            )
        return _finalize_result(
            checked,
            store,
            "witness",
            "Z3 found a trace witness satisfying the premises and negating the goal",
            evidence,
            tool_map,
        )

    if refutation.status == "unsat":
        try:
            core = session.retrieve_minimal_core(
                "refutation",
                premise_indices=all_premises,
                include_goal_negation=True,
            )
        except _MinimizationFailure as exc:
            return _finalize_result(
                checked,
                store,
                exc.status,
                exc.reason,
                evidence,
                tool_map,
            )
        if not core["includes_negated_goal"]:
            return _finalize_result(
                checked,
                store,
                "error",
                "invalid unsat core: premises were feasible but the core omits "
                "the negated goal",
                evidence,
                tool_map,
            )
        evidence["unsat_core"] = core
        if checked.scope == PROGRAM_SCOPE:
            return _finalize_result(
                checked,
                store,
                "proved",
                "premises are feasible and premises plus the negated goal are unsat",
                evidence,
                tool_map,
            )
        return _finalize_result(
            checked,
            store,
            "no_witness_within_bound",
            "no counterexample was found in the bounded QF_LIA encoding",
            evidence,
            tool_map,
        )

    status = _failure_status(refutation)
    return _finalize_result(
        checked,
        store,
        status,
        _failure_reason("refutation", refutation),
        evidence,
        tool_map,
    )


solve_vc = check_vc
run_backend = check_vc
