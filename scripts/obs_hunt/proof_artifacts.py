"""RFC-0012 contract validation, proof cache, and artifact handling.

This module deliberately depends only on the Python standard library.  In
particular, it does not import the ``z3`` Python package.  Solver identities
are hashed as opaque metadata; execution belongs to the solver runner or demo.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence


CONTRACT_VERSION = "rfc12-contract-v1"
CACHE_KEY_ALGORITHM = "sha256"
CACHE_IDENTITY_DOMAIN = "keel-rfc12-proof-cache-v1"
PAYLOAD_DIGEST_DOMAIN = "keel-rfc12-proof-payload-v1"
SCHEMA_PATH = Path(__file__).with_name("rfc12_contract.schema.json")

_DECIMAL_RE = re.compile(r"^-?(0|[1-9][0-9]*)$")
_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

TRACE_STATUSES = frozenset({"witness", "no_witness_within_bound"})
PROGRAM_STATUSES = frozenset({"proved", "countermodel"})
INDETERMINATE_STATUSES = frozenset({"infeasible", "unknown", "unsupported"})
ERROR_STATUSES = frozenset({"error"})
NON_CACHEABLE_STATUSES = frozenset({"unknown", "unsupported", "error"})
INPUT_ERROR_KINDS = frozenset({"validation", "configuration"})
STATUS_SCOPE_MATRIX = {
    "proved": frozenset({"program"}),
    "countermodel": frozenset({"program"}),
    "witness": frozenset({"trace"}),
    "no_witness_within_bound": frozenset({"trace"}),
    "infeasible": frozenset({"program", "trace"}),
    "unknown": frozenset({"program", "trace"}),
    "unsupported": frozenset({"program", "trace"}),
    "error": frozenset({"program", "trace"}),
}
NEGATED_GOAL_ASSERTION = "rfc12_goal_negated"
ALL_STATUSES = frozenset(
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

VERDICT_EXIT_CODES = {
    "proved": 0,
    "no_witness_within_bound": 0,
    "countermodel": 1,
    "witness": 1,
    "infeasible": 2,
    "unsupported": 2,
    "unknown": 3,
    "error": 3,
}

VERDICT_PRECEDENCE = {
    1: 3,
    2: 2,
    3: 1,
    0: 0,
}


class ContractValidationError(ValueError):
    """Raised when a record does not satisfy the frozen RFC-0012 contract."""


class VerdictAggregationError(ValueError):
    """Raised when a batch cannot be interpreted as a valid verdict set."""


class VerdictAssertionError(AssertionError):
    """Raised when a batch does not match the caller's expected verdicts."""


@dataclass(frozen=True)
class BatchVerdict:
    """Fail-closed aggregate over a collection of ``ResultV1`` records."""

    exit_code: int
    ok: bool
    statuses: Mapping[str, str]
    results: tuple[Mapping[str, Any], ...]
    failures: tuple[str, ...]
    expected_ok: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "exit_code": self.exit_code,
            "ok": self.ok,
            "statuses": dict(self.statuses),
            "results": list(self.results),
            "failures": list(self.failures),
            "expected_ok": self.expected_ok,
        }


def merge_exit_codes(current: int, candidate: int) -> int:
    """Merge batch exit codes using the frozen ``1 > 2 > 3 > 0`` order."""

    if current not in VERDICT_PRECEDENCE or candidate not in VERDICT_PRECEDENCE:
        raise VerdictAggregationError(
            f"unknown exit code in precedence merge: {current!r}, {candidate!r}"
        )
    if VERDICT_PRECEDENCE[candidate] > VERDICT_PRECEDENCE[current]:
        return candidate
    return current


