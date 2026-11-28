#!/usr/bin/env python3
"""Command-line entry point for RFC-0012 verification conditions.

Usage:
    python3 -m scripts.obs_hunt.solver_runner --vc INPUT --out DIR
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

try:
    from .vc_backends import (
        INPUT_ERROR_KINDS,
        VCValidationError,
        aggregate_exit_code,
        check_vc,
        discover_tools,
        loads_json_strict,
        make_result,
        validation_error_result,
    )
    from .proof_artifacts import (
        ContractValidationError,
        validate_result_evidence,
        validate_result_v1,
    )
except ImportError:  # pragma: no cover - direct script execution
    from vc_backends import (  # type: ignore
        INPUT_ERROR_KINDS,
        VCValidationError,
        aggregate_exit_code,
        check_vc,
        discover_tools,
        loads_json_strict,
        make_result,
        validation_error_result,
    )
    from proof_artifacts import (  # type: ignore
        ContractValidationError,
        validate_result_evidence,
        validate_result_v1,
    )


_INPUT_LIST_SUFFIXES = frozenset({".list", ".txt"})
_JSONL_SUFFIXES = frozenset({".jsonl", ".ndjson"})
_DIRECTORY_SUFFIXES = frozenset(
    {".json", ".jsonl", ".ndjson", ".list", ".txt"}
)


@dataclass(frozen=True)
class VCInput:
    raw: Any
    source: str
    fallback_id: str
    error: VCValidationError | None = None


class CLIUsageError(ValueError):
    pass


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise CLIUsageError(message)


def _safe_name(value: str, fallback: str = "vc") -> str:
    sanitized = re.sub(r"[^A-Za-z0-9_.-]+", "_", value).strip("._")
    return sanitized[:96] or fallback


def _nonempty_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()]


def _looks_like_jsonl(text: str) -> bool:
    lines = _nonempty_lines(text)
    return len(lines) > 1 and all(
        line.lstrip().startswith(("{", "[")) for line in lines
    )


class _InputCollector:
    def __init__(self) -> None:
        self.records: list[VCInput] = []
        self.visited: set[Path] = set()

    def collect(self, specs: Sequence[str]) -> list[VCInput]:
        cwd = Path.cwd()
        for spec in specs:
            self._collect_spec(spec, cwd)
        return self.records

    def _append_error(
        self,
        source: str,
        fallback_id: str,
        error: VCValidationError,
    ) -> None:
        self.records.append(
            VCInput(
                raw=None,
                source=source,
                fallback_id=fallback_id,
                error=error,
            )
        )

    def _collect_spec(self, spec: str, base_dir: Path) -> None:
        if spec == "-":
            text = sys.stdin.read()
            self._collect_text(
                text,
                source="<stdin>",
                fallback_id="stdin",
                base_dir=Path.cwd(),
                suffix="",
            )
            return

        path = Path(spec)
        if not path.is_absolute():
            path = base_dir / path
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path.absolute()

        if resolved in self.visited:
            return
        self.visited.add(resolved)

        if path.is_dir():
            children = sorted(
                child
                for child in path.iterdir()
                if child.is_file() and child.suffix.lower() in _DIRECTORY_SUFFIXES
            )
            if not children:
                self._append_error(
                    str(path),
                    path.name or "<batch>",
                    VCValidationError(
                        "directory contains no VC input files", "$"
                    ),
                )
                return
            for child in children:
                self._collect_spec(str(child), base_dir)
            return

        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            self._append_error(
                str(path),
                path.stem or "vc",
                VCValidationError(f"cannot read input: {exc}", "$"),
            )
            return

        self._collect_text(
            text,
            source=str(path),
            fallback_id=path.stem or "vc",
            base_dir=path.parent,
            suffix=path.suffix.lower(),
        )

    def _collect_text(
        self,
        text: str,
        *,
        source: str,
        fallback_id: str,
        base_dir: Path,
        suffix: str,
    ) -> None:
        try:
            document = loads_json_strict(text)
        except VCValidationError as exc:
            if suffix in _JSONL_SUFFIXES or _looks_like_jsonl(text):
                self._collect_jsonl(
                    text,
                    source=source,
                    fallback_id=fallback_id,
                )
                return
            if suffix in _INPUT_LIST_SUFFIXES:
                self._collect_path_list(
                    _nonempty_lines(text),
                    source=source,
                    fallback_id=fallback_id,
                    base_dir=base_dir,
                )
                return
            self._append_error(source, fallback_id, exc)
            return

        self._collect_document(
            document,
            source=source,
            fallback_id=fallback_id,
            base_dir=base_dir,
        )

    def _collect_document(
        self,
        document: Any,
        *,
        source: str,
        fallback_id: str,
        base_dir: Path,
    ) -> None:
        if isinstance(document, list):
            if not document:
                self._append_error(
                    source,
                    fallback_id,
                    VCValidationError("batch contained no VCs", "$"),
                )
                return
            if all(isinstance(item, str) for item in document):
                self._collect_path_list(
                    document,
                    source=source,
                    fallback_id=fallback_id,
                    base_dir=base_dir,
                )
                return
            for index, item in enumerate(document):
                child_source = f"{source}[{index}]"
                child_fallback = f"{fallback_id}[{index}]"
                if isinstance(item, Mapping):
                    self.records.append(
                        VCInput(
                            raw=item,
                            source=child_source,
                            fallback_id=child_fallback,
                        )
                    )
                else:
                    self._append_error(
                        child_source,
                        child_fallback,
                        VCValidationError(
                            "batch entry must be a VC JSON object", "$"
                        ),
                    )
            return

        if isinstance(document, Mapping):
            self.records.append(
                VCInput(
                    raw=document,
                    source=source,
                    fallback_id=fallback_id,
                )
            )
            return

        self._append_error(
            source,
            fallback_id,
            VCValidationError(
                "input must be a VC object, a VC array, or a list of files",
                "$",
            ),
        )

    def _collect_jsonl(
        self,
        text: str,
        *,
        source: str,
        fallback_id: str,
    ) -> None:
        for line_number, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            child_source = f"{source}:{line_number}"
            child_fallback = f"{fallback_id}:{line_number}"
            try:
                item = loads_json_strict(line)
            except VCValidationError as exc:
                self._append_error(child_source, child_fallback, exc)
                continue
            if isinstance(item, Mapping):
                self.records.append(
                    VCInput(
                        raw=item,
                        source=child_source,
                        fallback_id=child_fallback,
                    )
                )
            else:
                self._append_error(
                    child_source,
                    child_fallback,
                    VCValidationError(
                        "JSONL entry must be a VC JSON object", "$"
                    ),
                )

    def _collect_path_list(
        self,
        paths: Sequence[str],
        *,
        source: str,
        fallback_id: str,
        base_dir: Path,
    ) -> None:
        if not paths:
            self._append_error(
                source,
                fallback_id,
                VCValidationError("file list contained no paths", "$"),
            )
            return
        for path in paths:
            if not isinstance(path, str) or not path:
                self._append_error(
                    source,
                    fallback_id,
                    VCValidationError("file list entry must be a string", "$"),
                )
                continue
            self._collect_spec(path, base_dir)


def collect_vc_inputs(specs: Sequence[str]) -> list[VCInput]:
    return _InputCollector().collect(specs)


def _run_cvc5_check(
    query_path: Path,
    cvc5_path: str,
    timeout: float,
) -> dict[str, Any]:
    try:
        completed = subprocess.run(
            [cvc5_path, "--lang=smt2", str(query_path)],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "reason": "cvc5 timed out"}
    except Exception as exc:
        return {"status": "error", "reason": f"failed to run cvc5: {exc}"}

    stdout = completed.stdout or ""
    stderr = completed.stderr or ""
    combined = stdout + "\n" + stderr
    if "(error" in combined:
        return {"status": "error", "reason": "cvc5 emitted an SMT error"}
    if completed.returncode != 0:
        return {
            "status": "error",
            "reason": f"cvc5 exited with status {completed.returncode}",
        }
    if stderr.strip():
        return {
            "status": "error",
            "reason": "cvc5 wrote unrecognized data to stderr",
        }
    lines = [
        line.strip()
        for line in stdout.splitlines()
        if line.strip() and not line.lstrip().startswith(";")
    ]
    if len(lines) != 1 or lines[0] not in {"sat", "unsat", "unknown"}:
        return {
            "status": "error",
            "reason": "cvc5 emitted no unique sat/unsat result",
        }
    return {"status": lines[0], "reason": f"cvc5 returned {lines[0]}"}


def _apply_cvc5_differential(
    result: dict[str, Any],
    *,
    out_root: Path,
    tools: Mapping[str, Mapping[str, Any]],
    timeout: float,
    requested: bool,
) -> dict[str, Any]:
    if not requested:
        return result

    cvc5 = tools["cvc5"]
    evidence = result.setdefault("evidence", {})
    differential: dict[str, Any] = {
        "backend": "cvc5",
        "requested": True,
        "available": bool(cvc5.get("available")),
        "solver": dict(cvc5),
        "why3": {
            "available": bool(tools["why3"].get("available")),
            "solver": dict(tools["why3"]),
        },
        "checks": [],
    }
    evidence["differential"] = differential
    if not cvc5.get("available"):
        status = str(result.get("status"))
        error_kind = evidence.get("kind")
        if status == "error" and error_kind in {"validation", "configuration"}:
            differential["reason"] = (
                "differential not attempted for invalid input"
            )
            return result
        if status in {"error", "unknown"}:
            differential["reason"] = "required cvc5 prover is unavailable"
            return result
        return make_result(
            str(result["vc_id"]),
            str(result["scope"]),
            "unknown",
            (
                "differential proof was requested but cvc5 is unavailable: "
                f"{cvc5.get('error') or cvc5.get('path') or 'not found'}"
            ),
            evidence,
        )

    queries = evidence.get("queries", {})
    for phase in ("feasibility", "refutation"):
        phase_data = evidence.get(phase)
        if not isinstance(phase_data, Mapping):
            continue
        query_record = queries.get(phase)
        if not isinstance(query_record, Mapping):
            continue
        query_path = out_root / str(query_record["path"])
        other = _run_cvc5_check(
            query_path, str(cvc5["path"]), timeout
        )
        expected = phase_data.get("status")
        differential["checks"].append(
            {
                "phase": phase,
                "z3": expected,
                "cvc5": other["status"],
                "reason": other["reason"],
            }
        )
        if other["status"] != expected:
            return make_result(
                str(result["vc_id"]),
                str(result["scope"]),
                "error",
                (
                    f"backend disagreement in {phase}: "
                    f"z3={expected!r}, cvc5={other['status']!r}"
                ),
                evidence,
            )
    if not differential["checks"] and result.get("status") in {
        "proved",
        "countermodel",
        "witness",
        "no_witness_within_bound",
        "infeasible",
    }:
        return make_result(
            str(result["vc_id"]),
            str(result["scope"]),
            "unknown",
            "differential proof was requested but no cross-check was possible",
            evidence,
        )
    return result


def _refresh_final_artifacts(
    result: Mapping[str, Any],
    out_root: Path,
) -> None:
    evidence = result.get("evidence")
    if not isinstance(evidence, Mapping):
        return

    result_rel = evidence.get("result")
    if isinstance(result_rel, str):
        result_path = out_root / result_rel
        result_path.write_text(
            json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )

    manifest_rel = evidence.get("manifest")
    if isinstance(manifest_rel, str):
        manifest_path = out_root / manifest_rel
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        manifest["status"] = result.get("status")
        manifest["reason"] = result.get("reason")
        manifest["source"] = evidence.get("source")
        manifest["why3"] = evidence.get("why3", manifest.get("why3"))
        if "differential" in evidence:
            manifest["differential"] = evidence["differential"]
        manifest_path.write_text(
            json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )


def _validated_result_or_error(
    result: Mapping[str, Any],
    item: VCInput,
) -> dict[str, Any]:
    evidence = result.get("evidence")
    try:
        validate_result_v1(result)
        is_input_error = (
            result.get("status") == "error"
            and isinstance(evidence, Mapping)
            and evidence.get("kind") in INPUT_ERROR_KINDS
        )
        if (
            item.error is None
            and not is_input_error
            and isinstance(item.raw, Mapping)
        ):
            validate_result_evidence(result, item.raw)
    except (ContractValidationError, TypeError) as exc:
        scope = result.get("scope")
        if scope not in ("program", "trace"):
            scope = "program"
        vc_id = result.get("vc_id")
        if not isinstance(vc_id, str) or not vc_id:
            vc_id = item.fallback_id
        replacement_evidence = {
            "kind": "internal",
            "source": item.source,
            "errors": [{"path": "ResultV1", "message": str(exc)}],
        }
        if isinstance(evidence, Mapping):
            for field in ("result", "manifest", "vc"):
                path = evidence.get(field)
                if isinstance(path, str):
                    replacement_evidence[field] = path
        return make_result(
            vc_id,
            scope,
            "error",
            f"result contract validation failed: {exc}",
            replacement_evidence,
        )
    return dict(result)


def _result_for_input(
    item: VCInput,
    *,
    out_root: Path,
    tools: Mapping[str, Mapping[str, Any]],
    timeout: float,
    requested_differential: bool,
) -> dict[str, Any]:
    if item.error is not None:
        result = validation_error_result(
            item.raw,
            item.error,
            fallback_vc_id=item.fallback_id,
        )
    else:
        result = check_vc(
            item.raw,
            out_root,
            timeout=timeout,
            tools=tools,
            fallback_vc_id=item.fallback_id,
        )
    evidence = result.setdefault("evidence", {})
    evidence["source"] = item.source
    if isinstance(evidence.get("why3"), Mapping):
        why3_info = tools["why3"]
        evidence["why3"] = {
            **dict(evidence["why3"]),
            "available": bool(why3_info.get("available")),
            "solver": dict(why3_info),
        }
    final_result = _apply_cvc5_differential(
        result,
        out_root=out_root,
        tools=tools,
        timeout=timeout,
        requested=requested_differential,
    )
    validated = _validated_result_or_error(final_result, item)
    _refresh_final_artifacts(validated, out_root)
    return validated


def _write_outputs(
    out_root: Path,
    items: Sequence[VCInput],
    results: Sequence[Mapping[str, Any]],
    tools: Mapping[str, Mapping[str, Any]],
) -> int:
    records_dir = out_root / "records"
    records_dir.mkdir(parents=True, exist_ok=True)
    result_files: list[dict[str, Any]] = []

    for index, result in enumerate(results):
        filename = (
            f"{index:04d}-"
            f"{_safe_name(str(result.get('vc_id', 'vc')))}.result.json"
        )
        path = records_dir / filename
        path.write_text(
            json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )
        result_files.append(
            {
                "path": path.relative_to(out_root).as_posix(),
                "vc_id": result.get("vc_id"),
                "scope": result.get("scope"),
                "status": result.get("status"),
                "source": (
                    items[index].source if index < len(items) else None
                ),
            }
        )

    exit_code = aggregate_exit_code(results)
    results_path = out_root / "results.json"
    results_path.write_text(
        json.dumps(list(results), indent=2, sort_keys=True, ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )
    if len(results) == 1:
        (out_root / "result.json").write_text(
            json.dumps(
                results[0], indent=2, sort_keys=True, ensure_ascii=False
            )
            + "\n",
            encoding="utf-8",
        )

    manifest = {
        "version": 1,
        "entrypoint": "python3 -m scripts.obs_hunt.solver_runner",
        "vc_count": len(results),
        "exit_code": exit_code,
        "results": result_files,
        "tools": {
            name: dict(info) for name, info in tools.items()
        },
    }
    (out_root / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )
    return exit_code


def _build_parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(
        prog="python3 -m scripts.obs_hunt.solver_runner",
        description="Type-check RFC-0012 VCs and check them with direct Z3.",
    )
    parser.add_argument(
        "--vc",
        action="append",
        nargs="+",
        required=True,
        metavar="INPUT",
        help=(
            "VC JSON object/array, JSONL file, path list, directory, or '-' "
            "for stdin; repeat --vc for multiple inputs"
        ),
    )
    parser.add_argument(
        "--out",
        required=True,
        metavar="DIR",
        help="directory for queries, transcripts, results, and manifest",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        metavar="SECONDS",
        help="per-solver invocation timeout (default: 10)",
    )
    parser.add_argument(
        "--z3",
        default=None,
        metavar="PATH",
        help="Z3 CLI path (default: RFC12_Z3 or /opt/homebrew/bin/z3)",
    )
    differential = parser.add_mutually_exclusive_group()
    differential.add_argument(
        "--differential",
        dest="differential",
        action="store_true",
        default=None,
        help=(
            "require SMT cross-checks with standalone cvc5 when available "
            "(default: auto-detect)"
        ),
    )
    differential.add_argument(
        "--no-differential",
        dest="differential",
        action="store_false",
        help="disable cvc5 differential checks",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except CLIUsageError as exc:
        parser.print_usage(sys.stderr)
        print(f"{parser.prog}: error: {exc}", file=sys.stderr)
        return 2

    out_root = Path(args.out)
    try:
        out_root.mkdir(parents=True, exist_ok=True)
        if not out_root.is_dir():
            raise OSError(f"{out_root} is not a directory")
        (out_root / "records").mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"solver_runner: cannot create output directory: {exc}", file=sys.stderr)
        return 3
    out_root = out_root.resolve()

    tools = discover_tools(args.z3)
    specs = [item for group in args.vc for item in group]
    try:
        items = collect_vc_inputs(specs)
    except OSError as exc:
        items = [
            VCInput(
                raw=None,
                source=", ".join(specs),
                fallback_id="<input>",
                error=VCValidationError(
                    f"input discovery failed: {exc}", "$"
                ),
            )
        ]
    if not items:
        items = [
            VCInput(
                raw=None,
                source=", ".join(specs),
                fallback_id="<batch>",
                error=VCValidationError("no VC records found", "$"),
            )
        ]

    results: list[dict[str, Any]] = []
    requested_differential = args.differential
    if requested_differential is None:
        requested_differential = bool(tools["cvc5"].get("available"))
    try:
        for item in items:
            results.append(
                _result_for_input(
                    item,
                    out_root=out_root,
                    tools=tools,
                    timeout=args.timeout,
                    requested_differential=requested_differential,
                )
            )
        exit_code = _write_outputs(out_root, items, results, tools)
    except OSError as exc:
        print(f"solver_runner: tool/output failure: {exc}", file=sys.stderr)
        return 3

    payload: Any = results[0] if len(results) == 1 else results
    json.dump(payload, sys.stdout, indent=2, sort_keys=True, ensure_ascii=False)
    sys.stdout.write("\n")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
