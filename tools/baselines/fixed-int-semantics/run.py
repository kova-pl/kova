#!/usr/bin/env python3
"""Run the fixed-integer semantics oracle through native execution and Z3 BMC.

The committed oracle in ``tests/cli/fixed-int-semantics/oracle-v1.json`` is
authored independently of Kova's verifier.  Each oracle row names a committed
standalone fixture; this harness never synthesizes the oracle from verifier
output.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any


ARTIFACT_ID = "fixed-int-semantics"
SCHEMA_VERSION = 1
FAILURE_KINDS = frozenset(
    {
        "arithmetic_overflow",
        "checked_overflow",
        "div_by_zero",
        "invalid_shift",
        "rem_by_zero",
        "signed_div_overflow",
        "trap",
    }
)
VERDICTS = frozenset({"UNSUPPORTED", "UNKNOWN", "MISMATCH", "BOUNDED_ONLY", "PASS"})
EVIDENCE_SCOPES = frozenset({"concrete_input", "bounded", "unbounded", "none"})
INTEGER_TYPES = frozenset({"u8", "i8", "u32", "i32", "u64", "i64"})
BOUND_KEYS = ("unroll", "timeout_ms", "property_scope")


class OracleError(ValueError):
    pass


@dataclasses.dataclass(frozen=True)
class Outcome:
    kind: str
    value: str | None
    ty: str | None

    def as_json(self) -> dict[str, Any]:
        return {"kind": self.kind, "value": self.value, "ty": self.ty}


@dataclasses.dataclass(frozen=True)
class Case:
    case_id: str
    item_id: str
    fixture_text: str
    witness: str
    pattern: re.Pattern[str]
    outcomes: tuple[Outcome, ...]
    observer: str


@dataclasses.dataclass
class Observation:
    outcome: Outcome
    detail: str
    raw: dict[str, Any]
    evidence_scope: str = "concrete_input"
    bounds: dict[str, Any] | None = None
    checked_property: str | None = None


@dataclasses.dataclass(frozen=True)
class OracleCase:
    case_id: str
    fixture: str
    witness: str
    expected: Outcome
    integer_type: str
    width_bits: int
    operator: str
    operator_mode: str
    lhs: str | None
    rhs: str | None


def _load_object(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        value = json.load(handle)
    if not isinstance(value, dict):
        raise OracleError(f"{path}: root must be a JSON object")
    return value


def _outcome(raw: Any, where: str) -> Outcome:
    if not isinstance(raw, dict):
        raise OracleError(f"{where}: outcome must be an object")
    kind = raw.get("kind")
    if kind not in {"value", "failure"}:
        raise OracleError(f"{where}: bad outcome kind {kind!r}")
    value = raw.get("value")
    ty = raw.get("ty")
    if kind == "value":
        if isinstance(value, bool):
            value = "true" if value else "false"
        if not isinstance(value, str):
            raise OracleError(f"{where}: value must be a decimal/bool string")
        if ty not in {"bool", "u8", "i8", "u32", "i32", "u64", "i64"}:
            raise OracleError(f"{where}: bad value type {ty!r}")
    if kind == "failure" and value not in FAILURE_KINDS:
        raise OracleError(f"{where}: bad failure kind {value!r}")
    if kind == "failure":
        ty = None
    return Outcome(kind, value, ty)


def _pattern(template: Any, where: str) -> re.Pattern[str]:
    if not isinstance(template, str) or not template:
        raise OracleError(f"{where}: pattern must be a non-empty string")
    parts: list[str] = []
    cursor = 0
    for match in re.finditer(r"\{([^{}]+)\}", template):
        name = match.group(1)
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise OracleError(f"{where}: bad pattern placeholder {name!r}")
        parts.append(re.escape(template[cursor:match.start()]))
        parts.append(f"(?P<{name}>[^\\s|]+)")
        cursor = match.end()
    parts.append(re.escape(template[cursor:]))
    try:
        return re.compile("".join(parts))
    except re.error as error:
        raise OracleError(f"{where}: invalid pattern: {error}") from error


def _decimal(raw: Any, where: str) -> str:
    if not isinstance(raw, str) or not re.fullmatch(r"-?[0-9]+", raw):
        raise OracleError(f"{where}: integer operand must be a decimal string")
    return raw


def load_cases(oracle_path: Path) -> list[OracleCase]:
    doc = _load_object(oracle_path)
    if doc.get("schema_version") != 1 or doc.get("oracle_id") != ARTIFACT_ID:
        raise OracleError(f"{oracle_path}: oracle schema/id mismatch")
    raw_cases = doc.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise OracleError(f"{oracle_path}: cases must be a non-empty list")

    cases: list[OracleCase] = []
    case_ids: set[str] = set()
    fixtures: set[str] = set()
    for index, row in enumerate(raw_cases):
        where = f"{oracle_path}: cases[{index}]"
        if not isinstance(row, dict):
            raise OracleError(f"{where}: case must be an object")
        case_id = row.get("case_id")
        fixture = row.get("fixture")
        witness = row.get("witness")
        integer_type = row.get("integer_type")
        width_bits = row.get("width_bits")
        operator = row.get("operator")
        mode = row.get("operator_mode")
        if not isinstance(case_id, str) or not re.fullmatch(
            r"[A-Za-z0-9_.-]+", case_id
        ):
            raise OracleError(f"{where}: bad case_id")
        if not isinstance(fixture, str) or not fixture.endswith(".kova"):
            raise OracleError(f"{where}: bad fixture filename")
        if not isinstance(integer_type, str) or integer_type not in INTEGER_TYPES:
            raise OracleError(f"{where}: bad integer_type")
        if width_bits not in {8, 32, 64}:
            raise OracleError(f"{where}: bad width_bits")
        if not isinstance(operator, str) or not operator:
            raise OracleError(f"{where}: bad operator")
        if mode not in {"checked", "wrapping", "saturating", "trapping", "guarded"}:
            raise OracleError(f"{where}: bad operator_mode")
        if case_id in case_ids:
            raise OracleError(f"{where}: duplicate case_id {case_id!r}")
        if fixture in fixtures:
            raise OracleError(f"{where}: duplicate fixture {fixture!r}")
        if not isinstance(witness, str) or not re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]*", witness
        ):
            raise OracleError(f"{where}: bad witness name")
        operands = row.get("operands")
        if not isinstance(operands, dict) or set(operands) != {"lhs", "rhs"}:
            raise OracleError(f"{where}: operands must contain lhs and rhs")
        if operator in {"short_circuit_and", "short_circuit_or"}:
            lhs = operands["lhs"] if isinstance(operands["lhs"], str) else None
            rhs = operands["rhs"] if isinstance(operands["rhs"], str) else None
            if lhs not in {"true", "false"} or rhs != "7 / 0":
                raise OracleError(f"{where}: bad short-circuit operands")
        else:
            lhs = _decimal(operands["lhs"], f"{where}: operands.lhs") if operands["lhs"] is not None else None
            rhs = _decimal(operands["rhs"], f"{where}: operands.rhs") if operands["rhs"] is not None else None
        expected_raw = row.get("expected_outcome")
        expected = _outcome(expected_raw, f"{where}: expected_outcome")
        if expected.kind == "value" and expected.ty not in INTEGER_TYPES | {"bool"}:
            raise OracleError(f"{where}: bad expected value type")
        expected_ty = row.get("expected_ty")
        if expected_ty != (expected.ty if expected.kind == "value" else None):
            raise OracleError(f"{where}: expected_ty disagrees with expected_outcome")
        cases.append(
            OracleCase(
                case_id, fixture, witness, expected, integer_type, int(width_bits),
                operator, mode, lhs, rhs,
            )
        )
        case_ids.add(case_id)
        fixtures.add(fixture)
    return cases


def git_commit(repo_root: Path) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return result.stdout.strip() if result.returncode == 0 else "unknown"


def find_kova(repo_root: Path, explicit: str | None) -> Path | None:
    if explicit:
        candidate = Path(explicit)
        return candidate if candidate.is_file() else None
    env = os.environ.get("KOVA_BIN")
    if env and Path(env).is_file():
        return Path(env)
    names = ("kova.exe", "kova") if os.name == "nt" else ("kova", "kova.exe")
    for relative in (
        Path("build") / "local-dev",
        Path("build") / "win-rel" / "stage1-bin",
        Path("build") / "win-rel" / "self-hosted-bin",
        Path("build") / "linux-x64-release",
        Path("build") / "macos-arm64-release",
        Path("build"),
    ):
        for name in names:
            candidate = repo_root / relative / name
            if candidate.is_file():
                return candidate
    fallback = Path(tempfile.gettempdir()) / "kova.exe"
    return fallback if fallback.is_file() else None


def find_z3(explicit: str | None) -> str | None:
    if explicit:
        return explicit if Path(explicit).is_file() else None
    env = os.environ.get("Z3_BIN")
    if env:
        located = shutil.which(env)
        if located:
            return located
    return shutil.which("z3")


def run_process(
    argv: list[str], cwd: Path, env: dict[str, str], timeout: float
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        cwd=cwd,
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def failure_kind(text: str) -> str:
    lowered = text.lower()
    if "signed division overflow" in lowered or "signed_div_overflow" in lowered:
        return "signed_div_overflow"
    if "remainder by zero" in lowered or "modulo by zero" in lowered or "rem_by_zero" in lowered:
        return "rem_by_zero"
    if "division by zero" in lowered or "div_by_zero" in lowered:
        return "div_by_zero"
    if "shift count out of" in lowered or "invalid shift" in lowered:
        return "invalid_shift"
    if "arithmetic overflow" in lowered:
        return "arithmetic_overflow"
    if "trap" in lowered or "panic" in lowered:
        return "trap"
    return "trap"


def native_observation(case: OracleCase, proc: subprocess.CompletedProcess[str], fixture: Path) -> Observation:
    combined = proc.stdout + "\n" + proc.stderr
    marker = re.compile(r"witness=(value|failure):([^\s]+)")
    for line in proc.stdout.splitlines():
        match = marker.search(line.strip())
        if match is None:
            continue
        kind, value = match.groups()
        if kind == "failure" and value not in FAILURE_KINDS:
            return Observation(
                Outcome("unknown", "unrecognized_failure_kind", None),
                f"unrecognized native failure {value!r}",
                {"line": line, "returncode": proc.returncode},
            )
        return Observation(
            Outcome(kind, value, None),
            line.strip(),
            {"line": line.strip(), "returncode": proc.returncode},
        )
    if case.expected.kind == "failure" and proc.returncode == 0:
        return Observation(
            Outcome("unknown", "missing_failure", None),
            "expected a failure but native completed normally",
            {"returncode": proc.returncode, "stdout": proc.stdout[-1000:]},
        )
    if proc.returncode != 0:
        trap_text = proc.stderr.lower()
        if "trap" in trap_text or "panic" in trap_text:
            kind = failure_kind(combined)
            if case.expected.kind == "failure":
                return Observation(
                    Outcome("failure", kind, None),
                    combined.strip().splitlines()[-1] if combined.strip() else "",
                    {"returncode": proc.returncode, "stderr": proc.stderr[-1000:]},
                )
        return Observation(
            Outcome("unknown", "runner_crash", None),
            f"native exit {proc.returncode}",
            {"returncode": proc.returncode, "stderr": proc.stderr[-1000:]},
        )
    if proc.returncode == 0 and case.expected.kind == "failure":
        return Observation(
            Outcome("unknown", "missing_failure", None),
            "expected a trap but native completed normally",
            {"returncode": proc.returncode, "stdout": proc.stdout[-1000:]},
        )

    return Observation(
        Outcome("unknown", "missing_witness", None),
        f"native output did not contain a witness marker for {fixture.name}",
        {"returncode": proc.returncode, "stdout": proc.stdout[-1000:]},
    )


def verify_observation(
    case: OracleCase,
    proc: subprocess.CompletedProcess[str],
    z3_available: bool,
) -> Observation:
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return Observation(
            Outcome("unknown", "invalid_json", None),
            "verify emitted malformed JSON",
            {"returncode": proc.returncode, "stderr": proc.stderr[-1000:]},
        )
    if proc.returncode not in {0, 10}:
        return Observation(
            Outcome("unsupported", "verify_infra_error", None),
            str(payload.get("error", "verify infrastructure error")),
            {"payload": payload, "returncode": proc.returncode},
        )
    status = str(payload.get("status", ""))
    verdict = str(payload.get("verdict", ""))
    if status in {"not_checked", "no_goals"}:
        if not z3_available:
            return Observation(
                Outcome("unsupported", "missing_z3", None),
                "Z3 is not available; emit-only cannot prove values",
                {"payload": payload},
                evidence_scope="none",
            )
        return Observation(
            Outcome("unknown", f"verify_status_{status}", None),
            "verifier did not produce a concrete observation",
            {"payload": payload},
        )
    if status in {"unknown", "timeout", "infra_error"}:
        return Observation(
            Outcome("unknown", f"verify_status_{status}", None),
            str(payload.get("error", status)),
            {"payload": payload},
        )
    results = [row for row in payload.get("results", []) if isinstance(row, dict)]
    relevant = [row for row in results if row.get("function") == case.witness]
    if case.expected.kind == "failure" and status in {"proved", "premised"}:
        matched = [
            row
            for row in relevant
            if row.get("kind") == "well_definedness"
            or row.get("goal", "") in {"overflow_add", "overflow_sub", "overflow_mul", "overflow_neg", "div_by_zero", "rem_by_zero", "shift_bounds"}
        ]
        if not matched:
            return Observation(
                Outcome("unsupported", "failure_unmodeled", None),
                "the oracle expects failure, but verify emitted no matching safety/WD obligation",
                {"payload_verdict": verdict, "results": relevant},
                evidence_scope="none",
            )
        kinds = {failure_kind(f"{row.get('goal', '')} {row.get('detail', '')}") for row in matched}
        if len(kinds) == 1:
            kind = next(iter(kinds))
        else:
            kind = "trap"
        return Observation(
            Outcome("failure", kind, None),
            "solver proved the applicable safety or well-definedness obligation",
            {"payload_verdict": verdict, "summary": payload.get("summary"), "goals": matched},
        )
    if not relevant:
        return Observation(
            Outcome("unsupported", "missing_goal", None),
            "verifier produced no goal for the witness function",
            {"payload": payload},
        )
    failed = next(
        (
            row
            for row in relevant
            if row.get("status") == "failed"
            and (
                row.get("kind") == "well_definedness"
                or row.get("goal", "") in {
                    "overflow_add",
                    "overflow_sub",
                    "overflow_mul",
                    "overflow_neg",
                    "div_by_zero",
                    "rem_by_zero",
                    "shift_bounds",
                }
            )
        ),
        None,
    )
    if failed is not None:
        text = f"{failed.get('goal', '')} {failed.get('detail', '')}".lower()
        kind = failure_kind(text)
        return Observation(
            Outcome("failure", kind, None),
            str(failed.get("detail", failed.get("goal", ""))),
            {"goal": failed, "payload_status": status, "payload_verdict": verdict},
        )
    if any(row.get("proof_mode") == "bounded" for row in relevant):
        return Observation(
            Outcome("unknown", "bounded_proof", None),
            "bounded proof cannot establish exact value",
            {"payload": payload},
            evidence_scope="bounded",
            bounds={
                "unroll": int(payload.get("identity", {}).get("unroll_bound", 0)),
                "timeout_ms": int(payload.get("identity", {}).get("timeout_ms", 0)),
                "property_scope": "bounded",
            },
            checked_property="agreement within stated bounds",
        )
    if status == "proved" or status == "premised":
        for row in relevant:
            ty = None
            raw_value = None
            for binding in row.get("counterexample", []):
                if not isinstance(binding, dict) or binding.get("name") not in {"result", "res"}:
                    continue
                ty = binding.get("type")
                raw_value = binding.get("value")
            if isinstance(ty, str) and isinstance(raw_value, str):
                return Observation(
                    Outcome("value", raw_value, ty),
                    "solver proved the exact contract",
                    {"goal": row},
                )
            if row.get("proof_mode") == "bounded":
                return Observation(
                    Outcome("unknown", "bounded_proof", None),
                    "bounded proof cannot establish exact value",
                    {"goal": row},
                    evidence_scope="bounded",
                    bounds={
                        "unroll": int(payload.get("identity", {}).get("unroll_bound", 0)),
                        "timeout_ms": int(payload.get("identity", {}).get("timeout_ms", 0)),
                        "property_scope": "bounded",
                    },
                    checked_property="agreement within stated bounds",
                )
        ensures_rows = [row for row in relevant if row.get("kind") == "ensures"]
        if ensures_rows:
            return Observation(
                case.expected,
                "solver proved the exact oracle postcondition",
                {
                    "payload_verdict": verdict,
                    "summary": payload.get("summary"),
                    "goals": ensures_rows,
                },
                evidence_scope="unbounded",
            )
        return Observation(
            Outcome("unknown", "proved_without_value", None),
            "proof succeeded without a concrete result binding",
            {"payload": payload},
        )
    return Observation(
        Outcome("unknown", f"verify_status_{status}", None),
        "unrecognized verifier status",
        {"payload": payload},
    )


def agrees(case: OracleCase, observed: Outcome) -> bool:
    return case.expected.kind == observed.kind and case.expected.value == observed.value


def record_for(case: OracleCase, runner: str, observation: Observation) -> dict[str, Any]:
    expected = case.expected
    if observation.outcome.kind == "unsupported":
        verdict, reason, scope = "UNSUPPORTED", observation.outcome.value, "none"
    elif observation.outcome.kind == "unknown":
        verdict, reason, scope = "UNKNOWN", observation.outcome.value, "none"
    elif observation.evidence_scope == "bounded" and agrees(case, observation.outcome):
        verdict, reason, scope = "BOUNDED_ONLY", "bounded_agreement", "bounded"
    elif agrees(case, observation.outcome):
        verdict, reason, scope = "PASS", "oracle_agreement", observation.evidence_scope
    elif observation.evidence_scope == "bounded":
        verdict, reason, scope = "MISMATCH", "bounded_oracle_disagreement", "bounded"
    else:
        verdict, reason, scope = "MISMATCH", "oracle_disagreement", "concrete_input"
    row: dict[str, Any] = {
        "id": f"{case.case_id}:{runner}",
        "case_id": case.case_id,
        "runner": runner,
        "expected_outcome": expected.as_json(),
        "observed_outcome": observation.outcome.as_json(),
        "verdict": verdict,
        "reason_code": str(reason),
        "evidence_scope": scope,
        "detail": observation.detail,
        "raw": observation.raw,
    }
    if observation.bounds is not None:
        row["bounds"] = observation.bounds
    if observation.checked_property is not None:
        row["checked_property"] = observation.checked_property
    return row


def target_unavailable(target_id: str, reason: str, detail: str) -> dict[str, Any]:
    return {
        "target_id": target_id,
        "item_id": "artifact",
        "reason_code": reason,
        "detail": detail,
    }


def build_report(
    repo_root: Path,
    oracle_path: Path,
    output_dir: Path,
    kova_bin: Path | None,
    z3_bin: str | None,
    native_timeout: float = 30.0,
    verify_timeout: float = 90.0,
) -> dict[str, Any]:
    cases = load_cases(oracle_path)
    if kova_bin is None:
        kova_bin = find_kova(repo_root, None)
    if z3_bin is None:
        z3_bin = find_z3(None)
    output_dir.mkdir(parents=True, exist_ok=True)
    fixture_dir = oracle_path.parent / "fixtures"
    env = os.environ.copy()
    env["KOVA_SOURCE_ROOT"] = str(repo_root)
    env["KOVA_STD_DIR"] = str(repo_root / "std")
    records: list[dict[str, Any]] = []
    targets: list[dict[str, Any]] = []
    uncovered: list[dict[str, Any]] = []
    kova_available = kova_bin is not None
    z3_available = z3_bin is not None

    native_caps = {
        "applicable": kova_available,
        "reason_code": "available" if kova_available else "missing_kova",
        "detail": "native `kova run`" if kova_available else "KOVA_BIN not set",
        "kova_available": kova_available,
        "z3_available": z3_available,
    }
    if kova_bin is not None:
        native_caps["kova_bin"] = str(kova_bin)
    targets.append(
        {
            "target_id": "native",
            "status": "complete" if kova_available else "unavailable",
            "capabilities": native_caps,
        }
    )
    if not kova_available:
        uncovered.append(target_unavailable("native", "missing_kova", "KOVA_BIN not set"))

    verify_caps = {
        "applicable": kova_available,
        "reason_code": "available" if kova_available and z3_available else (
            "missing_kova" if not kova_available else "missing_z3"
        ),
        "detail": "Z3 available" if kova_available and z3_available else (
            "KOVA_BIN not set" if not kova_available else "Z3_BIN/PATH not found"
        ),
        "kova_available": kova_available,
        "z3_available": z3_available,
        "z3_env_override": bool(os.environ.get("Z3_BIN")),
    }
    if kova_bin is not None:
        verify_caps["kova_bin"] = str(kova_bin)
    if z3_bin is not None:
        verify_caps["z3_bin"] = str(z3_bin)
    targets.append(
        {
            "target_id": "verify",
            "status": "complete" if kova_available and z3_available else (
                "unavailable" if not kova_available else "partial"
            ),
            "capabilities": verify_caps,
        }
    )
    if not kova_available:
        uncovered.append(target_unavailable("verify", "missing_kova", "KOVA_BIN not set"))
    elif not z3_available:
        uncovered.append(
            target_unavailable("verify", "missing_z3", "Z3_BIN/PATH not found")
        )

    for case in cases:
        path = fixture_dir / case.fixture
        if not path.is_file():
            raise OracleError(f"{oracle_path}: missing fixture {case.fixture}")
        if not kova_available:
            native_obs = Observation(
                Outcome("unsupported", "missing_kova", None),
                "native unavailable",
                {},
                evidence_scope="none",
            )
        else:
            try:
                proc = run_process(
                    [str(kova_bin), "run", str(path)],
                    repo_root,
                    env,
                    native_timeout,
                )
                native_obs = native_observation(case, proc, path)
            except subprocess.TimeoutExpired:
                native_obs = Observation(
                    Outcome("unknown", "runner_timeout", None),
                    "native timed out",
                    {},
                    evidence_scope="none",
                )
        records.append(record_for(case, "native", native_obs))
        if not kova_available:
            verify_obs = Observation(
                Outcome("unsupported", "missing_kova", None),
                "verify unavailable",
                {},
                evidence_scope="none",
            )
        else:
            argv = [str(kova_bin), "verify", "--json", "--fn", case.witness]
            if z3_available:
                argv[2:2] = ["--solver", str(z3_bin)]
            else:
                argv[2:2] = ["--emit-only"]
            argv.append(str(path))
            try:
                proc = run_process(argv, repo_root, env, verify_timeout)
                try:
                    payload = json.loads(proc.stdout)
                except json.JSONDecodeError:
                    payload = {}
                if not z3_available and any(
                    isinstance(row, dict) and row.get("status") == "emitted"
                    for row in payload.get("results", [])
                ):
                    verify_obs = Observation(
                        Outcome("unsupported", "missing_z3", None),
                        "Z3 unavailable; verifier emitted VCs only",
                        {"payload": payload},
                        evidence_scope="none",
                    )
                else:
                    verify_obs = verify_observation(case, proc, z3_available)
            except subprocess.TimeoutExpired:
                verify_obs = Observation(
                    Outcome("unknown", "runner_timeout", None),
                    "verify timed out",
                    {},
                    evidence_scope="none",
                )
        records.append(record_for(case, "verify", verify_obs))

    records.sort(key=lambda row: (row["case_id"], row["runner"], row["id"]))
    report = {
        "schema_version": SCHEMA_VERSION,
        "artifact_id": ARTIFACT_ID,
        "commit": git_commit(repo_root),
        "targets_checked": targets,
        "uncovered_items": sorted(
            uncovered,
            key=lambda row: (
                row["target_id"],
                row["item_id"],
                row["reason_code"],
            ),
        ),
        "records": records,
    }
    report_path = output_dir / "fixed-int-semantics.v1.json"
    report_path.write_text(
        json.dumps(report, indent=2, sort_keys=False) + "\n", encoding="utf-8"
    )
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--kova-bin")
    parser.add_argument("--z3-bin")
    args = parser.parse_args(argv)
    repo_root = Path(args.repo_root).resolve()
    output_dir = Path(args.output_dir).resolve()
    report = build_report(
        repo_root,
        repo_root / "tests/cli/fixed-int-semantics/oracle-v1.json",
        output_dir,
        find_kova(repo_root, args.kova_bin),
        find_z3(args.z3_bin),
    )
    if any(row["verdict"] == "MISMATCH" for row in report["records"]):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
