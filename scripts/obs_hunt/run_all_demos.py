#!/usr/bin/env python3
"""RFC-0012 Track D end-to-end verification runner.

The runner is self-contained: it emits QF_LIA SMT-LIB2, invokes the Z3 CLI
directly, and asserts exact positive and negative verdicts.  It never imports
the Python ``z3`` package.  When Track A/B/C modules and fixtures are present,
the same run also exercises their public entry points as an integration check.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import importlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence


SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

if __package__:
    from .proof_artifacts import (
        BatchVerdict,
        ContractValidationError,
        INPUT_ERROR_KINDS,
        VERDICT_EXIT_CODES,
        aggregate_verdicts,
        assert_expected_verdicts,
        canonical_expression,
        canonical_json,
        is_cacheable_result,
        probe_solver_identity,
        validate_result_evidence,
        validate_result_v1,
        validate_trace_v1,
        validate_vc_v1,
    )
else:  # pragma: no cover - exercised when run as a path, not with -m
    from proof_artifacts import (
        BatchVerdict,
        ContractValidationError,
        INPUT_ERROR_KINDS,
        VERDICT_EXIT_CODES,
        aggregate_verdicts,
        assert_expected_verdicts,
        canonical_expression,
        canonical_json,
        is_cacheable_result,
        probe_solver_identity,
        validate_result_evidence,
        validate_result_v1,
        validate_trace_v1,
        validate_vc_v1,
    )


DEFAULT_Z3 = "/opt/homebrew/bin/z3"
DEFAULT_PROFILE = "QF_LIA"
GOAL_ASSERTION_NAME = "rfc12_goal_negated"
_CONCLUSIVE_COMPILER_STATUSES = frozenset(
    {"proved", "countermodel", "infeasible"}
)
CANDIDATE_STATUSES = (
    "proved",
    "refuted",
    "infeasible",
    "unsupported",
    "missing",
)
_CANDIDATE_STATUS_SET = frozenset(CANDIDATE_STATUSES)
_RESULT_TO_CANDIDATE_STATUS = {
    "proved": "proved",
    "no_witness_within_bound": "proved",
    "countermodel": "refuted",
    "witness": "refuted",
    "infeasible": "infeasible",
    "unsupported": "unsupported",
    "missing": "missing",
    "unknown": "missing",
    "error": "missing",
}
KNOWN_FIXTURE_CANDIDATE_COVERAGE = {
    "total_sites": 66,
    "proved": 50,
    "refuted": 14,
    "infeasible": 0,
    "unsupported": 2,
    "missing": 0,
    "sites": {
        "rfc12.contracts.OwnedTicket.close:1.1:ownership.close": "proved",
        "rfc12.contracts.OwnedTicket.close:2:ownership.exit_cleanup": "proved",
        "rfc12.contracts.Ticket.close:2:contract.return.ensures.0": "proved",
        "rfc12.contracts.Ticket.close:2:ownership.exit_cleanup": "proved",
        "rfc12.contracts.add_guarded:1.1.3.1.1:arithmetic.checked_add:aed95ae81b128d20": "proved",
        "rfc12.contracts.add_weak:1.1.3.1.1:arithmetic.checked_add:774cf461bbc1b3da": "refuted",
        "rfc12.contracts.alias_unmodeled:1:ownership.alias": "unsupported",
        "rfc12.contracts.call_guarded:2.1:contract.call.requires.0:ec079c7b8ec03b86": "proved",
        "rfc12.contracts.call_weak:1.1:contract.call.requires.0": "refuted",
        "rfc12.contracts.cleanup_early:3.1:ownership.cleanup.close:18f58a48b7405b88": "proved",
        "rfc12.contracts.cleanup_early:3.1:ownership.cleanup.close:e703eb36bdfcbd68": "proved",
        "rfc12.contracts.cleanup_early:6:ownership.exit_cleanup:18f58a48b7405b88": "proved",
        "rfc12.contracts.cleanup_early:8:ownership.exit_cleanup:e703eb36bdfcbd68": "proved",
        "rfc12.contracts.cleanup_error:3.1:ownership.cleanup.close:034215afc3fc3f2d": "proved",
        "rfc12.contracts.cleanup_error:3.1:ownership.cleanup.close:da3803a2af4e0536": "proved",
        "rfc12.contracts.cleanup_error:5.3:contract.return.ensures.0:da3803a2af4e0536": "proved",
        "rfc12.contracts.cleanup_error:5.3:ownership.exit_cleanup:da3803a2af4e0536": "proved",
        "rfc12.contracts.cleanup_error:5.3:variant.propagation:da3803a2af4e0536": "proved",
        "rfc12.contracts.cleanup_error:5.3:variant.try_payload:034215afc3fc3f2d": "proved",
        "rfc12.contracts.cleanup_error:6:contract.return.ensures.0:034215afc3fc3f2d": "proved",
        "rfc12.contracts.cleanup_error:6:ownership.exit_cleanup:034215afc3fc3f2d": "proved",
        "rfc12.contracts.cleanup_weak:3:ownership.exit_cleanup:2cafda215dea00d1": "refuted",
        "rfc12.contracts.cleanup_weak:5.1:contract.call.requires.0:2cbd7ba93c56ffc4": "proved",
        "rfc12.contracts.cleanup_weak:5.1:ownership.close:2cbd7ba93c56ffc4": "proved",
        "rfc12.contracts.cleanup_weak:6:ownership.exit_cleanup:2cbd7ba93c56ffc4": "proved",
        "rfc12.contracts.close_twice:2.1:contract.call.requires.0": "proved",
        "rfc12.contracts.close_twice:2.1:ownership.close": "proved",
        "rfc12.contracts.close_twice:3.1:contract.call.requires.0": "refuted",
        "rfc12.contracts.close_twice:3.1:ownership.close": "refuted",
        "rfc12.contracts.close_twice:4:ownership.exit_cleanup": "proved",
        "rfc12.contracts.index_grouped:1.1.3.1.1:index.bounds:af431284ddbc57ca": "proved",
        "rfc12.contracts.index_grouped:2.1:index.bounds:c9dadbcd6bf18a4a": "refuted",
        "rfc12.contracts.index_guarded:1.1.3.1.1:index.bounds:d4d99f6c46b1d306": "proved",
        "rfc12.contracts.index_signed:1.1.3.1.1:index.bounds:f6ef4bb5c14dbe27": "refuted",
        "rfc12.contracts.index_weak:1.1.3.1.1:index.bounds:0e111159980198ad": "refuted",
        "rfc12.contracts.loop_guarded:1:contract.loop.initiation.0": "proved",
        "rfc12.contracts.loop_guarded:1:contract.loop.preservation.0:248caffa518f14f0": "proved",
        "rfc12.contracts.loop_unsupported:3:contract.loop.initiation.0": "proved",
        "rfc12.contracts.loop_unsupported:4:function.control_flow": "unsupported",
        "rfc12.contracts.loop_weak:2:contract.loop.initiation.0": "proved",
        "rfc12.contracts.loop_weak:2:contract.loop.preservation.0:27fafd920b645cb4": "refuted",
        "rfc12.contracts.move_close:2.3:ownership.move": "proved",
        "rfc12.contracts.move_close:3.1:ownership.close": "proved",
        "rfc12.contracts.move_close:4:ownership.exit_cleanup": "proved",
        "rfc12.contracts.nonnull_guarded:1.1.3.1.1:null.dereference:7eca93cb9b49fd48": "proved",
        "rfc12.contracts.nonnull_weak:1.1:null.dereference": "refuted",
        "rfc12.contracts.option_guarded:3.3:variant.payload:dac657105f21d95e": "proved",
        "rfc12.contracts.option_zero:4.3:variant.payload:dd6046e43c595bd8": "proved",
        "rfc12.contracts.postcondition:1:contract.return.ensures.0": "proved",
        "rfc12.contracts.postcondition_weak:1:contract.return.ensures.0": "refuted",
        "rfc12.contracts.propagate:1.3:variant.propagation:40b7c4be7657e13f": "proved",
        "rfc12.contracts.propagate:1.3:variant.try_payload:4badd891a6896800": "proved",
        "rfc12.contracts.propagate_union:1.3:variant.propagation:f645b9dd29878899": "proved",
        "rfc12.contracts.propagate_union:1.3:variant.try_payload:ff654de35ae56eff": "proved",
        "rfc12.contracts.result_guarded:3.3:variant.payload:8d3588faeaecd0a4": "proved",
        "rfc12.contracts.returns_two:1.1.3.1:contract.return.ensures.0:539395f0f307d82f": "proved",
        "rfc12.contracts.returns_two:2:contract.return.ensures.0:0e2bf604d1e75a84": "proved",
        "rfc12.contracts.slice_guarded:1.1.3.1.1.1:slice.bounds:faa8f7a9d1e72405": "proved",
        "rfc12.contracts.slice_return:1.1.1:slice.bounds": "refuted",
        "rfc12.contracts.slice_return:1:contract.return.ensures.0:9369f59d2dee9d21": "proved",
        "rfc12.contracts.slice_weak:1.1.3.1.1.1:slice.bounds:3efa7043ebf19a16": "refuted",
        "rfc12.contracts.sub_guarded:1.1.3.1.1:arithmetic.checked_sub:19065c62cd2a883a": "proved",
        "rfc12.contracts.sub_weak:1.1.3.1.1:arithmetic.checked_sub:69a7f2d40ca5a177": "refuted",
        "rfc12.contracts.unpack_union:1.1.4.2.1.3.3.1.3:variant.payload:962ff3b0bee4c072": "proved",
        "rfc12.contracts.wrap_add:1.1:arithmetic.wrapping_add": "proved",
        "rfc12.contracts.wrap_sub:1.1:arithmetic.wrapping_sub": "proved",
    },
}
_SMT_ERROR_RE = re.compile(r"\(error(?:\s|\)|\")")
_SAT_TOKEN_RE = re.compile(r"(?m)^[ \t]*(sat|unsat|unknown)[ \t]*$")
_SAFE_COMPONENT_RE = re.compile(r"[^A-Za-z0-9_.-]+")


class DemoFailure(RuntimeError):
    """Raised when a required demo property is not observed."""


class IntegrationFailure(RuntimeError):
    """Raised when an optional sibling integration is present but broken."""


@dataclass(frozen=True)
class DirectRun:
    status: str
    stdout: str
    stderr: str
    exit_code: int | None
    timed_out: bool
    reason: str
    elapsed_ms: float

    @property
    def has_smt_error(self) -> bool:
        return bool(_SMT_ERROR_RE.search(self.stdout + "\n" + self.stderr))


@dataclass
class DemoCase:
    name: str
    vc: dict[str, Any]
    expected_status: str
    expected_exit_code: int
    result: dict[str, Any] | None = None


@dataclass(frozen=True)
class CandidateCoverage:
    """Mutually exclusive outcomes for every candidate emitted by lowering."""

    sites: Mapping[str, str]

    def __post_init__(self) -> None:
        unknown = {
            status for status in self.sites.values()
            if status not in _CANDIDATE_STATUS_SET
        }
        if unknown:
            raise ValueError(
                f"unknown candidate status(es): {', '.join(sorted(unknown))}"
            )

    @property
    def total_sites(self) -> int:
        return len(self.sites)

    @property
    def total_candidate_sites(self) -> int:
        return self.total_sites

    def count(self, status: str) -> int:
        if status not in _CANDIDATE_STATUS_SET:
            raise ValueError(f"unknown candidate status {status!r}")
        return sum(value == status for value in self.sites.values())

    @property
    def proved(self) -> int:
        return self.count("proved")

    @property
    def refuted(self) -> int:
        return self.count("refuted")

    @property
    def infeasible(self) -> int:
        return self.count("infeasible")

    @property
    def unsupported(self) -> int:
        return self.count("unsupported")

    @property
    def missing(self) -> int:
        return self.count("missing")

    def as_dict(self) -> dict[str, Any]:
        return {
            "total_sites": self.total_sites,
            "total_candidate_sites": self.total_candidate_sites,
            "proved": self.proved,
            "refuted": self.refuted,
            "infeasible": self.infeasible,
            "unsupported": self.unsupported,
            "missing": self.missing,
            "sites": dict(sorted(self.sites.items())),
        }


class LoweredCandidates(tuple):
    """Lowered VCs paired with diagnostics from the same lowering invocation."""

    def __new__(
        cls,
        vcs: Sequence[Mapping[str, Any]],
        diagnostics: Sequence[Mapping[str, Any]],
    ) -> "LoweredCandidates":
        instance = super().__new__(cls, tuple(vcs))
        instance.vcs = tuple(vcs)
        instance.diagnostics = tuple(diagnostics)
        return instance


@dataclass
class IntegrationCheck:
    module: str
    present: bool
    invoked: bool
    ok: bool
    detail: str
    confirmed_statuses: Mapping[str, str] | None = field(
        default=None,
        repr=False,
        compare=False,
    )

    def as_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result.pop("confirmed_statuses", None)
        return result


class IntegrationChecks(list[IntegrationCheck]):
    """Integration results plus the candidate ledger used to obtain them."""

    def __init__(
        self,
        checks: Sequence[IntegrationCheck],
        *,
        candidate_coverage: CandidateCoverage | None = None,
    ) -> None:
        super().__init__(checks)
        self.candidate_coverage = candidate_coverage


@dataclass
class DemoReport:
    z3: dict[str, Any]
    cases: list[DemoCase]
    batch: BatchVerdict
    fail_closed_checks: list[dict[str, Any]] = field(default_factory=list)
    integrations: list[IntegrationCheck] = field(default_factory=list)
    candidate_coverage: CandidateCoverage | None = None
    elapsed_ms: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "z3": self.z3,
            "cases": [
                {
                    "name": case.name,
                    "vc_id": case.vc["id"],
                    "expected": case.expected_status,
                    "actual": case.result["status"] if case.result else None,
                    "result": case.result,
                }
                for case in self.cases
            ],
            "batch": self.batch.as_dict(),
            "fail_closed_checks": self.fail_closed_checks,
            "integrations": [check.as_dict() for check in self.integrations],
            "candidate_coverage": (
                self.candidate_coverage.as_dict()
                if self.candidate_coverage is not None
                else None
            ),
            "elapsed_ms": self.elapsed_ms,
        }


def _candidate_status(status: str | None) -> str:
    if status is None:
        return "missing"
    try:
        return _RESULT_TO_CANDIDATE_STATUS[status]
    except KeyError as exc:
        raise ValueError(f"unknown candidate result status {status!r}") from exc


def build_candidate_coverage(
    vcs: Sequence[Mapping[str, Any]],
    diagnostics: Sequence[Mapping[str, Any]] | None = None,
    results: Sequence[Mapping[str, Any]] | Mapping[str, str] = (),
) -> CandidateCoverage:
    """Account for every lowered VC and diagnostic exactly once.

    A VC without a result is ``missing`` rather than silently absent.  Lowering
    diagnostics retain their ``unsupported`` or ``missing`` disposition.
    """

    attached_vcs = getattr(vcs, "vcs", None)
    if attached_vcs is not None:
        if diagnostics is None:
            diagnostics = getattr(vcs, "diagnostics", ())
        vcs = attached_vcs
    elif diagnostics is None:
        diagnostics = ()

    if isinstance(results, Mapping):
        result_statuses = dict(results)
    else:
        result_statuses: dict[str, str] = {}
        for result in results:
            vc_id = result.get("vc_id")
            status = result.get("status")
            if not isinstance(vc_id, str) or not vc_id:
                raise ValueError("candidate result is missing a VC id")
            if not isinstance(status, str) or not status:
                raise ValueError(f"candidate result {vc_id!r} is missing a status")
            if vc_id in result_statuses:
                raise ValueError(f"duplicate candidate result for VC {vc_id!r}")
            result_statuses[vc_id] = status

    sites: dict[str, str] = {}
    known_results: set[str] = set()
    for vc in vcs:
        vc_id = vc.get("id")
        if not isinstance(vc_id, str) or not vc_id:
            raise ValueError("lowered VC is missing an id")
        if vc_id in sites:
            raise ValueError(f"duplicate lowered candidate site {vc_id!r}")
        sites[vc_id] = _candidate_status(result_statuses.get(vc_id))
        known_results.add(vc_id)

    unexpected_results = sorted(set(result_statuses) - known_results)
    if unexpected_results:
        raise ValueError(
            "candidate result(s) have no lowered VC: "
            + ", ".join(unexpected_results)
        )

    for diagnostic in diagnostics:
        vc_id = diagnostic.get("vc_id")
        status = diagnostic.get("status")
        if not isinstance(vc_id, str) or not vc_id:
            raise ValueError("lowering diagnostic is missing a VC id")
        if vc_id in sites:
            raise ValueError(f"duplicate lowered candidate site {vc_id!r}")
        if status not in {"unsupported", "missing"}:
            raise ValueError(
                f"lowering diagnostic {vc_id!r} has invalid status {status!r}"
            )
        sites[vc_id] = status

    return CandidateCoverage(sites)


def assert_candidate_coverage(
    coverage: CandidateCoverage,
    expected: Mapping[str, Any],
    *,
    context: str = "candidate coverage",
) -> None:
    """Fail when the candidate denominator or one of its buckets changes."""

    if not isinstance(expected, Mapping):
        raise TypeError("expected candidate coverage must be a mapping")
    actual = coverage.as_dict()
    supported_fields = {
        "total_sites",
        "total_candidate_sites",
        "sites",
        *CANDIDATE_STATUSES,
    }
    unsupported_fields = set(expected) - supported_fields
    if unsupported_fields:
        raise ValueError(
            "unknown expected candidate coverage field(s): "
            + ", ".join(sorted(unsupported_fields))
        )

    failures: list[str] = []
    expected_total = expected.get(
        "total_sites",
        expected.get("total_candidate_sites"),
    )
    if expected_total is not None and actual["total_sites"] != expected_total:
        failures.append(
            f"total_sites expected {expected_total}, got {actual['total_sites']}"
        )
    for status in CANDIDATE_STATUSES:
        if status in expected and actual[status] != expected[status]:
            failures.append(
                f"{status} expected {expected[status]}, got {actual[status]}"
            )
    if "sites" in expected:
        expected_sites = expected["sites"]
        if not isinstance(expected_sites, Mapping):
            raise TypeError("expected candidate sites must be a mapping")
        missing_sites = sorted(set(expected_sites) - set(coverage.sites))
        unexpected_sites = sorted(set(coverage.sites) - set(expected_sites))
        changed_sites = sorted(
            site_id
            for site_id in set(expected_sites) & set(coverage.sites)
            if expected_sites[site_id] != coverage.sites[site_id]
        )
        if missing_sites:
            failures.append(
                "missing candidate site(s): " + ", ".join(missing_sites)
            )
        if unexpected_sites:
            failures.append(
                "unexpected candidate site(s): " + ", ".join(unexpected_sites)
            )
        if changed_sites:
            failures.append(
                "changed candidate site status: " + ", ".join(changed_sites)
            )
    if failures:
        details = "; ".join(failures)
        raise DemoFailure(f"{context} denominator mismatch: {details}")


def _safe_component(value: str) -> str:
    result = _SAFE_COMPONENT_RE.sub("_", value).strip("._")
    return result[:100] or "vc"


class Z3CLI:
    """Direct ``z3 -smt2 -in`` driver with no Python solver binding."""

    def __init__(self, binary: str, *, timeout: float = 10.0) -> None:
        self.binary = binary
        self.timeout = timeout
        self.identity = probe_solver_identity(
            binary,
            options=("-smt2", "-in"),
            timeout=timeout,
        )

    def run(self, script: str) -> DirectRun:
        started = time.monotonic()
        try:
            process = subprocess.run(
                [self.binary, "-smt2", "-in"],
                input=script,
                capture_output=True,
                check=False,
                text=True,
                timeout=self.timeout,
            )
        except subprocess.TimeoutExpired as exc:
            elapsed_ms = (time.monotonic() - started) * 1000.0
            stdout = _coerce_text(exc.stdout)
            stderr = _coerce_text(exc.stderr)
            return DirectRun(
                status="unknown",
                stdout=stdout,
                stderr=stderr,
                exit_code=None,
                timed_out=True,
                reason="Z3 timed out",
                elapsed_ms=elapsed_ms,
            )
        except OSError as exc:
            elapsed_ms = (time.monotonic() - started) * 1000.0
            return DirectRun(
                status="error",
                stdout="",
                stderr=str(exc),
                exit_code=None,
                timed_out=False,
                reason=f"failed to execute Z3: {exc}",
                elapsed_ms=elapsed_ms,
            )

        elapsed_ms = (time.monotonic() - started) * 1000.0
        stdout = process.stdout or ""
        stderr = process.stderr or ""
        combined = stdout + "\n" + stderr
        tokens = _SAT_TOKEN_RE.findall(stdout)
        smt_error = bool(_SMT_ERROR_RE.search(combined))

        if smt_error:
            status = "error"
            reason = "Z3 emitted an SMT (error ...) response"
        elif process.returncode != 0:
            status = "error"
            reason = f"Z3 exited with status {process.returncode}"
        elif len(tokens) > 1:
            status = "error"
            reason = f"Z3 emitted multiple satisfiability results: {tokens}"
        elif not tokens:
            status = "error"
            reason = "Z3 emitted no sat/unsat/unknown result"
        else:
            status = tokens[0]
            reason = f"Z3 returned {status}"

        return DirectRun(
            status=status,
            stdout=stdout,
            stderr=stderr,
            exit_code=process.returncode,
            timed_out=False,
            reason=reason,
            elapsed_ms=elapsed_ms,
        )


def _coerce_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _smt_symbols(vc: Mapping[str, Any]) -> dict[str, str]:
    return {
        name: f"rfc12_s_{index}"
        for index, name in enumerate(sorted(vc["symbols"]))
    }


def _smt_expr(expr: Sequence[Any], symbols: Mapping[str, str]) -> str:
    op = expr[0]
    if op == "v":
        return symbols[expr[1]]
    if op == "int":
        return str(int(expr[1], 10))
    if op == "bool":
        return "true" if expr[1] else "false"
    if op == "not":
        return f"(not {_smt_expr(expr[1], symbols)})"
    if op == "ite":
        return (
            f"(ite {_smt_expr(expr[1], symbols)} "
            f"{_smt_expr(expr[2], symbols)} {_smt_expr(expr[3], symbols)})"
        )
    if op == "mul_const":
        return f"(* {_smt_expr(expr[1], symbols)} {int(expr[2], 10)})"
    if op == "in_bounds":
        index = _smt_expr(expr[1], symbols)
        length = _smt_expr(expr[2], symbols)
        return f"(rfc12_in_bounds {index} {length})"
    if op == "in_slice":
        low = _smt_expr(expr[1], symbols)
        high = _smt_expr(expr[2], symbols)
        length = _smt_expr(expr[3], symbols)
        return f"(rfc12_in_slice {low} {high} {length})"

    operator = {
        "and": "and",
        "or": "or",
        "implies": "=>",
        "eq": "=",
        "lt": "<",
        "le": "<=",
        "add": "+",
        "sub": "-",
    }.get(op)
    if operator is None:
        raise DemoFailure(f"cannot lower unknown expression operator {op!r}")
    return (
        f"({operator} {_smt_expr(expr[1], symbols)} "
        f"{_smt_expr(expr[2], symbols)})"
    )


def _smt_prelude(vc: Mapping[str, Any]) -> tuple[str, dict[str, str]]:
    symbols = _smt_symbols(vc)
    lines = [
        "; RFC-0012 Track D direct Z3 demo",
        f"; vc_id={json.dumps(vc['id'])} scope={vc['scope']}",
        "(set-option :print-success false)",
        "(set-option :produce-models true)",
        "(set-option :produce-unsat-cores true)",
        "(set-logic QF_LIA)",
        "(define-fun rfc12_in_bounds ((i Int) (len Int)) Bool",
        "  (and (<= 0 i) (< i len)))",
        "(define-fun rfc12_in_slice ((lo Int) (hi Int) (len Int)) Bool",
        "  (and (<= 0 lo) (<= lo hi) (<= hi len)))",
    ]
    for name in sorted(vc["symbols"]):
        lines.append(f"(declare-const {symbols[name]} {vc['symbols'][name]})")
    return "\n".join(lines) + "\n", symbols


def _premise_script(vc: Mapping[str, Any]) -> tuple[str, dict[str, str]]:
    prelude, symbols = _smt_prelude(vc)
    lines = [prelude]
    for index, premise in enumerate(vc["premises"]):
        expression = canonical_expression(premise["expr"], vc["symbols"])
        label = f"rfc12_premise_{index}"
        lines.append(
            f"(assert (! {_smt_expr(expression, symbols)} :named {label}))"
        )
    return "\n".join(lines) + "\n", symbols


def _refutation_script(
    vc: Mapping[str, Any],
) -> tuple[str, dict[str, str]]:
    prelude, symbols = _smt_prelude(vc)
    lines = [prelude]
    for index, premise in enumerate(vc["premises"]):
        expression = canonical_expression(premise["expr"], vc["symbols"])
        lines.append(
            f"(assert (! {_smt_expr(expression, symbols)} "
            f":named rfc12_premise_{index}))"
        )
    goal = canonical_expression(vc["goal"], vc["symbols"])
    lines.append(
        f"(assert (! (not {_smt_expr(goal, symbols)}) "
        f":named {GOAL_ASSERTION_NAME}))"
    )
    return "\n".join(lines) + "\n", symbols


def _check_script(base: str, request: str | None = None) -> str:
    lines = [base.rstrip(), "(check-sat)"]
    if request is not None:
        lines.append(f"({request})")
    return "\n".join(lines) + "\n"


def _write_query(path: Path, script: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(script, encoding="utf-8")


def _write_transcript(path: Path, run: DirectRun) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "=== stdout ===\n"
        + run.stdout
        + "\n=== stderr ===\n"
        + run.stderr
        + f"\n=== exit={run.exit_code} status={run.status} ===\n",
        encoding="utf-8",
    )


def _run_query(
    solver: Z3CLI,
    directory: Path,
    label: str,
    base: str,
    *,
    request: str | None = None,
) -> tuple[DirectRun, str, str]:
    script = _check_script(base, request)
    query_path = directory / f"{label}.smt2"
    transcript_path = directory / f"{label}.transcript"
    _write_query(query_path, script)
    run = solver.run(script)
    _write_transcript(transcript_path, run)
    return run, str(query_path), str(transcript_path)


def _parse_model(model_text: str, symbols: Mapping[str, str]) -> dict[str, Any]:
    reverse = {smt_name: name for name, smt_name in symbols.items()}
    result: dict[str, Any] = {}
    pattern = re.compile(
        r"\(define-fun\s+(rfc12_s_\d+)\s+\(\)\s+(Int|Bool)\s+"
        r"(-?\d+|true|false|\(- \d+\))\s*\)",
        re.DOTALL,
    )
    for match in pattern.finditer(model_text):
        logical = reverse.get(match.group(1))
        if logical is None:
            continue
        sort = match.group(2)
        raw = match.group(3)
        if sort == "Bool":
            result[logical] = raw == "true"
        elif raw.startswith("(-"):
            result[logical] = -int(raw.split()[1])
        else:
            result[logical] = int(raw)
    return result


def _parse_core(
    core_text: str,
    vc: Mapping[str, Any],
) -> dict[str, Any]:
    assertions = re.findall(
        r"\brfc12_(?:premise_[0-9]+|goal_negated)\b",
        core_text,
    )
    assertions = list(dict.fromkeys(assertions))
    premise_ids: list[str] = []
    for index, premise in enumerate(vc["premises"]):
        if f"rfc12_premise_{index}" in assertions:
            premise_ids.append(premise["id"])
    return {
        "assertions": assertions,
        "premise_ids": premise_ids,
        "includes_negated_goal": GOAL_ASSERTION_NAME in assertions,
        "minimal": False,
        "deletion_checks": [],
    }


def _result(
    vc: Mapping[str, Any],
    status: str,
    reason: str,
    evidence: Mapping[str, Any],
) -> dict[str, Any]:
    result = {
        "version": 1,
        "vc_id": vc["id"],
        "scope": vc["scope"],
        "status": status,
        "reason": reason,
        "evidence": copy.deepcopy(dict(evidence)),
    }
    validate_result_v1(result)
    return result


def _solve_vc(
    solver: Z3CLI,
    vc: Mapping[str, Any],
    out_dir: Path,
) -> dict[str, Any]:
    validate_vc_v1(vc)
    directory = out_dir / _safe_component(vc["id"])
    directory.mkdir(parents=True, exist_ok=True)
    evidence: dict[str, Any] = {
        "solver": copy.deepcopy(solver.identity),
        "smt_error": False,
        "timeout": False,
    }
    if vc["scope"] == "trace" and vc["origin"].get("complete") is not True:
        return _result(
            vc,
            "unknown",
            "incomplete trace capture cannot support a conclusive bounded result",
            evidence,
        )

    premise_base, symbols = _premise_script(vc)
    refutation_base, _ = _refutation_script(vc)

    feasibility, feasibility_query, feasibility_transcript = _run_query(
        solver,
        directory,
        "feasibility",
        premise_base,
    )
    evidence["feasibility"] = {
        "status": feasibility.status,
        "reason": feasibility.reason,
        "query_path": feasibility_query,
        "transcript_path": feasibility_transcript,
        "elapsed_ms": feasibility.elapsed_ms,
    }
    if feasibility.status == "error":
        evidence.update(
            query_path=feasibility_query,
            transcript_path=feasibility_transcript,
            smt_error=feasibility.has_smt_error,
            error=feasibility.reason,
        )
        return _result(vc, "error", feasibility.reason, evidence)
    if feasibility.status == "unknown":
        evidence.update(
            query_path=feasibility_query,
            transcript_path=feasibility_transcript,
            timeout=feasibility.timed_out,
        )
        return _result(vc, "unknown", feasibility.reason, evidence)
    if feasibility.status == "unsat":
        core_run, core_query, core_transcript = _run_query(
            solver,
            directory,
            "feasibility-core",
            premise_base,
            request="get-unsat-core",
        )
        if core_run.status != "unsat":
            evidence.update(
                query_path=core_query,
                transcript_path=core_transcript,
                smt_error=core_run.has_smt_error,
                error=core_run.reason,
            )
            return _result(vc, "error", core_run.reason, evidence)
        core = _parse_core(core_run.stdout, vc)
        if core["includes_negated_goal"]:
            evidence.update(
                query_path=core_query,
                transcript_path=core_transcript,
                smt_error=False,
                error="infeasible premises core unexpectedly includes the goal",
            )
            return _result(
                vc,
                "error",
                "invalid infeasibility core",
                evidence,
            )
        evidence["unsat_core"] = core
        evidence.update(
            query_path=core_query,
            transcript_path=core_transcript,
        )
        return _result(
            vc,
            "infeasible",
            "the premise conjunction is unsatisfiable",
            evidence,
        )

    refutation, refutation_query, refutation_transcript = _run_query(
        solver,
        directory,
        "refutation",
        refutation_base,
    )
    evidence["refutation"] = {
        "status": refutation.status,
        "reason": refutation.reason,
        "query_path": refutation_query,
        "transcript_path": refutation_transcript,
        "elapsed_ms": refutation.elapsed_ms,
    }
    evidence.update(
        query_path=refutation_query,
        transcript_path=refutation_transcript,
    )
    if refutation.status == "error":
        evidence.update(
            smt_error=refutation.has_smt_error,
            error=refutation.reason,
        )
        return _result(vc, "error", refutation.reason, evidence)
    if refutation.status == "unknown":
        evidence["timeout"] = refutation.timed_out
        return _result(vc, "unknown", refutation.reason, evidence)
    if refutation.status == "unsat":
        core_run, core_query, core_transcript = _run_query(
            solver,
            directory,
            "refutation-core",
            refutation_base,
            request="get-unsat-core",
        )
        if core_run.status != "unsat":
            evidence.update(
                query_path=core_query,
                transcript_path=core_transcript,
                smt_error=core_run.has_smt_error,
                error=core_run.reason,
            )
            return _result(vc, "error", core_run.reason, evidence)
        core = _parse_core(core_run.stdout, vc)
        if not core["includes_negated_goal"]:
            evidence.update(
                query_path=core_query,
                transcript_path=core_transcript,
                smt_error=False,
                error="proved refutation core omits the negated goal",
            )
            return _result(
                vc,
                "error",
                "invalid refutation core",
                evidence,
            )
        evidence["unsat_core"] = core
        evidence["core_query_path"] = core_query
        evidence["core_transcript_path"] = core_transcript
        if vc["scope"] == "program":
            return _result(vc, "proved", "Z3 proved the negated goal infeasible", evidence)
        return _result(
            vc,
            "no_witness_within_bound",
            "Z3 found no witness within the explicit trace bound",
            evidence,
        )

    model_run, model_query, model_transcript = _run_query(
        solver,
        directory,
        "refutation-model",
        refutation_base,
        request="get-model",
    )
    if model_run.status != "sat":
        evidence.update(
            query_path=model_query,
            transcript_path=model_transcript,
            smt_error=model_run.has_smt_error,
            error=model_run.reason,
        )
        return _result(vc, "error", model_run.reason, evidence)
    evidence["model"] = _parse_model(model_run.stdout, symbols)
    evidence["model_query_path"] = model_query
    evidence["model_transcript_path"] = model_transcript
    if vc["scope"] == "program":
        return _result(vc, "countermodel", "Z3 found a program countermodel", evidence)
    return _result(vc, "witness", "Z3 found a bounded trace witness", evidence)


def _base_vc(
    *,
    vc_id: str,
    scope: str,
    origin: Mapping[str, Any],
    symbols: Mapping[str, str],
    premises: Sequence[Mapping[str, Any]],
    goal: Sequence[Any],
    bound: Mapping[str, Any] | None,
) -> dict[str, Any]:
    return {
        "version": 1,
        "id": vc_id,
        "scope": scope,
        "profile": DEFAULT_PROFILE,
        "origin": copy.deepcopy(dict(origin)),
        "symbols": dict(symbols),
        "premises": copy.deepcopy(list(premises)),
        "goal": list(goal),
        "bound": copy.deepcopy(bound),
    }


def build_demo_cases() -> list[DemoCase]:
    """Return the fixed positive, boundary, and bounded-trace controls."""

    source = {
        "file": "demo/slice_bounds.keel",
        "span": {"start": 120, "end": 151},
        "operation": "slice.index",
    }
    guarded = _base_vc(
        vc_id="vc:demo:slice:guarded",
        scope="program",
        origin={
            "build_id": "demo-build-v1",
            "input_digest": "sha256:demo-slice",
            "operation_ids": ["op:slice:guarded"],
            "source": source,
        },
        symbols={"i": "Int", "len": "Int"},
        premises=[
            {
                "id": "p:nonnegative",
                "basis": "path",
                "ref": "op:slice:guarded",
                "expr": ["le", ["int", "0"], ["v", "i"]],
            },
            {
                "id": "p:strict_upper",
                "basis": "path",
                "ref": "op:slice:guarded",
                "expr": ["lt", ["v", "i"], ["v", "len"]],
            },
        ],
        goal=["in_bounds", ["v", "i"], ["v", "len"]],
        bound=None,
    )
    boundary = _base_vc(
        vc_id="vc:demo:slice:boundary",
        scope="program",
        origin={
            "build_id": "demo-build-v1",
            "input_digest": "sha256:demo-boundary",
            "operation_ids": ["op:slice:weak"],
            "source": {
                "file": "demo/slice_bounds.keel",
                "span": {"start": 260, "end": 291},
                "operation": "slice.weak_index",
            },
        },
        symbols={"i": "Int", "len": "Int"},
        premises=[
            {
                "id": "p:nonnegative",
                "basis": "path",
                "ref": "op:slice:weak",
                "expr": ["le", ["int", "0"], ["v", "i"]],
            },
            {
                "id": "p:length_nonnegative",
                "basis": "semantics",
                "ref": "kir:SLICE_LEN:data",
                "expr": ["le", ["int", "0"], ["v", "len"]],
            },
            {
                "id": "p:weak_upper",
                "basis": "path",
                "ref": "op:slice:weak",
                "expr": ["le", ["v", "i"], ["v", "len"]],
            },
        ],
        goal=["in_bounds", ["v", "i"], ["v", "len"]],
        bound=None,
    )

    trace_premises = [
        {
            "id": "p:observed_lower_a",
            "basis": "observation",
            "ref": "event:a",
            "expr": ["le", ["int", "0"], ["v", "t_a"]],
        },
        {
            "id": "p:observed_upper_a",
            "basis": "observation",
            "ref": "event:a",
            "expr": ["le", ["v", "t_a"], ["int", "8"]],
        },
        {
            "id": "p:observed_lower_b",
            "basis": "observation",
            "ref": "event:b",
            "expr": ["le", ["int", "0"], ["v", "t_b"]],
        },
        {
            "id": "p:observed_upper_b",
            "basis": "observation",
            "ref": "event:b",
            "expr": ["le", ["v", "t_b"], ["int", "8"]],
        },
    ]
    trace_origin = {
        "build_id": "demo-capture-v1",
        "input_digest": "sha256:demo-capture",
        "event_ids": ["a", "b"],
        "complete": True,
        "source": {
            "producer": "keel-obsd",
            "events": ["a", "b"],
        },
    }
    no_witness = _base_vc(
        vc_id="vc:demo:trace:ordered",
        scope="trace",
        origin=trace_origin,
        symbols={"t_a": "Int", "t_b": "Int"},
        premises=trace_premises,
        goal=["le", ["v", "t_a"], ["int", "8"]],
        bound={"kind": "schedule", "max_steps": 8, "max_schedules": 4},
    )
    witness = _base_vc(
        vc_id="vc:demo:trace:reordered",
        scope="trace",
        origin=trace_origin,
        symbols={"t_a": "Int", "t_b": "Int"},
        premises=trace_premises,
        goal=["lt", ["v", "t_a"], ["v", "t_b"]],
        bound={"kind": "schedule", "max_steps": 8, "max_schedules": 4},
    )

    cases = [
        DemoCase("guarded_slice", guarded, "proved", 0),
        DemoCase("boundary_countermodel", boundary, "countermodel", 1),
        DemoCase("bounded_no_witness", no_witness, "no_witness_within_bound", 0),
        DemoCase("bounded_witness", witness, "witness", 1),
    ]
    for case in cases:
        validate_vc_v1(case.vc)
    return cases


def _evaluate_expression(
    expr: Sequence[Any],
    model: Mapping[str, Any],
) -> Any:
    op = expr[0]
    if op == "v":
        if expr[1] not in model:
            raise DemoFailure(f"model does not bind symbol {expr[1]!r}")
        return model[expr[1]]
    if op == "int":
        return int(expr[1], 10)
    if op == "bool":
        return expr[1]
    if op == "not":
        return not _evaluate_expression(expr[1], model)
    if op == "ite":
        branch = expr[2] if _evaluate_expression(expr[1], model) else expr[3]
        return _evaluate_expression(branch, model)
    if op == "mul_const":
        return (
            _evaluate_expression(expr[1], model)
            * int(expr[2], 10)
        )
    if op == "in_bounds":
        index = _evaluate_expression(expr[1], model)
        length = _evaluate_expression(expr[2], model)
        return 0 <= index < length
    if op == "in_slice":
        low = _evaluate_expression(expr[1], model)
        high = _evaluate_expression(expr[2], model)
        length = _evaluate_expression(expr[3], model)
        return 0 <= low <= high <= length

    left = _evaluate_expression(expr[1], model)
    right = _evaluate_expression(expr[2], model)
    if op == "and":
        return bool(left) and bool(right)
    if op == "or":
        return bool(left) or bool(right)
    if op == "implies":
        return (not bool(left)) or bool(right)
    if op == "eq":
        return left == right
    if op == "lt":
        return left < right
    if op == "le":
        return left <= right
    if op == "add":
        return left + right
    if op == "sub":
        return left - right
    raise DemoFailure(f"cannot evaluate unknown expression operator {op!r}")


def _compiler_slice_pair(
    vcs: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    def select(function: str) -> dict[str, Any]:
        matches = [
            vc
            for vc in vcs
            if f".{function}:" in vc["id"]
            and "slice.bounds" in vc["id"].split(":")
        ]
        if len(matches) != 1:
            raise IntegrationFailure(
                f"expected exactly one {function} slice.bounds VC, "
                f"got {len(matches)}"
            )
        return copy.deepcopy(dict(matches[0]))

    return select("slice_guarded"), select("slice_weak")


def _assert_compiler_slice_results(
    guarded_vc: Mapping[str, Any],
    guarded_result: Mapping[str, Any],
    weakened_vc: Mapping[str, Any],
    weakened_result: Mapping[str, Any],
) -> None:
    if guarded_result["status"] != "proved":
        raise IntegrationFailure(
            f"compiler guarded slice expected proved, got {guarded_result['status']!r}"
        )
    if weakened_result["status"] != "countermodel":
        raise IntegrationFailure(
            "compiler weakened slice expected countermodel, "
            f"got {weakened_result['status']!r}"
        )
    validate_result_evidence(guarded_result, guarded_vc)
    validate_result_evidence(weakened_result, weakened_vc)
    if not is_cacheable_result(guarded_result, vc=guarded_vc):
        raise IntegrationFailure("compiler guarded proof is not cacheable")

    model = weakened_result["evidence"].get("model")
    if not isinstance(model, Mapping):
        raise IntegrationFailure("compiler weakened slice has no boundary model")
    for premise in weakened_vc["premises"]:
        if not _evaluate_expression(premise["expr"], model):
            raise IntegrationFailure(
                f"compiler boundary model violates premise {premise['id']!r}"
            )
    if _evaluate_expression(weakened_vc["goal"], model):
        raise IntegrationFailure("compiler boundary model does not refute the goal")
    if model.get("hi", 0) <= model.get("data_len", -1):
        raise IntegrationFailure(
            f"compiler boundary model is not at the missing upper bound: {dict(model)!r}"
        )


def _assert_demo_details(
    cases: Sequence[DemoCase],
) -> None:
    by_name = {case.name: case for case in cases}
    boundary = by_name["boundary_countermodel"].result
    if boundary is None:
        raise DemoFailure("boundary countermodel result is missing")
    model = boundary["evidence"].get("model")
    if not isinstance(model, Mapping):
        raise DemoFailure("boundary countermodel did not include a parsed model")
    if model.get("i") != model.get("len"):
        raise DemoFailure(
            f"boundary countermodel must have i=len, got {dict(model)!r}"
        )
    if not isinstance(model.get("len"), int) or model["len"] < 0:
        raise DemoFailure(f"boundary length is invalid: {model.get('len')!r}")

    guarded = by_name["guarded_slice"].result
    if guarded is None or not guarded["evidence"].get("unsat_core"):
        raise DemoFailure("guarded proof did not retain a non-empty unsat core")
    if not is_cacheable_result(guarded):
        raise DemoFailure("guarded proof result is not cacheable")

    witness = by_name["bounded_witness"].result
    if witness is None:
        raise DemoFailure("bounded witness result is missing")
    witness_model = witness["evidence"].get("model")
    if not isinstance(witness_model, Mapping):
        raise DemoFailure("bounded witness did not include a parsed model")
    if witness_model.get("t_a", -1) < witness_model.get("t_b", 1):
        raise DemoFailure(
            f"bounded witness does not violate event order: {dict(witness_model)!r}"
        )

    for case in cases:
        if case.result is None:
            raise DemoFailure(f"{case.name} produced no result")
        if case.result["status"] != case.expected_status:
            raise DemoFailure(
                f"{case.name} expected {case.expected_status}, "
                f"got {case.result['status']}"
            )


def _control_result(
    status: str,
    *,
    evidence: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "version": 1,
        "vc_id": "control:fail_closed",
        "scope": "program",
        "status": status,
        "reason": f"synthetic {status} control",
        "evidence": copy.deepcopy(dict(evidence or {})),
    }


def run_fail_closed_controls(solver: Z3CLI) -> list[dict[str, Any]]:
    """Verify that empty, unknown, and SMT-error paths are never accepted."""

    checks: list[dict[str, Any]] = []

    empty = aggregate_verdicts([], expected={})
    if empty.ok or empty.exit_code != 2:
        raise DemoFailure("empty VC set was not rejected")
    checks.append(
        {
            "name": "empty_vc_set",
            "rejected": True,
            "exit_code": empty.exit_code,
            "failures": list(empty.failures),
        }
    )

    unknown_script = """\