def _fail(path: str, message: str) -> None:
    raise ContractValidationError(f"{path}: {message}")


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_object(value: Any, path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        _fail(path, "expected a JSON object")
    return value


def _require_array(value: Any, path: str) -> Sequence[Any]:
    if not isinstance(value, (list, tuple)):
        _fail(path, "expected a JSON array")
    return value


def _require_exact_keys(
    value: Mapping[str, Any],
    required: Iterable[str],
    allowed: Iterable[str],
    path: str,
) -> None:
    required_set = set(required)
    allowed_set = set(allowed)
    missing = sorted(required_set - set(value))
    if missing:
        _fail(path, f"missing required field(s): {', '.join(missing)}")
    unknown = sorted(set(value) - allowed_set)
    if unknown:
        _fail(path, f"unknown field(s): {', '.join(unknown)}")


def _require_nonempty_string(value: Any, path: str) -> str:
    if not isinstance(value, str) or not value:
        _fail(path, "expected a non-empty string")
    return value


def _require_bool(value: Any, path: str) -> bool:
    if not isinstance(value, bool):
        _fail(path, "expected a boolean")
    return value


def _require_nonnegative_int(value: Any, path: str) -> int:
    if not _is_int(value) or value < 0:
        _fail(path, "expected a non-negative integer")
    return value


def _require_version(record: Mapping[str, Any], path: str) -> None:
    if not _is_int(record.get("version")) or record["version"] != 1:
        _fail(f"{path}.version", "expected the integer 1")


def _ensure_json_value(value: Any, path: str = "$") -> None:
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as exc:
        _fail(path, f"is not lossless JSON: {exc}")


def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            _fail("$", f"duplicate JSON object key {key!r}")
        result[key] = value
    return result


def loads_json_strict(text: str | bytes) -> Any:
    """Decode JSON while rejecting duplicate object keys."""

    if isinstance(text, bytes):
        try:
            text = text.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ContractValidationError(f"$: invalid UTF-8: {exc}") from exc
    try:
        return json.loads(text, object_pairs_hook=_reject_duplicate_pairs)
    except ContractValidationError:
        raise
    except json.JSONDecodeError as exc:
        raise ContractValidationError(f"$: invalid JSON: {exc}") from exc


def load_json_file_strict(path: str | os.PathLike[str]) -> Any:
    """Read and strictly decode a JSON contract file."""

    return loads_json_strict(Path(path).read_bytes())


def _validate_source_ref(value: Any, path: str) -> None:
    if value is None:
        return
    if isinstance(value, str):
        _require_nonempty_string(value, path)
        return
    if isinstance(value, Mapping):
        _ensure_json_value(value, path)
        return
    _fail(path, "expected a non-empty string, object, or null")


def _validate_nullable_id(value: Any, path: str) -> None:
    if value is None:
        return
    _require_nonempty_string(value, path)


def validate_trace_v1(trace: Mapping[str, Any]) -> None:
    """Validate a ``TraceV1`` record.

    Raises:
        ContractValidationError: if the record is structurally invalid.
    """

    path = "TraceV1"
    trace = _require_object(trace, path)
    _require_exact_keys(trace, {"version", "producer", "producer_version", "build_id", "complete", "events"}, {"version", "producer", "producer_version", "build_id", "complete", "events"}, path)
    _require_version(trace, path)
    _require_nonempty_string(trace["producer"], f"{path}.producer")
    _require_nonempty_string(trace["producer_version"], f"{path}.producer_version")
    _require_nonempty_string(trace["build_id"], f"{path}.build_id")
    _require_bool(trace["complete"], f"{path}.complete")
    events = _require_array(trace["events"], f"{path}.events")

    event_ids: set[str] = set()
    task_seq: set[tuple[str, int]] = set()
    event_keys = {"id", "task", "seq", "kind", "object", "peer", "source"}
    for index, event in enumerate(events):
        event_path = f"{path}.events[{index}]"
        event = _require_object(event, event_path)
        _require_exact_keys(event, event_keys, event_keys, event_path)
        event_id = _require_nonempty_string(event["id"], f"{event_path}.id")
        if event_id in event_ids:
            _fail(f"{event_path}.id", f"duplicate event id {event_id!r}")
        event_ids.add(event_id)
        task = _require_nonempty_string(event["task"], f"{event_path}.task")
        seq = _require_nonnegative_int(event["seq"], f"{event_path}.seq")
        if (task, seq) in task_seq:
            _fail(f"{event_path}.seq", f"duplicate task-local sequence {task!r}:{seq}")
        task_seq.add((task, seq))
        _require_nonempty_string(event["kind"], f"{event_path}.kind")
        _validate_nullable_id(event["object"], f"{event_path}.object")
        _validate_nullable_id(event["peer"], f"{event_path}.peer")
        _validate_source_ref(event["source"], f"{event_path}.source")


def _validate_origin(origin: Any, path: str) -> Mapping[str, Any]:
    origin = _require_object(origin, path)
    if "build_id" not in origin or "input_digest" not in origin:
        _fail(path, "origin requires build_id and input_digest")
    _require_nonempty_string(origin["build_id"], f"{path}.build_id")
    _require_nonempty_string(origin["input_digest"], f"{path}.input_digest")
    if "file_digest" in origin:
        _require_nonempty_string(
            origin["file_digest"], f"{path}.file_digest"
        )
    if "operation_ids" in origin:
        operation_ids = _require_array(origin["operation_ids"], f"{path}.operation_ids")
        seen: set[str] = set()
        for index, operation_id in enumerate(operation_ids):
            operation_id = _require_nonempty_string(operation_id, f"{path}.operation_ids[{index}]")
            if operation_id in seen:
                _fail(f"{path}.operation_ids[{index}]", f"duplicate operation id {operation_id!r}")
            seen.add(operation_id)
    if "event_ids" in origin:
        event_ids = _require_array(origin["event_ids"], f"{path}.event_ids")
        seen = set()
        for index, event_id in enumerate(event_ids):
            event_id = _require_nonempty_string(event_id, f"{path}.event_ids[{index}]")
            if event_id in seen:
                _fail(f"{path}.event_ids[{index}]", f"duplicate event id {event_id!r}")
            seen.add(event_id)
    if "complete" in origin:
        _require_bool(origin["complete"], f"{path}.complete")
    if "source" in origin:
        _validate_source_ref(origin["source"], f"{path}.source")
    _ensure_json_value(origin, path)
    return origin


def _validate_profile(profile: Any, path: str) -> None:
    _require_nonempty_string(profile, path)


def _parse_decimal(value: Any, path: str) -> int:
    if not isinstance(value, str) or not _DECIMAL_RE.fullmatch(value):
        _fail(path, "expected a canonical decimal string")
    return int(value, 10)


def _mul_const_coefficient(value: Any) -> int | None:
    if _is_int(value):
        return value
    if isinstance(value, str) and _DECIMAL_RE.fullmatch(value):
        return int(value, 10)
    if (
        isinstance(value, (list, tuple))
        and len(value) == 2
        and value[0] == "int"
    ):
        return _parse_decimal(value[1], "mul_const coefficient")
    return None


def _mul_const_parts(expr: Sequence[Any], path: str) -> tuple[Any, int, str]:
    if len(expr) != 3:
        _fail(path, "operator 'mul_const' expects an expression and coefficient")
    first = _mul_const_coefficient(expr[1])
    second = _mul_const_coefficient(expr[2])
    if first is not None and second is not None:
        _fail(path, "operator 'mul_const' has an ambiguous literal coefficient")
    if first is not None:
        return expr[2], first, f"{path}[2]"
    if second is not None:
        return expr[1], second, f"{path}[1]"
    _fail(path, "operator 'mul_const' requires an integer literal coefficient")
    raise AssertionError("unreachable")


def _expression_sort(
    expr: Any,
    symbols: Mapping[str, str],
    path: str,
) -> str:
    if not isinstance(expr, (list, tuple)) or not expr:
        _fail(path, "expected a non-empty expression array")
    if not isinstance(expr[0], str):
        _fail(f"{path}[0]", "expected an operator string")

    op = expr[0]
    if op == "v":
        if len(expr) != 2:
            _fail(path, "operator 'v' expects exactly one symbol")
        name = _require_nonempty_string(expr[1], f"{path}[1]")
        if name not in symbols:
            _fail(f"{path}[1]", f"unresolved symbol {name!r}")
        return symbols[name]

    if op == "int":
        if len(expr) != 2:
            _fail(path, "operator 'int' expects exactly one decimal literal")
        _parse_decimal(expr[1], f"{path}[1]")
        return "Int"

    if op == "bool":
        if len(expr) != 2:
            _fail(path, "operator 'bool' expects exactly one boolean")
        _require_bool(expr[1], f"{path}[1]")
        return "Bool"

    if op in {"and", "or", "implies", "eq"}:
        if len(expr) != 3:
            _fail(path, f"operator {op!r} expects exactly two operands")
        left = _expression_sort(expr[1], symbols, f"{path}[1]")
        right = _expression_sort(expr[2], symbols, f"{path}[2]")
        if op == "eq":
            if left != right:
                _fail(path, f"'eq' operands have different sorts: {left} != {right}")
        elif left != "Bool" or right != "Bool":
            _fail(path, f"operator {op!r} requires Boolean operands")
        return "Bool"

    if op in {"lt", "le"}:
        if len(expr) != 3:
            _fail(path, f"operator {op!r} expects exactly two operands")
        if _expression_sort(expr[1], symbols, f"{path}[1]") != "Int":
            _fail(f"{path}[1]", f"operator {op!r} requires Int operands")
        if _expression_sort(expr[2], symbols, f"{path}[2]") != "Int":
            _fail(f"{path}[2]", f"operator {op!r} requires Int operands")
        return "Bool"

    if op in {"add", "sub"}:
        if len(expr) != 3:
            _fail(path, f"operator {op!r} expects exactly two operands")
        if _expression_sort(expr[1], symbols, f"{path}[1]") != "Int":
            _fail(f"{path}[1]", f"operator {op!r} requires Int operands")
        if _expression_sort(expr[2], symbols, f"{path}[2]") != "Int":
            _fail(f"{path}[2]", f"operator {op!r} requires Int operands")
        return "Int"

    if op == "not":
        if len(expr) != 2:
            _fail(path, "operator 'not' expects exactly one operand")
        if _expression_sort(expr[1], symbols, f"{path}[1]") != "Bool":
            _fail(f"{path}[1]", "operator 'not' requires a Boolean operand")
        return "Bool"

    if op == "ite":
        if len(expr) != 4:
            _fail(path, "operator 'ite' expects condition, then, and else")
        condition = _expression_sort(expr[1], symbols, f"{path}[1]")
        if condition != "Bool":
            _fail(f"{path}[1]", "operator 'ite' requires a Boolean condition")
        then_sort = _expression_sort(expr[2], symbols, f"{path}[2]")
        else_sort = _expression_sort(expr[3], symbols, f"{path}[3]")
        if then_sort != else_sort:
            _fail(path, f"'ite' branches have different sorts: {then_sort} != {else_sort}")
        return then_sort

    if op == "mul_const":
        operand, _, operand_path = _mul_const_parts(expr, path)
        if _expression_sort(operand, symbols, operand_path) != "Int":
            _fail(operand_path, "operator 'mul_const' requires an Int expression")
        return "Int"

    if op == "in_bounds":
        if len(expr) != 3:
            _fail(path, "operator 'in_bounds' expects index and length")
        if _expression_sort(expr[1], symbols, f"{path}[1]") != "Int":
            _fail(f"{path}[1]", "operator 'in_bounds' requires Int operands")
        if _expression_sort(expr[2], symbols, f"{path}[2]") != "Int":
            _fail(f"{path}[2]", "operator 'in_bounds' requires Int operands")
        return "Bool"

    if op == "in_slice":
        if len(expr) != 4:
            _fail(path, "operator 'in_slice' expects low, high, and length")
        for index in (1, 2, 3):
            if _expression_sort(expr[index], symbols, f"{path}[{index}]") != "Int":
                _fail(f"{path}[{index}]", "operator 'in_slice' requires Int operands")
        return "Bool"

    _fail(f"{path}[0]", f"unknown operator {op!r}")
    raise AssertionError("unreachable")


def typecheck_expression(expr: Any, symbols: Mapping[str, str]) -> str:
    """Return ``Int`` or ``Bool`` for an RFC-0012 expression."""

    symbols = _require_object(symbols, "VCV1.symbols")
    for name, sort in symbols.items():
        _require_nonempty_string(name, "VCV1.symbols key")
        if sort not in {"Int", "Bool"}:
            _fail(f"VCV1.symbols[{name!r}]", "expected 'Int' or 'Bool'")
    return _expression_sort(expr, symbols, "expression")


def _canonical_expression(
    expr: Any,
    symbols: Mapping[str, str],
    path: str,
) -> list[Any]:
    sort = _expression_sort(expr, symbols, path)
    del sort
    op = expr[0]
    if op == "v":
        return ["v", expr[1]]
    if op == "int":
        return ["int", str(_parse_decimal(expr[1], f"{path}[1]"))]
    if op == "bool":
        return ["bool", expr[1]]
    if op in {"and", "or", "implies", "eq", "lt", "le", "add", "sub"}:
        return [
            op,
            _canonical_expression(expr[1], symbols, f"{path}[1]"),
            _canonical_expression(expr[2], symbols, f"{path}[2]"),
        ]
    if op == "not":
        return ["not", _canonical_expression(expr[1], symbols, f"{path}[1]")]
    if op == "ite":
        return [
            "ite",
            _canonical_expression(expr[1], symbols, f"{path}[1]"),
            _canonical_expression(expr[2], symbols, f"{path}[2]"),
            _canonical_expression(expr[3], symbols, f"{path}[3]"),
        ]
    if op == "mul_const":
        operand, coefficient, operand_path = _mul_const_parts(expr, path)
        return [
            "mul_const",
            _canonical_expression(operand, symbols, operand_path),
            str(coefficient),
        ]
    if op == "in_bounds":
        return [
            "in_bounds",
            _canonical_expression(expr[1], symbols, f"{path}[1]"),
            _canonical_expression(expr[2], symbols, f"{path}[2]"),
        ]
    if op == "in_slice":
        return [
            "in_slice",
            _canonical_expression(expr[1], symbols, f"{path}[1]"),
            _canonical_expression(expr[2], symbols, f"{path}[2]"),
            _canonical_expression(expr[3], symbols, f"{path}[3]"),
        ]
    _fail(f"{path}[0]", f"unknown operator {op!r}")
    raise AssertionError("unreachable")


def canonical_expression(expr: Any, symbols: Mapping[str, str]) -> list[Any]:
    """Type-check and normalize an expression for stable hashing."""

    typecheck_expression(expr, symbols)
    return _canonical_expression(expr, symbols, "expression")


def validate_vc_v1(vc: Mapping[str, Any]) -> None:
    """Validate a ``VCV1`` record, including expression typing."""

    path = "VCV1"
    vc = _require_object(vc, path)
    keys = {"version", "id", "scope", "profile", "origin", "symbols", "premises", "goal", "bound"}
    _require_exact_keys(vc, keys, keys, path)
    _require_version(vc, path)
    _require_nonempty_string(vc["id"], f"{path}.id")
    scope = vc["scope"]
    if scope not in {"program", "trace"}:
        _fail(f"{path}.scope", "expected 'program' or 'trace'")
    _validate_profile(vc["profile"], f"{path}.profile")
    origin = _validate_origin(vc["origin"], f"{path}.origin")

    symbols = _require_object(vc["symbols"], f"{path}.symbols")
    for name, sort in symbols.items():
        _require_nonempty_string(name, f"{path}.symbols key")
        if sort not in {"Int", "Bool"}:
            _fail(f"{path}.symbols[{name!r}]", "expected 'Int' or 'Bool'")

    premises = _require_array(vc["premises"], f"{path}.premises")
    premise_ids: set[str] = set()
    premise_keys = {"id", "basis", "ref", "expr"}
    for index, premise in enumerate(premises):
        premise_path = f"{path}.premises[{index}]"
        premise = _require_object(premise, premise_path)
        _require_exact_keys(premise, premise_keys, premise_keys, premise_path)
        premise_id = _require_nonempty_string(premise["id"], f"{premise_path}.id")
        if premise_id in premise_ids:
            _fail(f"{premise_path}.id", f"duplicate premise id {premise_id!r}")
        premise_ids.add(premise_id)
        basis = premise["basis"]
        if basis not in {"semantics", "path", "contract", "proved", "observation"}:
            _fail(f"{premise_path}.basis", f"unknown premise basis {basis!r}")
        if basis == "observation" and scope != "trace":
            _fail(f"{premise_path}.basis", "observation premises are legal only in trace scope")
        _require_nonempty_string(premise["ref"], f"{premise_path}.ref")
        if _expression_sort(premise["expr"], symbols, f"{premise_path}.expr") != "Bool":
            _fail(f"{premise_path}.expr", "premise expression must have sort Bool")

    if _expression_sort(vc["goal"], symbols, f"{path}.goal") != "Bool":
        _fail(f"{path}.goal", "goal expression must have sort Bool")

    bound = vc["bound"]
    if scope == "program":
        if bound is not None:
            _fail(f"{path}.bound", "program scope requires bound=null")
    else:
        if not isinstance(bound, Mapping) or not bound:
            _fail(f"{path}.bound", "trace scope requires a non-empty explicit bound")
        _ensure_json_value(bound, f"{path}.bound")
        if not isinstance(origin.get("complete"), bool):
            _fail(
                f"{path}.origin.complete",
                "trace scope requires complete to bind the cache to a complete capture",
            )


def _validate_unsat_core_evidence(core: Any, path: str) -> None:
    core = _require_object(core, path)
    keys = {
        "assertions",
        "premise_ids",
        "includes_negated_goal",
        "minimal",
        "deletion_checks",
    }
    _require_exact_keys(core, keys, keys, path)

    assertions = _require_array(core["assertions"], f"{path}.assertions")
    if not assertions:
        _fail(f"{path}.assertions", "expected at least one assertion label")
    seen_assertions: set[str] = set()
    for index, assertion in enumerate(assertions):
        assertion = _require_nonempty_string(
            assertion,
            f"{path}.assertions[{index}]",
        )
        if assertion in seen_assertions:
            _fail(
                f"{path}.assertions[{index}]",
                f"duplicate assertion label {assertion!r}",
            )
        seen_assertions.add(assertion)

    premise_ids = _require_array(core["premise_ids"], f"{path}.premise_ids")
    seen_premises: set[str] = set()
    for index, premise_id in enumerate(premise_ids):
        premise_id = _require_nonempty_string(
            premise_id,
            f"{path}.premise_ids[{index}]",
        )
        if premise_id in seen_premises:
            _fail(
                f"{path}.premise_ids[{index}]",
                f"duplicate premise id {premise_id!r}",
            )
        seen_premises.add(premise_id)

    includes_goal = _require_bool(
        core["includes_negated_goal"],
        f"{path}.includes_negated_goal",
    )
    if includes_goal != (NEGATED_GOAL_ASSERTION in seen_assertions):
        _fail(
            f"{path}.includes_negated_goal",
            "does not match the negated-goal assertion label",
        )

    minimal = _require_bool(core["minimal"], f"{path}.minimal")
    deletion_checks = _require_array(
        core["deletion_checks"],
        f"{path}.deletion_checks",
    )
    if minimal and not deletion_checks:
        _fail(
            f"{path}.deletion_checks",
            "minimal cores require deletion-check evidence",
        )
    for index, check in enumerate(deletion_checks):
        check_path = f"{path}.deletion_checks[{index}]"
        check = _require_object(check, check_path)
        check_keys = {"removed", "remaining", "status"}
        _require_exact_keys(check, check_keys, check_keys, check_path)
        _require_nonempty_string(check["removed"], f"{check_path}.removed")
        remaining = _require_array(check["remaining"], f"{check_path}.remaining")
        seen_remaining: set[str] = set()
        for remaining_index, assertion in enumerate(remaining):
            assertion = _require_nonempty_string(
                assertion,
                f"{check_path}.remaining[{remaining_index}]",
            )
            if assertion in seen_remaining:
                _fail(
                    f"{check_path}.remaining[{remaining_index}]",
                    f"duplicate assertion label {assertion!r}",
                )
            seen_remaining.add(assertion)
        if check["status"] not in {
            "sat",
            "unsat",
            "unknown",
            "unsupported",
            "error",
        }:
            _fail(f"{check_path}.status", "invalid deletion-check status")
    _ensure_json_value(core, path)


def validate_result_v1(result: Mapping[str, Any]) -> None:
    """Validate a ``ResultV1`` record."""

    path = "ResultV1"
    result = _require_object(result, path)
    keys = {"version", "vc_id", "scope", "status", "reason", "evidence"}
    _require_exact_keys(result, keys, keys, path)
    _require_version(result, path)
    _require_nonempty_string(result["vc_id"], f"{path}.vc_id")
    scope = result["scope"]
    if scope not in {"program", "trace"}:
        _fail(f"{path}.scope", "expected 'program' or 'trace'")
    status = result["status"]
    if status not in ALL_STATUSES:
        _fail(f"{path}.status", f"unknown status {status!r}")
    if scope not in STATUS_SCOPE_MATRIX[status]:
        allowed = "/".join(sorted(STATUS_SCOPE_MATRIX[status]))
        _fail(
            f"{path}.scope",
            f"status {status!r} is legal only in {allowed} scope",
        )
    if not isinstance(result["reason"], str):
        _fail(f"{path}.reason", "expected a string")
    evidence = _require_object(result["evidence"], f"{path}.evidence")
    if "unsat_core" in evidence:
        _validate_unsat_core_evidence(
            evidence["unsat_core"],
            f"{path}.evidence.unsat_core",
        )
    _ensure_json_value(evidence, f"{path}.evidence")


def validate_solver_identity(solver: Mapping[str, Any]) -> None:
    path = "solver"
    solver = _require_object(solver, path)
    if not {"binary", "version", "options", "timeout_seconds"} <= set(solver):
        _fail(
            path,
            "solver identity requires binary, version, options, and timeout_seconds",
        )
    _require_nonempty_string(solver["binary"], f"{path}.binary")
    _require_nonempty_string(solver["version"], f"{path}.version")
    options = _require_array(solver["options"], f"{path}.options")
    for index, option in enumerate(options):
        if not isinstance(option, str):
            _fail(f"{path}.options[{index}]", "expected a string")
    timeout = solver["timeout_seconds"]
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        _fail(f"{path}.timeout_seconds", "expected a positive number")
    if timeout <= 0:
        _fail(f"{path}.timeout_seconds", "expected a positive number")
    _ensure_json_value(solver, path)


def validate_minimization_provenance(provenance: Mapping[str, Any]) -> None:
    path = "ProofArtifactV1.minimization"
    provenance = _require_object(provenance, path)
    _require_exact_keys(provenance, {"unsat_core", "replay"}, {"unsat_core", "replay"}, path)

    core = _require_object(provenance["unsat_core"], f"{path}.unsat_core")
    core_allowed = {
        "mode",
        "assertion_ids",
        "minimal",
        "deletion_checks",
        "deleted_assertion_ids",
        "note",
    }
    _require_exact_keys(core, {"mode", "assertion_ids", "minimal"}, core_allowed, f"{path}.unsat_core")
    if core["mode"] not in {"not_applicable", "deletion_check", "sufficient_subset"}:
        _fail(f"{path}.unsat_core.mode", "invalid unsat-core provenance mode")
    assertion_ids = _require_array(core["assertion_ids"], f"{path}.unsat_core.assertion_ids")
    seen_assertions: set[str] = set()
    for index, assertion_id in enumerate(assertion_ids):
        assertion_id = _require_nonempty_string(
            assertion_id,
            f"{path}.unsat_core.assertion_ids[{index}]",
        )
        if assertion_id in seen_assertions:
            _fail(
                f"{path}.unsat_core.assertion_ids[{index}]",
                f"duplicate assertion id {assertion_id!r}",
            )
        seen_assertions.add(assertion_id)
    minimal = _require_bool(core["minimal"], f"{path}.unsat_core.minimal")
    if minimal and core["mode"] != "deletion_check":
        _fail(f"{path}.unsat_core.minimal", "minimality requires deletion_check provenance")
    if core["mode"] == "deletion_check":
        if "deletion_checks" not in core:
            _fail(
                f"{path}.unsat_core.deletion_checks",
                "deletion_check provenance requires the number of deletion checks",
            )
        deletion_checks = _require_nonnegative_int(
            core["deletion_checks"],
            f"{path}.unsat_core.deletion_checks",
        )
        if minimal and deletion_checks == 0:
            _fail(
                f"{path}.unsat_core.deletion_checks",
                "minimality requires at least one successful deletion check",
            )
    elif "deletion_checks" in core:
        _require_nonnegative_int(
            core["deletion_checks"],
            f"{path}.unsat_core.deletion_checks",
        )
    if "deleted_assertion_ids" in core:
        deleted = _require_array(
            core["deleted_assertion_ids"],
            f"{path}.unsat_core.deleted_assertion_ids",
        )
        for index, assertion_id in enumerate(deleted):
            _require_nonempty_string(
                assertion_id,
                f"{path}.unsat_core.deleted_assertion_ids[{index}]",
            )
    if "note" in core and not isinstance(core["note"], str):
        _fail(f"{path}.unsat_core.note", "expected a string")

    replay = _require_object(provenance["replay"], f"{path}.replay")
    replay_allowed = {
        "status",
        "shrink_budget",
        "attempts",
        "causal_event_ids",
        "shrunk_event_ids",
        "note",
    }
    _require_exact_keys(replay, {"status", "shrink_budget"}, replay_allowed, f"{path}.replay")
    if replay["status"] not in {
        "not_applicable",
        "not_attempted",
        "passed",
        "failed",
        "budget_exhausted",
    }:
        _fail(f"{path}.replay.status", "invalid replay provenance status")
    _require_nonnegative_int(replay["shrink_budget"], f"{path}.replay.shrink_budget")
    if "attempts" in replay:
        _require_nonnegative_int(replay["attempts"], f"{path}.replay.attempts")
    for field in ("causal_event_ids", "shrunk_event_ids"):
        if field in replay:
            event_ids = _require_array(replay[field], f"{path}.replay.{field}")
            seen_events: set[str] = set()
            for index, event_id in enumerate(event_ids):
                event_id = _require_nonempty_string(
                    event_id,
                    f"{path}.replay.{field}[{index}]",
                )
                if event_id in seen_events:
                    _fail(
                        f"{path}.replay.{field}[{index}]",
                        f"duplicate event id {event_id!r}",
                    )
                seen_events.add(event_id)
    if "note" in replay and not isinstance(replay["note"], str):
        _fail(f"{path}.replay.note", "expected a string")


def validate_source_map(source_map: Sequence[Mapping[str, Any]]) -> None:
    path = "ProofArtifactV1.source_map"
    source_map = _require_array(source_map, path)
    for index, entry in enumerate(source_map):
        entry_path = f"{path}[{index}]"
        entry = _require_object(entry, entry_path)
        keys = {"kind", "ref", "source"}
        _require_exact_keys(entry, keys, keys, entry_path)
        if entry["kind"] not in {"origin", "premise"}:
            _fail(f"{entry_path}.kind", "expected 'origin' or 'premise'")
        _require_nonempty_string(entry["ref"], f"{entry_path}.ref")
        _validate_source_ref(entry["source"], f"{entry_path}.source")


def _normalize_solver_identity(solver: Mapping[str, Any]) -> dict[str, Any]:
    validate_solver_identity(solver)
    return copy.deepcopy(dict(solver))


def _normalize_dependencies(
    dependencies: Iterable[Any],
) -> list[Any]:
    normalized: list[Any] = []
    for index, dependency in enumerate(dependencies):
        path = f"dependencies[{index}]"
        if isinstance(dependency, str):
            _require_nonempty_string(dependency, path)
            normalized.append(dependency)
            continue
        if isinstance(dependency, Mapping) and dependency:
            _ensure_json_value(dependency, path)
            normalized.append(copy.deepcopy(dict(dependency)))
            continue
        _fail(path, "expected a non-empty dependency name or object")
    normalized.sort(key=canonical_json)
    return normalized


def _dependency_ids(dependency: Any) -> set[str]:
    if isinstance(dependency, str):
        return {dependency}
    if not isinstance(dependency, Mapping):
        return set()
    identifiers: set[str] = set()
    for field in ("id", "ref", "proof_id", "cache_key", "key"):
        value = dependency.get(field)
        if isinstance(value, str) and value:
            identifiers.add(value)
    return identifiers


def _dependency_artifact(dependency: Any) -> Mapping[str, Any] | None:
    if not isinstance(dependency, Mapping):
        return None
    for field in ("artifact", "proof", "proof_artifact"):
        artifact = dependency.get(field)
        if isinstance(artifact, Mapping):
            return artifact
    if {"cache_key", "vc", "result"} <= set(dependency):
        return dependency
    return None


def _expression_variables(expr: Any) -> set[str]:
    if not isinstance(expr, (list, tuple)) or not expr:
        return set()
    if expr[0] == "v" and len(expr) == 2 and isinstance(expr[1], str):
        return {expr[1]}
    variables: set[str] = set()
    for operand in expr[1:]:
        variables.update(_expression_variables(operand))
    return variables


def _canonical_conjuncts(
    expr: Any,
    symbols: Mapping[str, str],
    path: str,
) -> tuple[str, ...]:
    canonical = _canonical_expression(expr, symbols, path)

    def split(item: list[Any]) -> tuple[str, ...]:
        if item[0] == "and":
            return split(item[1]) + split(item[2])
        sorts = {name: symbols[name] for name in _expression_variables(item)}
        return (canonical_json([item, sorts]),)

    return split(canonical)


def _proof_premise_requirements(
    artifact: Mapping[str, Any],
    premise: Mapping[str, Any],
    vc: Mapping[str, Any],
    dependency: Mapping[str, Any],
) -> tuple[tuple[str, str], ...]:
    validate_proof_artifact(artifact)
    proof_vc = artifact["vc"]
    result = artifact["result"]
    if proof_vc["scope"] != "program" or result["scope"] != "program":
        _fail(
            f"VCV1.premises[{premise['id']}]",
            f"proved premise {premise['ref']!r} requires a program-scope proof",
        )
    if result["status"] != "proved":
        _fail(
            f"VCV1.premises[{premise['id']}]",
            f"proved premise {premise['ref']!r} requires status 'proved', "
            f"got {result['status']!r}",
        )

    for field in ("status", "result_status"):
        declared_status = dependency.get(field)
        if declared_status is not None and declared_status != result["status"]:
            _fail(
                f"VCV1.premises[{premise['id']}]",
                f"dependency {premise['ref']!r} declares contradictory status "
                f"{declared_status!r}",
            )
    declared_scope = dependency.get("scope")
    if declared_scope is not None and declared_scope != proof_vc["scope"]:
        _fail(
            f"VCV1.premises[{premise['id']}]",
            f"dependency {premise['ref']!r} declares contradictory scope "
            f"{declared_scope!r}",
        )

    declared_digest = dependency.get("digest", dependency.get("cache_key"))
    if declared_digest is not None and declared_digest != artifact["cache_key"]:
        _fail(
            f"VCV1.premises[{premise['id']}]",
            f"dependency digest does not match proof {premise['ref']!r}",
        )

    parent_symbols = vc["symbols"]
    proof_symbols = proof_vc["symbols"]
    target_expr = premise["expr"]
    target_canonical = _canonical_expression(
        target_expr,
        parent_symbols,
        f"premise[{premise['id']}]",
    )
    proof_canonical = _canonical_expression(
        proof_vc["goal"],
        proof_symbols,
        f"proof[{premise['ref']}].goal",
    )
    if target_canonical != proof_canonical:
        _fail(
            f"VCV1.premises[{premise['id']}]",
            f"dependency {premise['ref']!r} does not establish the exact premise",
        )
    for name in _expression_variables(target_expr):
        if parent_symbols.get(name) != proof_symbols.get(name):
            _fail(
                f"VCV1.premises[{premise['id']}]",
                f"dependency {premise['ref']!r} changes the sort of {name!r}",
            )

    requirements: list[tuple[str, str]] = []
    for proof_premise in proof_vc["premises"]:
        if proof_premise["basis"] == "observation":
            _fail(
                f"VCV1.premises[{premise['id']}]",
                f"dependency {premise['ref']!r} uses inapplicable "
                f"{proof_premise['basis']!r} assumptions",
            )
        proof_terms = _canonical_conjuncts(
            proof_premise["expr"],
            proof_symbols,
            f"proof[{premise['ref']}].premises[{proof_premise['id']}]",
        )
        requirements.extend((proof_premise["basis"], term) for term in proof_terms)
    return tuple(requirements)


def validate_proved_dependencies(
    vc: Mapping[str, Any],
    dependencies: Iterable[Any],
) -> None:
    """Require every ``basis="proved"`` premise to have a validated dependency."""

    validate_vc_v1(vc)
    normalized = _normalize_dependencies(dependencies)
    symbols = vc["symbols"]
    established = set(_canonical_conjuncts(["bool", True], symbols, "true"))
    for item in vc["premises"]:
        if item["basis"] in {"semantics", "path", "contract"}:
            established.update(
                _canonical_conjuncts(item["expr"], symbols, "premise")
            )

    unresolved: dict[str, tuple[Mapping[str, Any], tuple[tuple[str, str], ...]]] = {}
    for premise in vc["premises"]:
        if premise["basis"] != "proved":
            continue
        dependency_ref = premise["ref"]
        matching = [
            dependency
            for dependency in normalized
            if dependency_ref in _dependency_ids(dependency)
        ]
        if len(matching) != 1:
            _fail(
                f"VCV1.premises[{premise['id']}]",
                "proved premise requires exactly one resolved dependency named "
                f"{dependency_ref!r}",
            )
        dependency = matching[0]
        if not isinstance(dependency, Mapping):
            _fail(
                f"VCV1.premises[{premise['id']}]",
                f"proved premise {dependency_ref!r} requires an embedded proof artifact",
            )
        artifact = _dependency_artifact(dependency)
        if artifact is None:
            _fail(
                f"VCV1.premises[{premise['id']}]",
                f"proved premise {dependency_ref!r} does not resolve to a proof artifact",
            )
        requirements = _proof_premise_requirements(artifact, premise, vc, dependency)
        unresolved[premise["id"]] = (premise, requirements)

    # An unresolved proof cannot contribute assumptions to any other proof.
    while unresolved:
        pending = len(unresolved)
        for premise_id, (premise, requirements) in list(unresolved.items()):
            if all(term in established for _, term in requirements):
                established.update(
                    _canonical_conjuncts(
                        premise["expr"],
                        symbols,
                        f"premise[{premise_id}]",
                    )
                )
                del unresolved[premise_id]
        if len(unresolved) == pending:
            premise, requirements = next(iter(unresolved.values()))
            basis = next(basis for basis, term in requirements if term not in established)
            _fail(
                f"VCV1.premises[{premise['id']}]",
                f"dependency {premise['ref']!r} has an unestablished {basis!r} "
                "assumption (cyclic or unresolved proved premises)",
            )


def canonical_json(value: Any) -> str:
    """Serialize JSON deterministically for cache identities and artifacts."""

    _ensure_json_value(value)
    return json.dumps(
        value,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def compute_payload_digest(
    vc: Mapping[str, Any],
    result: Mapping[str, Any],
    *,
    dependencies: Iterable[Any],
    prelude_digest: str,
    emitter_digest: str,
    solver: Mapping[str, Any],
    why3_driver: Mapping[str, Any] | str | None,
    minimization: Mapping[str, Any],
) -> str:
    """Bind the stored verdict, evidence, and provenance to one digest."""

    payload = {
        "domain": PAYLOAD_DIGEST_DOMAIN,
        "contract": CONTRACT_VERSION,
        "vc": copy.deepcopy(dict(vc)),
        "result": copy.deepcopy(dict(result)),
        "dependencies": _normalize_dependencies(dependencies),
        "prelude_digest": prelude_digest,
        "emitter_digest": emitter_digest,
        "solver": copy.deepcopy(dict(solver)),
        "why3_driver": copy.deepcopy(why3_driver),
        "minimization": copy.deepcopy(dict(minimization)),
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _canonical_vc_identity(vc: Mapping[str, Any]) -> dict[str, Any]:
    validate_vc_v1(vc)
    symbols = dict(vc["symbols"])
    premises = []
    for premise in vc["premises"]:
        premises.append(
            {
                "id": premise["id"],
                "basis": premise["basis"],
                "expr": _canonical_expression(
                    premise["expr"],
                    symbols,
                    f"premise[{premise['id']}]",
                ),
            }
        )
    premises.sort(key=canonical_json)

    identity: dict[str, Any] = {
        "scope": vc["scope"],
        "profile": copy.deepcopy(vc["profile"]),
        "origin": {
            "input_digest": vc["origin"]["input_digest"],
        },
        "symbols": dict(sorted(symbols.items())),
        "premises": premises,
        "goal": _canonical_expression(vc["goal"], symbols, "goal"),
        "bound": copy.deepcopy(vc["bound"]),
    }
    if vc["scope"] == "trace":
        complete = vc["origin"].get("complete")
        if not isinstance(complete, bool):
            _fail(
                "VCV1.origin.complete",
                "trace cache identity requires an explicit capture-completeness bit",
            )
        identity["trace"] = {
            "build_id": vc["origin"]["build_id"],
            "complete": complete,
        }
    return identity


def build_cache_identity(
    vc: Mapping[str, Any],
    *,
    dependencies: Iterable[Any],
    prelude_digest: str,
    emitter_digest: str,
    solver: Mapping[str, Any],
    why3_driver: Mapping[str, Any] | str | None = None,
) -> dict[str, Any]:
    """Build the complete, source-location-independent proof cache identity."""

    _require_nonempty_string(prelude_digest, "prelude_digest")
    _require_nonempty_string(emitter_digest, "emitter_digest")
    solver_identity = _normalize_solver_identity(solver)
    if why3_driver is not None:
        if isinstance(why3_driver, str):
            _require_nonempty_string(why3_driver, "why3_driver")
        elif isinstance(why3_driver, Mapping) and why3_driver:
            _ensure_json_value(why3_driver, "why3_driver")
        else:
            _fail("why3_driver", "expected null, a non-empty string, or an object")

    return {
        "domain": CACHE_IDENTITY_DOMAIN,
        "contract": CONTRACT_VERSION,
        "semantic_vc": _canonical_vc_identity(vc),
        "dependencies": _normalize_dependencies(dependencies),
        "prelude_digest": prelude_digest,
        "emitter_digest": emitter_digest,
        "solver": solver_identity,
        "why3_driver": copy.deepcopy(why3_driver),
    }


def compute_cache_key(
    vc: Mapping[str, Any],
    *,
    dependencies: Iterable[Any] = (),
    prelude_digest: str,
    emitter_digest: str,
    solver: Mapping[str, Any],
    why3_driver: Mapping[str, Any] | str | None = None,
) -> str:
    """Return the SHA-256 content address for a semantic proof obligation."""

    identity = build_cache_identity(
        vc,
        dependencies=dependencies,
        prelude_digest=prelude_digest,
        emitter_digest=emitter_digest,
        solver=solver,
        why3_driver=why3_driver,
    )
    return hashlib.sha256(canonical_json(identity).encode("utf-8")).hexdigest()


def default_minimization_provenance() -> dict[str, Any]:
    return {
        "unsat_core": {
            "mode": "not_applicable",
            "assertion_ids": [],
            "minimal": False,
        },
        "replay": {
            "status": "not_applicable",
            "shrink_budget": 0,
            "attempts": 0,
        },
    }


def make_minimization_provenance(
    *,
    unsat_core_mode: str = "not_applicable",
    assertion_ids: Iterable[str] = (),
    minimal: bool = False,
    deletion_checks: int | None = None,
    deleted_assertion_ids: Iterable[str] = (),
    replay_status: str = "not_applicable",
    shrink_budget: int = 0,
    replay_attempts: int = 0,
    causal_event_ids: Iterable[str] = (),
    shrunk_event_ids: Iterable[str] = (),
) -> dict[str, Any]:
    """Construct and validate explicit minimization/replay provenance."""

    unsat_core: dict[str, Any] = {
        "mode": unsat_core_mode,
        "assertion_ids": list(assertion_ids),
        "minimal": minimal,
    }
    if deletion_checks is not None:
        unsat_core["deletion_checks"] = deletion_checks
    deleted = list(deleted_assertion_ids)
    if deleted:
        unsat_core["deleted_assertion_ids"] = deleted

    replay: dict[str, Any] = {
        "status": replay_status,
        "shrink_budget": shrink_budget,
        "attempts": replay_attempts,
    }
    causal = list(causal_event_ids)
    if causal:
        replay["causal_event_ids"] = causal
    shrunk = list(shrunk_event_ids)
    if shrunk:
        replay["shrunk_event_ids"] = shrunk

    provenance = {"unsat_core": unsat_core, "replay": replay}
    validate_minimization_provenance(provenance)
    return provenance


def _normalize_minimization(provenance: Mapping[str, Any] | None) -> dict[str, Any]:
    if provenance is None:
        return default_minimization_provenance()
    validate_minimization_provenance(provenance)
    return copy.deepcopy(dict(provenance))


def _derive_minimization(result: Mapping[str, Any]) -> dict[str, Any]:
    provenance = default_minimization_provenance()
    evidence = result.get("evidence")
    if isinstance(evidence, Mapping):
        core = evidence.get("unsat_core")
        if isinstance(core, Mapping):
            raw_ids = core.get("premise_ids", core.get("assertions", ()))
            assertion_ids = [
                value
                for value in (
                    raw_ids if isinstance(raw_ids, (list, tuple)) else ()
                )
                if isinstance(value, str) and value
            ]
            if not assertion_ids:
                raw_ids = core.get("assertions", ())
                assertion_ids = [
                    value
                    for value in (
                        raw_ids if isinstance(raw_ids, (list, tuple)) else ()
                    )
                    if isinstance(value, str) and value
                ]
            deletion_checks = core.get("deletion_checks")
            deletion_checks = (
                deletion_checks
                if isinstance(deletion_checks, (list, tuple))
                else ()
            )
            if assertion_ids:
                if core.get("minimal") is True and deletion_checks:
                    provenance["unsat_core"] = {
                        "mode": "deletion_check",
                        "assertion_ids": assertion_ids,
                        "minimal": True,
                        "deletion_checks": len(deletion_checks),
                        "deleted_assertion_ids": [
                            check["removed"]
                            for check in deletion_checks
                            if isinstance(check, Mapping)
                            and check.get("status") == "unsat"
                            and isinstance(check.get("removed"), str)
                            and check["removed"]
                        ],
                        "note": "derived from backend unsat-core deletion checks",
                    }
                else:
                    provenance["unsat_core"] = {
                        "mode": "sufficient_subset",
                        "assertion_ids": assertion_ids,
                        "minimal": False,
                    }
        elif isinstance(core, (list, tuple)):
            assertion_ids = [value for value in core if isinstance(value, str) and value]
            if assertion_ids:
                provenance["unsat_core"] = {
                    "mode": "sufficient_subset",
                    "assertion_ids": assertion_ids,
                    "minimal": False,
                }

        replay = evidence.get("replay")
        if isinstance(replay, Mapping):
            status = replay.get("status")
            if status not in {
                "not_applicable",
                "not_attempted",
                "passed",
                "failed",
                "budget_exhausted",
            }:
                status = "not_attempted"
            budget = replay.get("shrink_budget", 0)
            if not _is_int(budget) or budget < 0:
                budget = 0
            attempts = replay.get("attempts", 0)
            if not _is_int(attempts) or attempts < 0:
                attempts = 0
            derived_replay: dict[str, Any] = {
                "status": status,
                "shrink_budget": budget,
                "attempts": attempts,
            }
            for field in ("causal_event_ids", "shrunk_event_ids"):
                values = replay.get(field)
                if isinstance(values, (list, tuple)):
                    event_ids = [
                        value for value in values if isinstance(value, str) and value
                    ]
                    if event_ids:
                        derived_replay[field] = event_ids
            provenance["replay"] = derived_replay
        elif result.get("status") in {"countermodel", "witness"}:
            provenance["replay"] = {
                "status": "not_attempted",
                "shrink_budget": 0,
                "attempts": 0,
            }
    validate_minimization_provenance(provenance)
    return provenance


def source_map_for_vc(vc: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Create a current-source map for an obligation.

    The semantic cache identity intentionally omits source locations.  The
    mapping below is regenerated on every lookup so a cache hit follows moved
    operations while retaining the semantic refs stored in the obligation.
    """

    validate_vc_v1(vc)
    origin = vc["origin"]
    source = copy.deepcopy(origin.get("source"))
    if source is None and "span" in origin:
        span = copy.deepcopy(origin["span"])
        if isinstance(span, Mapping) and "file" not in span and "file" in origin:
            span = {"file": origin["file"], **span}
        source = span
    origin_ref = vc["id"]
    for field in ("operation_ids", "event_ids"):
        values = origin.get(field)
        if values:
            origin_ref = values[0]
            break

    entries: list[dict[str, Any]] = [
        {"kind": "origin", "ref": origin_ref, "source": source}
    ]
    seen: set[tuple[str, str]] = {("origin", origin_ref)}
    for premise in vc["premises"]:
        key = ("premise", premise["ref"])
        if key in seen:
            continue
        seen.add(key)
        entries.append(
            {
                "kind": "premise",
                "ref": premise["ref"],
                "source": copy.deepcopy(source),
            }
        )
    return entries


def _has_smt_error_evidence(result: Mapping[str, Any]) -> bool:
    evidence = result.get("evidence")
    if not isinstance(evidence, Mapping):
        return False
    if evidence.get("kind") in INPUT_ERROR_KINDS:
        return False
    if evidence.get("smt_error") is True:
        return True
    if evidence.get("timeout") is True:
        return True
    if isinstance(evidence.get("error"), str) and evidence["error"]:
        return True
    for field in ("solver_transcript", "transcript", "stdout", "stderr"):
        text = evidence.get(field)
        if isinstance(text, str) and re.search(r"\(error\s", text):
            return True
    return False


def _result_exit_code(result: Mapping[str, Any]) -> int:
    status = result["status"]
    if status == "error":
        evidence = result.get("evidence")
        if (
            isinstance(evidence, Mapping)
            and evidence.get("kind") in INPUT_ERROR_KINDS
        ):
            return 2
    return VERDICT_EXIT_CODES[status]


def _require_evidence_status(
    evidence: Mapping[str, Any],
    field: str,
    expected: str,
) -> None:
    phase = evidence.get(field)
    if not isinstance(phase, Mapping):
        _fail(f"ResultV1.evidence.{field}", "expected solver phase evidence")
    status = phase.get("status")
    if status != expected:
        _fail(
            f"ResultV1.evidence.{field}.status",
            f"expected {expected!r}, got {status!r}",
        )


def _validate_core_presence(
    evidence: Mapping[str, Any],
    *,
    include_goal: bool | None,
    vc: Mapping[str, Any] | None = None,
) -> None:
    core = evidence.get("unsat_core")
    _validate_unsat_core_evidence(core, "ResultV1.evidence.unsat_core")
    if include_goal is not None:
        includes_goal = core.get("includes_negated_goal")
        if includes_goal is not include_goal:
            _fail(
                "ResultV1.evidence.unsat_core.includes_negated_goal",
                f"expected {include_goal!r}",
            )
    if vc is None:
        return

    selected_premise_ids: list[str] = []
    assertions = core["assertions"]
    for assertion in assertions:
        if assertion == NEGATED_GOAL_ASSERTION:
            continue
        match = re.fullmatch(r"rfc12_premise_([0-9]+)", assertion)
        if match is None or int(match.group(1)) >= len(vc["premises"]):
            _fail(
                "ResultV1.evidence.unsat_core.assertions",
                f"unknown assertion label {assertion!r}",
            )
        selected_premise_ids.append(vc["premises"][int(match.group(1))]["id"])
    if set(core["premise_ids"]) != set(selected_premise_ids):
        _fail(
            "ResultV1.evidence.unsat_core.premise_ids",
            "does not match the selected premise assertions",
        )

    def known_assertion(assertion: str) -> bool:
        if assertion == NEGATED_GOAL_ASSERTION:
            return True
        match = re.fullmatch(r"rfc12_premise_([0-9]+)", assertion)
        return match is not None and int(match.group(1)) < len(vc["premises"])

    for index, check in enumerate(core["deletion_checks"]):
        if not known_assertion(check["removed"]):
            _fail(
                f"ResultV1.evidence.unsat_core.deletion_checks[{index}].removed",
                "does not name a VC assertion",
            )
        for remaining in check["remaining"]:
            if not known_assertion(remaining):
                _fail(
                    f"ResultV1.evidence.unsat_core.deletion_checks[{index}].remaining",
                    f"unknown assertion label {remaining!r}",
                )


def _validate_solver_evidence(evidence: Mapping[str, Any]) -> None:
    solver = evidence.get("solver")
    if not isinstance(solver, Mapping):
        tools = evidence.get("tools")
        solver = tools.get("z3") if isinstance(tools, Mapping) else None
    if not isinstance(solver, Mapping):
        _fail("ResultV1.evidence.solver", "solver identity evidence is required")
    if solver.get("available") is False:
        _fail("ResultV1.evidence.solver.available", "solver is not available")
    version = solver.get("version")
    if not _require_nonempty_string(version, "ResultV1.evidence.solver.version").strip():
        _fail("ResultV1.evidence.solver.version", "expected a non-blank version")
    if not any(
        isinstance(solver.get(field), str) and solver[field]
        for field in ("binary", "path")
    ):
        _fail("ResultV1.evidence.solver", "solver binary/path is required")
    options = solver.get("options")
    if options is not None:
        options = _require_array(options, "ResultV1.evidence.solver.options")
        for index, option in enumerate(options):
            if not isinstance(option, str):
                _fail(
                    f"ResultV1.evidence.solver.options[{index}]",
                    "expected a string",
                )


def _validate_conclusive_evidence(
    result: Mapping[str, Any],
    vc: Mapping[str, Any] | None,
) -> None:
    if (
        vc is not None
        and vc["scope"] == "trace"
        and vc["origin"].get("complete") is not True
        and result["status"] in TRACE_STATUSES
    ):
        _fail(
            "ResultV1.status",
            "incomplete trace captures cannot support conclusive trace results",
        )
    evidence = result.get("evidence")
    if not isinstance(evidence, Mapping) or not evidence:
        _fail("ResultV1.evidence", "conclusive results require non-empty evidence")
    _validate_solver_evidence(evidence)

    status = result["status"]
    if status == "infeasible":
        _require_evidence_status(evidence, "feasibility", "unsat")
        _validate_core_presence(evidence, include_goal=False, vc=vc)
        return

    _require_evidence_status(evidence, "feasibility", "sat")
    if status in {"proved", "no_witness_within_bound"}:
        _require_evidence_status(evidence, "refutation", "unsat")
        _validate_core_presence(evidence, include_goal=True, vc=vc)
        return

    if status in {"countermodel", "witness"}:
        _require_evidence_status(evidence, "refutation", "sat")
        model = evidence.get("model")
        if not isinstance(model, Mapping):
            _fail("ResultV1.evidence.model", "expected a countermodel object")
        if vc is not None and not set(vc["symbols"]) <= set(model):
            _fail(
                "ResultV1.evidence.model",
                "countermodel does not bind every declared symbol",
            )


def is_cacheable_result(
    result: Mapping[str, Any],
    *,
    vc: Mapping[str, Any] | None = None,
) -> bool:
    """Return whether a result may be published as a proof-cache hit."""

    if not isinstance(result, Mapping):
        return False
    status = result.get("status")
    if status in NON_CACHEABLE_STATUSES or status not in ALL_STATUSES:
        return False
    if _has_smt_error_evidence(result):
        return False
    try:
        _validate_conclusive_evidence(result, vc)
    except ContractValidationError:
        return False
    return True


def predictive_vc_id(kind: str, vc: Mapping[str, Any]) -> str:
    """Compute the hunter's content-addressed schedule or candidate ID."""
    payload = {key: value for key, value in vc.items() if key != "id"}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return f"{kind}:{hashlib.sha256(encoded).hexdigest()}"


_PREDICTIVE_SMT_OPERATORS = {
    "and": "and", "or": "or", "implies": "=>", "eq": "=", "lt": "<", "le": "<=",
    "add": "+", "sub": "-", "not": "not", "ite": "ite",
}


def _predictive_smt_expr(expr: Sequence[Any], names: Mapping[str, str]) -> str:
    op, *args = expr
    if op == "v":
        return names[args[0]]
    if op == "int":
        value = int(args[0])
        return str(value) if value >= 0 else f"(- {-value})"
    if op == "bool":
        return "true" if args[0] else "false"
    if op == "mul_const":
        operand, coefficient, _ = _mul_const_parts(expr, "VCV1.expression")
        operand_smt = _predictive_smt_expr(operand, names)
        coefficient_smt = _predictive_smt_expr(["int", str(coefficient)], names)
        return f"(* {operand_smt} {coefficient_smt})"
    operator = _PREDICTIVE_SMT_OPERATORS.get(op)
    if operator is None:
        _fail("VCV1.expression", f"unsupported predictive SMT operator {op!r}")
    return f"({operator} {' '.join(_predictive_smt_expr(arg, names) for arg in args)})"


def predictive_smt_query(
    vc: Mapping[str, Any], *, negate_goal: bool = False,
) -> tuple[str, dict[str, str]]:
    """Emit the query stored in predictive hunter evidence."""
    symbols = vc["symbols"]
    # Preserve schedule order even when JSON serialization sorts symbol keys.
    steps = [f"step_{index}" for index in range(len(symbols))]
    ordered_symbols = steps if set(steps) == symbols.keys() else symbols
    names = {name: f"s{index}" for index, name in enumerate(ordered_symbols)}
    lines = ["(set-option :print-success false)", "(set-option :produce-models true)",
             "(set-option :produce-unsat-cores true)", "(set-logic QF_LIA)"]
    lines.extend(f"(declare-const {alias} {symbols[name]})" for name, alias in names.items())
    for index, premise in enumerate(vc["premises"]):
        assertion = _predictive_smt_expr(premise["expr"], names)
        lines.append(f"(assert (! {assertion} :named a{index}))")
    if negate_goal:
        goal = _predictive_smt_expr(vc["goal"], names)
        lines.append(f"(assert (! (not {goal}) :named negated_goal))")
    return "\n".join([*lines, "(check-sat)", ""]), names


def validate_capture_infeasibility(vc: Mapping[str, Any], capture: Any) -> None:
    """Bind infeasible full-schedule evidence to a predictive trace obligation."""
    path = "ResultV1.evidence.capture_feasibility"
    capture = _require_object(capture, path)
    full = _require_object(capture.get("vc"), f"{path}.vc")
    validate_vc_v1(full)
    if vc["scope"] != "trace" or full["scope"] != "trace":
        _fail(path, "capture infeasibility requires trace obligations")
    if full["id"] != predictive_vc_id("schedule", full) or full["id"] == vc["id"]:
        _fail(f"{path}.vc.id", "expected the full-capture schedule ID")
    if full["goal"] != ["bool", True] or full["origin"].get("focus_event_ids") != []:
        _fail(f"{path}.vc", "expected an unfocused full-capture schedule")
    origin = vc["origin"]
    if origin.get("complete") is not True or not origin.get("event_ids"):
        _fail(path, "expected a complete capture with event IDs")
    if full["origin"] != {**origin, "focus_event_ids": []}:
        _fail(f"{path}.vc.origin", "full schedule belongs to a different capture")
    for field in ("profile", "symbols", "bound"):
        if canonical_json(full[field]) != canonical_json(vc[field]):
            _fail(f"{path}.vc.{field}", "does not match the predictive obligation")

    if capture.get("vc_id") != full["id"]:
        _fail(f"{path}.vc_id", "does not match the full-capture VC ID")
    _validate_solver_evidence(capture)
    _require_evidence_status(capture, "feasibility", "unsat")
    _validate_core_presence(capture, include_goal=False, vc=full)

    query, _ = predictive_smt_query(full)
    if capture.get("queries") != [query, query + "(get-unsat-core)\n"]:
        _fail(f"{path}.queries", "does not match the full-capture feasibility and core queries")
    transcripts = _require_array(capture.get("transcript"), f"{path}.transcript")
    if len(transcripts) != 2:
        _fail(f"{path}.transcript", "expected feasibility and core transcripts")
    outputs = []
    for index, transcript in enumerate(transcripts):
        transcript_path = f"{path}.transcript[{index}]"
        transcript = _require_object(transcript, transcript_path)
        stdout, stderr = transcript.get("stdout"), transcript.get("stderr")
        returncode = transcript.get("returncode")
        if (
            type(returncode) is not int or returncode != 0
            or not isinstance(stderr, str) or stderr.strip()
            or not isinstance(stdout, str)
        ):
            _fail(transcript_path, "expected a successful solver run with empty stderr")
        outputs.append(stdout.strip())
    if outputs[0] != "unsat":
        _fail(f"{path}.transcript[0]", "expected an unsat feasibility result")
    core = re.fullmatch(r"unsat\s+\(([\w\s]*)\)", outputs[1])
    labels = [
        "a" + label.removeprefix("rfc12_premise_")
        for label in capture["unsat_core"]["assertions"]
    ]
    if core is None or core[1].split() != labels:
        _fail(f"{path}.transcript[1]", "does not match the reported infeasibility core")


def validate_result_evidence(
    result: Mapping[str, Any],
    vc: Mapping[str, Any],
) -> None:
    """Validate a result and its conclusive evidence against its obligation."""

    validate_vc_v1(vc)
    validate_result_v1(result)
    if result["vc_id"] != vc["id"]:
        _fail("ResultV1.vc_id", f"does not match VCV1.id {vc['id']!r}")
    if result["scope"] != vc["scope"]:
        _fail("ResultV1.scope", f"does not match VCV1.scope {vc['scope']!r}")
    conclusive = {
        "proved",
        "countermodel",
        "witness",
        "no_witness_within_bound",
        "infeasible",
    }
    if result["status"] in conclusive:
        _validate_conclusive_evidence(result, vc)
    elif result["status"] == "unknown" and result["reason"] == "infeasible_capture_premises":
        validate_capture_infeasibility(vc, result["evidence"].get("capture_feasibility"))


def build_proof_artifact(
    vc: Mapping[str, Any],
    result: Mapping[str, Any],
    *,
    dependencies: Iterable[Any] = (),
    prelude_digest: str,
    emitter_digest: str,
    solver: Mapping[str, Any],
    why3_driver: Mapping[str, Any] | str | None = None,
    minimization: Mapping[str, Any] | None = None,
    source_map: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build and validate a ``ProofArtifactV1`` record."""

    validate_vc_v1(vc)
    validate_result_v1(result)
    if result["vc_id"] != vc["id"]:
        _fail("ResultV1.vc_id", f"does not match VCV1.id {vc['id']!r}")
    if result["scope"] != vc["scope"]:
        _fail("ResultV1.scope", f"does not match VCV1.scope {vc['scope']!r}")
    if not is_cacheable_result(result, vc=vc):
        raise ContractValidationError("result is not eligible for proof caching")

    validate_proved_dependencies(vc, dependencies)
    solver_identity = _normalize_solver_identity(solver)
    key = compute_cache_key(
        vc,
        dependencies=dependencies,
        prelude_digest=prelude_digest,
        emitter_digest=emitter_digest,
        solver=solver_identity,
        why3_driver=why3_driver,
    )
    minimization_provenance = (
        _normalize_minimization(minimization)
        if minimization is not None
        else _derive_minimization(result)
    )
    normalized_dependencies = _normalize_dependencies(dependencies)
    artifact = {
        "version": 1,
        "cache_key": key,
        "cache_key_algorithm": CACHE_KEY_ALGORITHM,
        "payload_digest": "",
        "vc": copy.deepcopy(dict(vc)),
        "result": copy.deepcopy(dict(result)),
        "solver": solver_identity,
        "why3_driver": copy.deepcopy(why3_driver),
        "dependencies": normalized_dependencies,
        "prelude_digest": prelude_digest,
        "emitter_digest": emitter_digest,
        "minimization": minimization_provenance,
        "source_map": (
            copy.deepcopy(list(source_map))
            if source_map is not None
            else source_map_for_vc(vc)
        ),
        "validation": {
            "validated": True,
            "contract": CONTRACT_VERSION,
        },
    }
    artifact["payload_digest"] = compute_payload_digest(
        artifact["vc"],
        artifact["result"],
        dependencies=artifact["dependencies"],
        prelude_digest=artifact["prelude_digest"],
        emitter_digest=artifact["emitter_digest"],
        solver=artifact["solver"],
        why3_driver=artifact["why3_driver"],
        minimization=artifact["minimization"],
    )
    validate_proof_artifact(artifact)
    return artifact


def validate_proof_artifact(artifact: Mapping[str, Any]) -> None:
    """Validate a content-addressed proof artifact and its cache key."""

    path = "ProofArtifactV1"
    artifact = _require_object(artifact, path)
    keys = {
        "version",
        "cache_key",
        "cache_key_algorithm",
        "payload_digest",
        "vc",
        "result",
        "solver",
        "why3_driver",
        "dependencies",
        "prelude_digest",
        "emitter_digest",
        "minimization",
        "source_map",
        "validation",
        "cached_at",
    }
    required = keys - {"cached_at"}
    _require_exact_keys(artifact, required, keys, path)
    _require_version(artifact, path)
    cache_key = artifact["cache_key"]
    if not isinstance(cache_key, str) or not _HEX_RE.fullmatch(cache_key):
        _fail(f"{path}.cache_key", "expected a lowercase SHA-256 hex digest")
    if artifact["cache_key_algorithm"] != CACHE_KEY_ALGORITHM:
        _fail(f"{path}.cache_key_algorithm", "expected 'sha256'")
    payload_digest = artifact["payload_digest"]
    if not isinstance(payload_digest, str) or not _HEX_RE.fullmatch(payload_digest):
        _fail(f"{path}.payload_digest", "expected a lowercase SHA-256 hex digest")
    if artifact["validation"] != {"validated": True, "contract": CONTRACT_VERSION}:
        _fail(f"{path}.validation", "artifact is not marked validated")

    validate_vc_v1(artifact["vc"])
    validate_result_v1(artifact["result"])
    if artifact["result"]["vc_id"] != artifact["vc"]["id"]:
        _fail(f"{path}.result.vc_id", "does not match the stored VCV1.id")
    if artifact["result"]["scope"] != artifact["vc"]["scope"]:
        _fail(f"{path}.result.scope", "does not match the stored VCV1.scope")
    if not is_cacheable_result(artifact["result"], vc=artifact["vc"]):
        _fail(f"{path}.result", "invalid, ineffective, or timeout result cannot be cached")

    solver = _normalize_solver_identity(artifact["solver"])
    why3_driver = artifact["why3_driver"]
    if why3_driver is not None:
        if isinstance(why3_driver, str):
            _require_nonempty_string(why3_driver, f"{path}.why3_driver")
        elif not (isinstance(why3_driver, Mapping) and why3_driver):
            _fail(f"{path}.why3_driver", "expected null, a non-empty string, or an object")
    dependencies = _require_array(artifact["dependencies"], f"{path}.dependencies")
    normalized_dependencies = _normalize_dependencies(dependencies)
    validate_proved_dependencies(artifact["vc"], normalized_dependencies)
    prelude_digest = _require_nonempty_string(
        artifact["prelude_digest"],
        f"{path}.prelude_digest",
    )
    emitter_digest = _require_nonempty_string(
        artifact["emitter_digest"],
        f"{path}.emitter_digest",
    )
    validate_minimization_provenance(artifact["minimization"])
    validate_source_map(artifact["source_map"])
    if "cached_at" in artifact and not isinstance(artifact["cached_at"], str):
        _fail(f"{path}.cached_at", "expected a string")

    expected_key = compute_cache_key(
        artifact["vc"],
        dependencies=dependencies,
        prelude_digest=prelude_digest,
        emitter_digest=emitter_digest,
        solver=solver,
        why3_driver=why3_driver,
    )
    if cache_key != expected_key:
        _fail(f"{path}.cache_key", "does not match the semantic identity")
    expected_payload_digest = compute_payload_digest(
        artifact["vc"],
        artifact["result"],
        dependencies=dependencies,
        prelude_digest=prelude_digest,
        emitter_digest=emitter_digest,
        solver=solver,
        why3_driver=why3_driver,
        minimization=artifact["minimization"],
    )
    if payload_digest != expected_payload_digest:
        _fail(f"{path}.payload_digest", "does not match the stored verdict and evidence")


def validate_record(record: Mapping[str, Any], *, kind: str | None = None) -> None:
    """Validate one of the four RFC-0012 contract records."""

    record = _require_object(record, "record")
    if kind is not None:
        normalized = kind.lower().replace("_", "").replace("-", "")
        if normalized in {"trace", "tracev1"}:
            validate_trace_v1(record)
            return
        if normalized in {"vc", "vcv1"}:
            validate_vc_v1(record)
            return
        if normalized in {"result", "resultv1"}:
            validate_result_v1(record)
            return
        if normalized in {"proofartifact", "artifact", "proofartifactv1"}:
            validate_proof_artifact(record)
            return
        _fail("kind", f"unknown record kind {kind!r}")

    if "cache_key" in record and "vc" in record and "result" in record:
        validate_proof_artifact(record)
    elif "premises" in record and "goal" in record and "symbols" in record:
        validate_vc_v1(record)
    elif "events" in record and "producer" in record:
        validate_trace_v1(record)
    elif "vc_id" in record and "status" in record and "evidence" in record:
        validate_result_v1(record)
    else:
        _fail("record", "cannot infer RFC-0012 record kind")


def is_valid_record(record: Mapping[str, Any], *, kind: str | None = None) -> bool:
    try:
        validate_record(record, kind=kind)
    except ContractValidationError:
        return False
    return True


def load_contract_schema() -> dict[str, Any]:
    """Load the frozen schema used by contract consumers and CI."""

    schema = load_json_file_strict(SCHEMA_PATH)
    if not isinstance(schema, dict):
        raise ContractValidationError("$: contract schema must be a JSON object")
    return schema


def probe_solver_identity(
    binary: str | os.PathLike[str] | None = None,
    *,
    options: Sequence[str] = ("-smt2", "-in"),
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Probe an executable solver version without importing a Python binding."""

    executable = str(binary or os.environ.get("RFC12_Z3", "/opt/homebrew/bin/z3"))
    process = subprocess.run(
        [executable, "--version"],
        capture_output=True,
        check=False,
        text=True,
        timeout=timeout,
    )
    if process.returncode != 0:
        raise RuntimeError(
            f"unable to probe solver {executable!r}: exit {process.returncode}: "
            f"{(process.stderr or process.stdout).strip()}"
        )
    first_line = (process.stdout or process.stderr).strip().splitlines()
    if not first_line:
        raise RuntimeError(f"solver {executable!r} did not report a version")
    return {
        "binary": executable,
        "version": first_line[0].strip(),
        "options": list(options),
        "timeout_seconds": float(timeout),
    }


class ProofCache:
    """Content-addressed, atomically published proof artifact store."""

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        dependencies: Iterable[Any] = (),
        prelude_digest: str,
        emitter_digest: str,
        solver: Mapping[str, Any],
        why3_driver: Mapping[str, Any] | str | None = None,
    ) -> None:
        self.root = Path(root)
        self.dependencies = tuple(copy.deepcopy(list(dependencies)))
        self.prelude_digest = prelude_digest
        self.emitter_digest = emitter_digest
        self.solver = _normalize_solver_identity(solver)
        self.why3_driver = copy.deepcopy(why3_driver)

    def key_for(self, vc: Mapping[str, Any]) -> str:
        return compute_cache_key(
            vc,
            dependencies=self.dependencies,
            prelude_digest=self.prelude_digest,
            emitter_digest=self.emitter_digest,
            solver=self.solver,
            why3_driver=self.why3_driver,
        )

    def path_for_key(self, key: str) -> Path:
        if not _HEX_RE.fullmatch(key):
            raise ContractValidationError("cache key must be a SHA-256 hex digest")
        return self.root / key[:2] / f"{key}.json"

    def path_for(self, vc: Mapping[str, Any]) -> Path:
        return self.path_for_key(self.key_for(vc))

    def put(
        self,
        vc: Mapping[str, Any],
        result: Mapping[str, Any],
        *,
        minimization: Mapping[str, Any] | None = None,
        source_map: Sequence[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Atomically publish a validated, effective result.

        Returns ``None`` for non-cacheable statuses (including timeout-shaped
        ``unknown`` results) and for results carrying SMT/tool errors.
        """

        validate_vc_v1(vc)
        validate_result_v1(result)
        if not is_cacheable_result(result, vc=vc):
            return None
        artifact = build_proof_artifact(
            vc,
            result,
            dependencies=self.dependencies,
            prelude_digest=self.prelude_digest,
            emitter_digest=self.emitter_digest,
            solver=self.solver,
            why3_driver=self.why3_driver,
            minimization=minimization,
            source_map=source_map,
        )
        self._publish(artifact)
        return copy.deepcopy(artifact)

    def _publish(self, artifact: Mapping[str, Any]) -> None:
        validate_proof_artifact(artifact)
        target = self.path_for_key(artifact["cache_key"])
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = canonical_json(artifact).encode("utf-8")

        fd = -1
        temporary: str | None = None
        try:
            fd, temporary = tempfile.mkstemp(
                dir=str(target.parent),
                prefix=f".{target.name}.",
                suffix=".tmp",
            )
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
            temporary = None
            try:
                directory_fd = os.open(target.parent, os.O_RDONLY)
            except OSError:
                directory_fd = -1
            if directory_fd >= 0:
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        finally:
            if fd >= 0:
                os.close(fd)
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass

    def get(self, vc: Mapping[str, Any]) -> dict[str, Any] | None:
        """Look up a validated artifact and remap it to the current source."""

        key = self.key_for(vc)
        target = self.path_for_key(key)
        try:
            payload = target.read_bytes()
        except (FileNotFoundError, IsADirectoryError, PermissionError):
            return None
        try:
            artifact = loads_json_strict(payload)
            validate_proof_artifact(artifact)
            if artifact["cache_key"] != key:
                return None
        except (ContractValidationError, TypeError, ValueError):
            return None

        remapped = copy.deepcopy(artifact)
        remapped["vc"] = copy.deepcopy(dict(vc))
        remapped["result"]["vc_id"] = vc["id"]
        remapped["source_map"] = source_map_for_vc(vc)
        remapped["payload_digest"] = compute_payload_digest(
            remapped["vc"],
            remapped["result"],
            dependencies=remapped["dependencies"],
            prelude_digest=remapped["prelude_digest"],
            emitter_digest=remapped["emitter_digest"],
            solver=remapped["solver"],
            why3_driver=remapped["why3_driver"],
            minimization=remapped["minimization"],
        )
        try:
            validate_proof_artifact(remapped)
        except ContractValidationError:
            return None
        return remapped

    lookup = get

    def __contains__(self, vc: object) -> bool:
        if not isinstance(vc, Mapping):
            return False
        try:
            return self.get(vc) is not None
        except ContractValidationError:
            return False


class ArtifactStore(ProofCache):
    """Compatibility name for the proof-artifact store."""


def _normalize_results(results: Any) -> list[Mapping[str, Any]]:
    if isinstance(results, Mapping):
        if "status" in results and "vc_id" in results:
            return [results]
        if "results" in results:
            nested = results["results"]
            if not isinstance(nested, (list, tuple)):
                raise VerdictAggregationError("batch 'results' field must be an array")
            return list(nested)
        normalized = []
        for vc_id, value in results.items():
            if not isinstance(value, Mapping):
                raise VerdictAggregationError(
                    f"batch entry {vc_id!r} must be a ResultV1 object"
                )
            item = dict(value)
            item.setdefault("vc_id", vc_id)
            normalized.append(item)
        return normalized
    if isinstance(results, (list, tuple)):
        return list(results)
    raise VerdictAggregationError("results must be a ResultV1, array, or mapping")


def _normalize_expected(
    expected: Mapping[str, Any] | Sequence[str] | None,
    result_ids: Sequence[str],
) -> dict[str, frozenset[str]] | None:
    if expected is None:
        return None
    if isinstance(expected, Mapping):
        entries = dict(expected)
    elif isinstance(expected, (list, tuple)):
        if len(expected) != len(result_ids):
            raise VerdictAggregationError(
                "expected status sequence must match the number of results"
            )
        entries = dict(zip(result_ids, expected))
    else:
        raise VerdictAggregationError("expected verdicts must be a mapping or sequence")

    normalized: dict[str, frozenset[str]] = {}
    for vc_id, expectation in entries.items():
        if not isinstance(vc_id, str) or not vc_id:
            raise VerdictAggregationError("expected verdict VC ids must be non-empty strings")
        if isinstance(expectation, str):
            statuses = frozenset({expectation})
        elif isinstance(expectation, (list, tuple, set, frozenset)):
            statuses = frozenset(expectation)
        else:
            raise VerdictAggregationError(
                f"expected verdict for {vc_id!r} must be a status or set of statuses"
            )
        unknown = statuses - ALL_STATUSES
        if not statuses or unknown:
            raise VerdictAggregationError(
                f"expected verdict for {vc_id!r} contains unknown status(es): "
                f"{sorted(unknown)}"
            )
        normalized[vc_id] = statuses
    return normalized


def aggregate_verdicts(
    results: Any,
    *,
    expected: Mapping[str, Any] | Sequence[str] | None = None,
    expected_vc_ids: Iterable[str] | None = None,
) -> BatchVerdict:
    """Aggregate results with precedence ``1 > 2 > 3 > 0``.

    Empty batches, duplicate VC ids, invalid results, SMT/tool errors, and
    expected-verdict mismatches are fail-closed.  A response containing an SMT
    ``(error ...)`` can never contribute a success code, even if a satisfiability
    token was also printed.
    """

    raw_results = _normalize_results(results)
    if not raw_results:
        return BatchVerdict(
            exit_code=2,
            ok=False,
            statuses={},
            results=(),
            failures=("empty VC result set",),
            expected_ok=False,
        )

    normalized_results: list[Mapping[str, Any]] = []
    statuses: dict[str, str] = {}
    failures: list[str] = []
    exit_code = 0

    for index, raw in enumerate(raw_results):
        try:
            validate_result_v1(raw)
        except ContractValidationError as exc:
            failures.append(f"result[{index}] is invalid: {exc}")
            exit_code = merge_exit_codes(exit_code, 2)
            continue
        vc_id = raw["vc_id"]
        if vc_id in statuses:
            failures.append(f"duplicate result for VC {vc_id!r}")
            exit_code = merge_exit_codes(exit_code, 2)
            continue
        status = raw["status"]
        normalized_results.append(raw)
        statuses[vc_id] = status
        exit_code = merge_exit_codes(exit_code, _result_exit_code(raw))
        if status == "error":
            failures.append(f"VC {vc_id!r} has error status")
        if _has_smt_error_evidence(raw):
            failures.append(f"VC {vc_id!r} has SMT/tool error evidence")
            exit_code = merge_exit_codes(exit_code, 3)
        if status in {"unknown", "unsupported"}:
            failures.append(f"VC {vc_id!r} has non-conclusive status {status!r}")

    normalized_expected = _normalize_expected(expected, list(statuses))
    expectation_asserted = normalized_expected is not None or expected_vc_ids is not None
    expected_ok = expectation_asserted
    if normalized_expected is not None:
        expected_ids = set(normalized_expected)
        actual_ids = set(statuses)
        missing = sorted(expected_ids - actual_ids)
        unexpected = sorted(actual_ids - expected_ids)
        if missing:
            failures.append(f"missing expected VC(s): {', '.join(missing)}")
        if unexpected:
            failures.append(f"unexpected VC(s): {', '.join(unexpected)}")
        for vc_id, allowed_statuses in normalized_expected.items():
            actual = statuses.get(vc_id)
            if actual is not None and actual not in allowed_statuses:
                failures.append(
                    f"VC {vc_id!r} expected {'/'.join(sorted(allowed_statuses))}, "
                    f"got {actual!r}"
                )
        expected_ok = not missing and not unexpected and all(
            statuses.get(vc_id) in allowed
            for vc_id, allowed in normalized_expected.items()
        )
        if not expected_ok:
            exit_code = merge_exit_codes(exit_code, 2)

    if expected_vc_ids is not None:
        wanted = set(expected_vc_ids)
        actual_ids = set(statuses)
        missing = sorted(wanted - actual_ids)
        unexpected = sorted(actual_ids - wanted)
        if missing:
            failures.append(f"missing expected VC id(s): {', '.join(missing)}")
        if unexpected:
            failures.append(f"unexpected VC id(s): {', '.join(unexpected)}")
        if missing or unexpected:
            expected_ok = False
            exit_code = merge_exit_codes(exit_code, 2)

    if expectation_asserted:
        ok = not failures and expected_ok
    else:
        ok = not failures and exit_code == 0

    return BatchVerdict(
        exit_code=exit_code,
        ok=ok,
        statuses=statuses,
        results=tuple(normalized_results),
        failures=tuple(failures),
        expected_ok=expected_ok,
    )


def aggregate_results(
    results: Any,
    *,
    expected: Mapping[str, Any] | Sequence[str] | None = None,
    expected_vc_ids: Iterable[str] | None = None,
) -> BatchVerdict:
    """Compatibility alias for :func:`aggregate_verdicts`."""

    return aggregate_verdicts(
        results,
        expected=expected,
        expected_vc_ids=expected_vc_ids,
    )


def assert_expected_verdicts(
    results: Any,
    expected: Mapping[str, Any] | Sequence[str],
    *,
    expected_vc_ids: Iterable[str] | None = None,
) -> BatchVerdict:
    """Assert exact per-VC verdicts and fail on inconclusive/error results."""

    batch = aggregate_verdicts(
        results,
        expected=expected,
        expected_vc_ids=expected_vc_ids,
    )
    if not batch.ok:
        details = "; ".join(batch.failures) or f"exit code {batch.exit_code}"
        raise VerdictAssertionError(details)
    return batch


__all__ = [
    "ALL_STATUSES",
    "ArtifactStore",
    "BatchVerdict",
    "CACHE_KEY_ALGORITHM",
    "CONTRACT_VERSION",
    "ContractValidationError",
    "ERROR_STATUSES",
    "INDETERMINATE_STATUSES",
    "INPUT_ERROR_KINDS",
    "NON_CACHEABLE_STATUSES",
    "PROGRAM_STATUSES",
    "ProofCache",
    "SCHEMA_PATH",
    "TRACE_STATUSES",
    "VERDICT_EXIT_CODES",
    "VERDICT_PRECEDENCE",
    "VerdictAggregationError",
    "VerdictAssertionError",
    "aggregate_results",
    "aggregate_verdicts",
    "assert_expected_verdicts",
    "build_cache_identity",
    "build_proof_artifact",
    "canonical_expression",
    "canonical_json",
    "compute_cache_key",
    "default_minimization_provenance",
    "is_cacheable_result",
    "is_valid_record",
    "load_json_file_strict",
    "load_contract_schema",
    "loads_json_strict",
    "make_minimization_provenance",
    "merge_exit_codes",
    "probe_solver_identity",
    "source_map_for_vc",
    "typecheck_expression",
    "validate_minimization_provenance",
    "validate_proof_artifact",
    "validate_proved_dependencies",
    "validate_record",
    "validate_result_v1",
    "validate_result_evidence",
    "validate_solver_identity",
    "validate_source_map",
    "validate_trace_v1",
    "validate_vc_v1",
]