(set-option :rlimit 1)
(set-logic QF_LIA)
(declare-fun x () Int)
(assert (> x 0))
(assert (< x 1))
(check-sat)
"""
    unknown_run = solver.run(unknown_script)
    if unknown_run.status != "unknown":
        raise DemoFailure(
            f"expected the rlimit control to return unknown, got {unknown_run.status!r}"
        )
    unknown_result = _control_result("unknown")
    validate_result_v1(unknown_result)
    unknown_batch = aggregate_verdicts(
        [unknown_result],
        expected={"control:fail_closed": "proved"},
    )
    if unknown_batch.ok or unknown_batch.exit_code != 2:
        raise DemoFailure("unknown result did not fail an expected-proof assertion")
    checks.append(
        {
            "name": "unknown_result",
            "rejected": True,
            "solver_status": unknown_run.status,
            "exit_code": unknown_batch.exit_code,
            "failures": list(unknown_batch.failures),
        }
    )

    malformed_script = """\
(set-logic QF_LIA)
(assert (and ))
(check-sat)
"""
    malformed = solver.run(malformed_script)
    if malformed.status != "error":
        raise DemoFailure(
            "malformed SMT was not classified as an error: "
            f"status={malformed.status!r}, stdout={malformed.stdout!r}, "
            f"stderr={malformed.stderr!r}"
        )
    error_result = _control_result(
        "error",
        evidence={"error": malformed.reason, "smt_error": malformed.has_smt_error},
    )
    validate_result_v1(error_result)
    error_batch = aggregate_verdicts(
        [error_result],
        expected={"control:fail_closed": "proved"},
    )
    if error_batch.ok or error_batch.exit_code != 2:
        raise DemoFailure("SMT error did not fail the expected-proof assertion")
    checks.append(
        {
            "name": "smt_error",
            "rejected": True,
            "solver_status": malformed.status,
            "exit_code": error_batch.exit_code,
            "failures": list(error_batch.failures),
        }
    )
    return checks


def run_suite_2_predictive_deadlock() -> None:
    """Run the original synthetic lock-order fixtures through Track A."""
    from scripts.obs_hunt.predictive_concurrency_hunter import (
        KeelObsEventKind,
        KeelObsEventRec,
        predict_lock_deadlocks_z3,
    )

    print("\n" + "=" * 74)
    print("[Suite 2] Normal Contention-Free Trace -> Z3 Lock-Order Deadlock Prediction")
    print("=" * 74)

    normal_trace = [
        KeelObsEventRec(0, 1_000_000, 100, 1, 900, 0, KeelObsEventKind.TASK_SPAWN, target_id=101),
        KeelObsEventRec(1, 1_010_000, 100, 1, 901, 0, KeelObsEventKind.TASK_SPAWN, target_id=102),
        KeelObsEventRec(2, 1_100_000, 101, 1, 1001, 1, KeelObsEventKind.LOCK_ACQUIRE, target_id=1),
        KeelObsEventRec(3, 1_200_000, 101, 1, 1002, 1, KeelObsEventKind.LOCK_ACQUIRE, target_id=2),
        KeelObsEventRec(4, 1_300_000, 101, 1, 1003, 1, KeelObsEventKind.LOCK_RELEASE, target_id=2),
        KeelObsEventRec(5, 1_400_000, 101, 1, 1004, 1, KeelObsEventKind.LOCK_RELEASE, target_id=1),
        KeelObsEventRec(6, 11_100_000, 102, 1, 2001, 2, KeelObsEventKind.LOCK_ACQUIRE, target_id=2),
        KeelObsEventRec(7, 11_200_000, 102, 1, 2002, 2, KeelObsEventKind.LOCK_ACQUIRE, target_id=1),
        KeelObsEventRec(8, 11_300_000, 102, 1, 2003, 2, KeelObsEventKind.LOCK_RELEASE, target_id=1),
        KeelObsEventRec(9, 11_400_000, 102, 1, 2004, 2, KeelObsEventKind.LOCK_RELEASE, target_id=2),
    ]

    t0 = time.perf_counter()
    deadlocks = predict_lock_deadlocks_z3(normal_trace)
    dt_ms = (time.perf_counter() - t0) * 1000.0
    assert len(deadlocks) == 1, f"Expected 1 predicted deadlock, got {len(deadlocks)}"
    dl = deadlocks[0]
    print(f"Z3 solved causal reordering in {dt_ms:.2f} ms -> PREDICTED DEADLOCK FOUND!")
    print(
        f"  - Cycle: Fiber {dl.fiber_a} holds Lock({dl.lock_held_by_a}) waiting for Lock({dl.lock_wanted_by_a}) @site={dl.site_a_wait}\n"
        f"           Fiber {dl.fiber_b} holds Lock({dl.lock_held_by_b}) waiting for Lock({dl.lock_wanted_by_b}) @site={dl.site_b_wait}"
    )
    for step, fid, kind, target, site in dl.witness_schedule:
        print(f"      step {step}: Fiber {fid} -> {kind:<22} target={target} (site_id={site})")

    gated_trace = [
        KeelObsEventRec(0, 1_000_000, 101, 1, 1000, 1, KeelObsEventKind.LOCK_ACQUIRE, target_id=99),
        KeelObsEventRec(1, 1_100_000, 101, 1, 1001, 1, KeelObsEventKind.LOCK_ACQUIRE, target_id=1),
        KeelObsEventRec(2, 1_200_000, 101, 1, 1002, 1, KeelObsEventKind.LOCK_ACQUIRE, target_id=2),
        KeelObsEventRec(3, 1_300_000, 101, 1, 1003, 1, KeelObsEventKind.LOCK_RELEASE, target_id=2),
        KeelObsEventRec(4, 1_400_000, 101, 1, 1004, 1, KeelObsEventKind.LOCK_RELEASE, target_id=1),
        KeelObsEventRec(5, 1_500_000, 101, 1, 1005, 1, KeelObsEventKind.LOCK_RELEASE, target_id=99),
        KeelObsEventRec(6, 9_000_000, 102, 1, 2000, 2, KeelObsEventKind.LOCK_ACQUIRE, target_id=99),
        KeelObsEventRec(7, 9_100_000, 102, 1, 2001, 2, KeelObsEventKind.LOCK_ACQUIRE, target_id=2),
        KeelObsEventRec(8, 9_200_000, 102, 1, 2002, 2, KeelObsEventKind.LOCK_ACQUIRE, target_id=1),
        KeelObsEventRec(9, 9_300_000, 102, 1, 2003, 2, KeelObsEventKind.LOCK_RELEASE, target_id=1),
        KeelObsEventRec(10, 9_400_000, 102, 1, 2004, 2, KeelObsEventKind.LOCK_RELEASE, target_id=2),
        KeelObsEventRec(11, 9_500_000, 102, 1, 2005, 2, KeelObsEventKind.LOCK_RELEASE, target_id=99),
    ]
    assert predict_lock_deadlocks_z3(gated_trace) == [], "Gatelock soundness check failed: expected UNSAT!"
    print("  - Soundness check (common gate lock 99): UNSAT (0 false positives)")


def _optional_module(name: str) -> tuple[Any | None, bool, str]:
    path = SCRIPT_DIR / f"{name}.py"
    if not path.is_file():
        return None, False, "module is not present in this worktree"
    try:
        return importlib.import_module(f"scripts.obs_hunt.{name}"), True, ""
    except Exception as exc:  # pragma: no cover - depends on sibling integration
        return None, True, f"import failed: {type(exc).__name__}: {exc}"


def _check_trace_ingest() -> IntegrationCheck:
    module, present, error = _optional_module("trace_ingest")
    if not present:
        return IntegrationCheck("trace_ingest", False, False, True, error)
    if module is None:
        return IntegrationCheck("trace_ingest", True, False, False, error)
    loader = getattr(module, "load_trace", None)
    if not callable(loader):
        return IntegrationCheck(
            "trace_ingest",
            True,
            False,
            False,
            "public load_trace(path, producer) entry point is missing",
        )

    fixture_dir = REPO_ROOT / "tests" / "obs_hunt" / "fixtures"
    fixtures = [
        ("obsd_trace.jsonl", "keel-obsd"),
        ("flight_recorder.capture", "rt_obs_stub"),
        ("structured_trace.jsonl", "std.obs.Logger"),
    ]
    loaded = 0
    for filename, producer in fixtures:
        path = fixture_dir / filename
        if not path.is_file():
            continue
        try:
            trace = loader(path, producer)
            validate_trace_v1(trace)
        except Exception as exc:
            return IntegrationCheck(
                "trace_ingest",
                True,
                True,
                False,
                f"{filename}: {type(exc).__name__}: {exc}",
            )
        loaded += 1
    if loaded == 0:
        return IntegrationCheck(
            "trace_ingest",
            True,
            False,
            True,
            "module present; producer fixtures are not integrated yet",
        )
    return IntegrationCheck(
        "trace_ingest",
        True,
        True,
        True,
        f"normalized and validated {loaded} producer fixture(s)",
    )


def _check_kir_vc(
    solver: Z3CLI,
    out_dir: Path,
    *,
    expected_candidate_coverage: Mapping[str, Any] | None = None,
) -> tuple[IntegrationCheck, LoweredCandidates | None]:
    module, present, error = _optional_module("kir_vc")
    if not present:
        return IntegrationCheck("kir_vc", False, False, True, error), None
    if module is None:
        return IntegrationCheck("kir_vc", True, False, False, error), None
    invoke_compiler = getattr(module, "invoke_compiler", None)
    lower_analysis = getattr(module, "lower_analysis", None)
    if not callable(invoke_compiler) or not callable(lower_analysis):
        return IntegrationCheck(
            "kir_vc",
            True,
            False,
            False,
            "public invoke_compiler/lower_analysis entry points are missing",
        ), None

    fixture_dir = REPO_ROOT / "tests" / "obs_hunt" / "fixtures"
    source_path = fixture_dir / "rfc12_contracts.keel"
    if not source_path.is_file():
        return IntegrationCheck(
            "kir_vc",
            True,
            False,
            True,
            "module present; compiler source fixture is not integrated yet",
        ), None
    try:
        report = invoke_compiler(source_path)
        lowering = lower_analysis(report, source_path)
        vcs = list(lowering.vcs)
        diagnostics_value = getattr(lowering, "diagnostics", None)
        if diagnostics_value is None:
            raise IntegrationFailure("lowering did not expose diagnostics")
        diagnostics = list(diagnostics_value)
        for vc in vcs:
            validate_vc_v1(vc)
        if not vcs:
            raise IntegrationFailure("analysis produced an empty VC set")
        vc_ids = [vc["id"] for vc in vcs]
        if len(set(vc_ids)) != len(vc_ids):
            raise IntegrationFailure("analysis produced duplicate VC ids")
        lowering_coverage = build_candidate_coverage(vcs, diagnostics)
        if expected_candidate_coverage is not None:
            stage_expectation = {
                key: value
                for key, value in expected_candidate_coverage.items()
                if key in {"total_sites", "total_candidate_sites", "unsupported"}
            }
            assert_candidate_coverage(
                lowering_coverage,
                stage_expectation,
                context="fixture lowering",
            )
        guarded_vc, weakened_vc = _compiler_slice_pair(vcs)
        direct_dir = out_dir / "direct-z3"
        guarded_result = _solve_vc(solver, guarded_vc, direct_dir)
        weakened_result = _solve_vc(solver, weakened_vc, direct_dir)
        _assert_compiler_slice_results(
            guarded_vc,
            guarded_result,
            weakened_vc,
            weakened_result,
        )
    except Exception as exc:
        return IntegrationCheck(
            "kir_vc",
            True,
            True,
            False,
            f"{type(exc).__name__}: {exc}",
        ), None
    return IntegrationCheck(
        "kir_vc",
        True,
        True,
        True,
        f"live compiler lowered {len(vcs)} VC(s) and reported "
        f"{lowering_coverage.unsupported} unsupported diagnostic(s); "
        f"candidate denominator {lowering_coverage.total_sites}; direct Z3 "
        "proved the guarded slice and refuted the weakened upper bound; the "
        "complete lowered set is available for Track C",
    ), LoweredCandidates(vcs, diagnostics)


def _check_vc_backends(
    cases: Sequence[DemoCase],
    solver: Z3CLI,
    out_dir: Path,
    compiler_vcs: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[IntegrationCheck, Mapping[str, str]]:
    module, present, error = _optional_module("vc_backends")
    if not present:
        return IntegrationCheck("vc_backends", False, False, True, error), {}
    if module is None:
        return IntegrationCheck("vc_backends", True, False, False, error), {}
    check_vc = getattr(module, "check_vc", None)
    if not callable(check_vc):
        return (
            IntegrationCheck(
                "vc_backends",
                True,
                False,
                False,
                "public check_vc/v1 entry point is missing",
            ),
            {},
        )

    work = [
        (case.name, case.vc, case.expected_status)
        for case in cases
    ]

    emit_why3 = getattr(module, "emit_why3", None)
    if not callable(emit_why3):
        return (
            IntegrationCheck(
                "vc_backends",
                True,
                False,
                False,
                "public emit_why3/v1 entry point is missing",
            ),
            {},
        )

    lowered = tuple(compiler_vcs or ())
    statuses: dict[str, str] = {}
    try:
        for index, (name, vc, expected_status) in enumerate(work):
            result = check_vc(
                vc,
                out_dir / f"case-{index}",
                z3_path=solver.binary,
                timeout=solver.timeout,
            )
            validate_result_evidence(result, vc)
            if result["status"] != expected_status:
                raise IntegrationFailure(
                    f"{name}: expected {expected_status}, "
                    f"got {result['status']}"
                )
            why3_text = emit_why3(vc)
            if not isinstance(why3_text, str) or not re.search(
                r"(?m)^\s*goal\b",
                why3_text,
            ):
                raise IntegrationFailure(
                    f"{name}: emit_why3 did not emit a Why3 goal"
                )
            why3_text_path = out_dir / f"{name}.mlw"
            why3_text_path.write_text(why3_text, encoding="utf-8")

        if compiler_vcs is not None and not lowered:
            raise IntegrationFailure("compiler lowering produced no VCs")
        lowered_ids = [vc["id"] for vc in lowered]
        if len(set(lowered_ids)) != len(lowered_ids):
            raise IntegrationFailure("compiler lowering produced duplicate VC ids")
        for vc in lowered:
            validate_vc_v1(vc)

        for pass_index in range(2):
            for index, vc in enumerate(lowered):
                name = f"compiler_vc_{index}"
                directory = out_dir / f"{name}-pass-{pass_index + 1}"
                result = check_vc(
                    vc,
                    directory,
                    z3_path=solver.binary,
                    timeout=solver.timeout,
                )
                validate_result_evidence(result, vc)
                status = result["status"]
                if status not in _CONCLUSIVE_COMPILER_STATUSES:
                    raise IntegrationFailure(
                        f"{name}: inconclusive compiler verdict {status!r}"
                    )
                if pass_index == 0:
                    statuses[vc["id"]] = status
                    why3_text = emit_why3(vc)
                    if not isinstance(why3_text, str) or not re.search(
                        r"(?m)^\s*goal\b",
                        why3_text,
                    ):
                        raise IntegrationFailure(
                            f"{name}: emit_why3 did not emit a Why3 goal"
                        )
                    (out_dir / f"{name}.mlw").write_text(
                        why3_text,
                        encoding="utf-8",
                    )
                elif status != statuses[vc["id"]]:
                    raise IntegrationFailure(
                        f"{name}: nondeterministic verdict "
                        f"{statuses[vc['id']]!r} then {status!r}"
                    )

        if lowered:
            guarded_vc, weakened_vc = _compiler_slice_pair(lowered)
            if statuses[guarded_vc["id"]] != "proved":
                raise IntegrationFailure(
                    "compiler guarded slice expected proved, got "
                    f"{statuses[guarded_vc['id']]!r}"
                )
            if statuses[weakened_vc["id"]] != "countermodel":
                raise IntegrationFailure(
                    "compiler weakened slice expected countermodel, got "
                    f"{statuses[weakened_vc['id']]!r}"
                )
    except Exception as exc:
        return (
            IntegrationCheck(
                "vc_backends",
                True,
                True,
                False,
                f"{type(exc).__name__}: {exc}",
                confirmed_statuses=dict(statuses),
            ),
            {},
        )
    compiler_detail = (
        f"; solved {len(lowered)} lowered compiler VC(s) deterministically "
        f"across two passes and emitted {len(lowered)} Why3 goal(s)"
        if lowered
        else ""
    )
    return (
        IntegrationCheck(
            "vc_backends",
            True,
            True,
            True,
            f"Z3/Why3 backend reproduced {len(work)} expected verdict(s)"
            f"{compiler_detail}",
            confirmed_statuses=dict(statuses),
        ),
        statuses,
    )


def _find_result_records(directory: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if not directory.exists():
        return records
    for path in sorted(directory.rglob("*.json")):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if (
            isinstance(value, Mapping)
            and value.get("version") == 1
            and isinstance(value.get("vc_id"), str)
            and isinstance(value.get("status"), str)
            and "evidence" in value
        ):
            records.append(dict(value))
    return records


def _solver_result_exit_code(result: Mapping[str, Any]) -> int:
    evidence = result.get("evidence")
    if (
        result["status"] == "error"
        and isinstance(evidence, Mapping)
        and evidence.get("kind") in INPUT_ERROR_KINDS
    ):
        return 2
    return VERDICT_EXIT_CODES[result["status"]]


def _run_solver_runner_case(
    solver: Z3CLI,
    vc: Mapping[str, Any],
    case_dir: Path,
    env: Mapping[str, str],
) -> tuple[subprocess.CompletedProcess[str], list[dict[str, Any]]]:
    case_dir.mkdir(parents=True, exist_ok=True)
    vc_path = case_dir / "vc.json"
    vc_path.write_text(
        json.dumps(vc, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    process = subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.obs_hunt.solver_runner",
            "--vc",
            str(vc_path),
            "--out",
            str(case_dir / "out"),
        ],
        cwd=str(REPO_ROOT),
        env=dict(env),
        capture_output=True,
        check=False,
        text=True,
        timeout=solver.timeout + 15.0,
    )
    records = _find_result_records(case_dir / "out")
    matching = [
        record for record in records if record.get("vc_id") == vc["id"]
    ]
    return process, matching


def _check_solver_runner(
    cases: Sequence[DemoCase],
    solver: Z3CLI,
    out_dir: Path,
    compiler_vcs: Sequence[Mapping[str, Any]] | None = None,
    expected_statuses: Mapping[str, str] | None = None,
) -> IntegrationCheck:
    module, present, error = _optional_module("solver_runner")
    if not present:
        return IntegrationCheck("solver_runner", False, False, True, error)
    if module is None:
        return IntegrationCheck("solver_runner", True, False, False, error)

    compiler_mode = compiler_vcs is not None
    lowered = tuple(compiler_vcs or ())
    expected_by_id = dict(expected_statuses or {})
    statuses: dict[str, str] = {}

    if compiler_vcs is not None:
        if not lowered:
            return IntegrationCheck(
                "solver_runner",
                True,
                True,
                False,
                "compiler lowering produced no VCs",
            )
        selected = [
            (f"compiler_vc_{index}", vc, None, None)
            for index, vc in enumerate(lowered)
        ]
        lowered_ids = {vc["id"] for vc in lowered}
        if expected_by_id and set(expected_by_id) != lowered_ids:
            return IntegrationCheck(
                "solver_runner",
                True,
                True,
                False,
                "backend verdict map does not cover the complete lowered VC set",
            )
        pass_count = 1 if expected_by_id else 2
    else:
        selected = [
            (
                "guarded_slice",
                next(case for case in cases if case.name == "guarded_slice").vc,
                "proved",
                0,
            ),
            (
                "boundary_countermodel",
                next(
                    case
                    for case in cases
                    if case.name == "boundary_countermodel"
                ).vc,
                "countermodel",
                1,
            ),
        ]
        pass_count = 1

    env = os.environ.copy()
    env["RFC12_Z3"] = solver.binary

    def execute_case(
        name: str,
        vc: Mapping[str, Any],
        pass_index: int,
        expected_status: str | None,
        expected_exit: int | None,
    ) -> str:
        case_dir = out_dir / f"pass-{pass_index + 1}" / name
        process, matching = _run_solver_runner_case(solver, vc, case_dir, env)
        if not matching:
            raise IntegrationFailure(
                f"{name}: CLI did not publish a ResultV1 record"
            )

        result_statuses: set[str] = set()
        for result in matching:
            validate_result_evidence(result, vc)
            result_statuses.add(result["status"])
            actual_exit = _solver_result_exit_code(result)
            if process.returncode != actual_exit:
                raise IntegrationFailure(
                    f"{name}: CLI exit {process.returncode} does not match "
                    f"result status {result['status']!r} (expected {actual_exit})"
                )
        if len(result_statuses) != 1:
            raise IntegrationFailure(
                f"{name}: CLI published inconsistent result statuses "
                f"{sorted(result_statuses)}"
            )

        status = next(iter(result_statuses))
        if status not in _CONCLUSIVE_COMPILER_STATUSES:
            raise IntegrationFailure(
                f"{name}: inconclusive CLI verdict {status!r}"
            )
        if expected_status is not None and status != expected_status:
            raise IntegrationFailure(
                f"{name}: expected {expected_status}, got {status}"
            )
        if expected_exit is not None and process.returncode != expected_exit:
            raise IntegrationFailure(
                f"{name}: expected exit {expected_exit}, "
                f"got {process.returncode}: {process.stderr.strip()}"
            )
        return status

    try:
        for pass_index in range(pass_count):
            for name, vc, expected_status, expected_exit in selected:
                if compiler_mode:
                    if expected_by_id:
                        expected_status = expected_by_id[vc["id"]]
                        expected_exit = VERDICT_EXIT_CODES[expected_status]
                    elif pass_index > 0:
                        expected_status = statuses[vc["id"]]
                        expected_exit = VERDICT_EXIT_CODES[expected_status]
                status = execute_case(
                    name,
                    vc,
                    pass_index,
                    expected_status,
                    expected_exit,
                )
                if compiler_mode:
                    previous = statuses.get(vc["id"])
                    if previous is not None and previous != status:
                        raise IntegrationFailure(
                            f"{name}: nondeterministic CLI verdict "
                            f"{previous!r} then {status!r}"
                        )
                    statuses[vc["id"]] = status

        if compiler_mode:
            guarded_vc, weakened_vc = _compiler_slice_pair(lowered)
            if statuses[guarded_vc["id"]] != "proved":
                raise IntegrationFailure(
                    "compiler guarded slice expected proved, got "
                    f"{statuses[guarded_vc['id']]!r}"
                )
            if statuses[weakened_vc["id"]] != "countermodel":
                raise IntegrationFailure(
                    "compiler weakened slice expected countermodel, got "
                    f"{statuses[weakened_vc['id']]!r}"
                )
    except Exception as exc:
        return IntegrationCheck(
            "solver_runner",
            True,
            True,
            False,
            f"{type(exc).__name__}: {exc}",
        )

    return IntegrationCheck(
        "solver_runner",
        True,
        True,
        True,
        (
            f"CLI reproduced all {len(lowered)} compiler-derived verdict(s) "
            "deterministically"
            if compiler_mode
            else "CLI reproduced expected positive and negative exit codes"
        ),
    )


def run_integration_checks(
    cases: Sequence[DemoCase],
    solver: Z3CLI,
    out_dir: Path,
) -> IntegrationChecks:
    out_dir.mkdir(parents=True, exist_ok=True)
    kir_check, compiler_vcs = _check_kir_vc(
        solver,
        out_dir / "kir_vc",
        expected_candidate_coverage=KNOWN_FIXTURE_CANDIDATE_COVERAGE,
    )
    backend_check, compiler_statuses = _check_vc_backends(
        cases,
        solver,
        out_dir / "vc_backends",
        compiler_vcs,
    )
    coverage_statuses = (
        backend_check.confirmed_statuses
        if backend_check.confirmed_statuses is not None
        else compiler_statuses
    )
    candidate_coverage = None
    compiler_diagnostics = getattr(compiler_vcs, "diagnostics", None)
    if compiler_diagnostics is not None:
        try:
            candidate_coverage = build_candidate_coverage(
                compiler_vcs,
                compiler_diagnostics,
                coverage_statuses,
            )
            if backend_check.present and backend_check.ok:
                assert_candidate_coverage(
                    candidate_coverage,
                    KNOWN_FIXTURE_CANDIDATE_COVERAGE,
                    context="fixture candidate coverage",
                )
        except Exception as exc:
            kir_check.ok = False
            kir_check.detail = f"{kir_check.detail}; {type(exc).__name__}: {exc}"
    checks = [
        _check_trace_ingest(),
        kir_check,
        backend_check,
        _check_solver_runner(
            cases,
            solver,
            out_dir / "solver_runner",
            compiler_vcs,
            compiler_statuses,
        ),
    ]
    return IntegrationChecks(
        checks,
        candidate_coverage=candidate_coverage,
    )


@contextlib.contextmanager
def _workspace(path: str | None):
    if path is not None:
        root = Path(path).resolve()
        root.mkdir(parents=True, exist_ok=True)
        yield root
        return
    with tempfile.TemporaryDirectory(prefix="rfc12-track-d-") as directory:
        yield Path(directory)


def _print_human_report(report: DemoReport) -> None:
    print("RFC-0012 Track D direct-Z3 verification demo")
    print(f"Z3: {report.z3['version']} ({report.z3['binary']})")
    print("")
    print("Standalone obligations:")
    for case in report.cases:
        assert case.result is not None
        print(
            f"  PASS {case.name:<25} expected={case.expected_status:<24} "
            f"actual={case.result['status']}"
        )
    print("")
    print(
        f"Batch verdict: exit={report.batch.exit_code} ok={report.batch.ok} "
        f"({json.dumps(dict(report.batch.statuses), sort_keys=True)})"
    )
    print("Fail-closed controls:")
    for check in report.fail_closed_checks:
        print(
            f"  PASS {check['name']:<25} rejected=True "
            f"exit={check['exit_code']}"
        )
    print("Sibling integration:")
    for check in report.integrations:
        state = "absent" if not check.present else ("PASS" if check.ok else "FAIL")
        print(f"  {state:<6} {check.module:<15} {check.detail}")
    if report.candidate_coverage is not None:
        coverage = report.candidate_coverage.as_dict()
        print(
            "Candidate coverage: "
            f"total={coverage['total_sites']} "
            f"proved={coverage['proved']} "
            f"refuted={coverage['refuted']} "
            f"infeasible={coverage['infeasible']} "
            f"unsupported={coverage['unsupported']} "
            f"missing={coverage['missing']}"
        )
    print("")
    print(f"PASS in {report.elapsed_ms:.1f} ms")


def run_demo(
    *,
    z3_binary: str,
    timeout: float,
    out_dir: Path,
    run_integration: bool = True,
) -> DemoReport:
    started = time.monotonic()
    solver = Z3CLI(z3_binary, timeout=timeout)
    cases = build_demo_cases()
    for case in cases:
        case.result = _solve_vc(solver, case.vc, out_dir / "standalone")

    expected = {case.vc["id"]: case.expected_status for case in cases}
    batch = assert_expected_verdicts(
        [case.result for case in cases if case.result is not None],
        expected,
        expected_vc_ids=expected.keys(),
    )
    _assert_demo_details(cases)
    if batch.exit_code != 1:
        raise DemoFailure(
            "mixed positive/negative batch must preserve countermodel precedence "
            f"and report exit 1, got {batch.exit_code}"
        )

    fail_closed = run_fail_closed_controls(solver)
    integrations = (
        run_integration_checks(cases, solver, out_dir / "integration")
        if run_integration
        else []
    )
    failed_integrations = [
        check for check in integrations if check.present and not check.ok
    ]
    if failed_integrations:
        details = "; ".join(
            f"{check.module}: {check.detail}" for check in failed_integrations
        )
        raise IntegrationFailure(details)

    return DemoReport(
        z3=solver.identity,
        cases=cases,
        batch=batch,
        fail_closed_checks=fail_closed,
        integrations=integrations,
        candidate_coverage=getattr(
            integrations,
            "candidate_coverage",
            None,
        ),
        elapsed_ms=(time.monotonic() - started) * 1000.0,
    )


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--z3",
        default=os.environ.get("RFC12_Z3", DEFAULT_Z3),
        help="direct Z3 executable (default: RFC12_Z3 or /opt/homebrew/bin/z3)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        help="per-query solver timeout in seconds",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="retain queries, transcripts, and integration artifacts in this directory",
    )
    parser.add_argument(
        "--skip-integration",
        action="store_true",
        help="run only the self-contained Track D checks",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit the complete report as JSON",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.timeout <= 0:
        print("error: --timeout must be positive", file=sys.stderr)
        return 3
    try:
        with _workspace(args.out) as out_dir:
            report = run_demo(
                z3_binary=args.z3,
                timeout=args.timeout,
                out_dir=out_dir,
                run_integration=not args.skip_integration,
            )
            if args.json:
                print(json.dumps(report.as_dict(), indent=2, sort_keys=True))
            else:
                _print_human_report(report)
        return 0
    except (
        ContractValidationError,
        DemoFailure,
        IntegrationFailure,
        OSError,
        RuntimeError,
        subprocess.SubprocessError,
    ) as exc:
        print(f"FAIL: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
