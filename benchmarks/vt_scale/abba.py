# verify_cmd: python3 -B -m unittest benchmarks/vt_scale/test_abba.py benchmarks/vt_scale/tests/test_vt_scale.py benchmarks/vt_scale/tests/test_capacity.py && python3 -B scripts/check_cpp_loc_guard.py --enforce --limit 15466 && git diff --check
"""Run paired VT-Next-4 ABBA benchmarks and marginal memory audits."""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import platform
import shlex
import signal
import statistics
import subprocess as sp
import sys
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True
import abba_report
import run as vt_run
import validate as vt_validate

SCHEMA = "vt-perf-abba-v1"
FEATURE_PROVIDERS = {
    "T1": "rt_sched_tpc.c",
    "E1": "rt_sched_policy.c",
    "C1": "rt_sched_sysmon.c",
    "P1": "rt_sched_policy.c",
}
PROBE_CASES = {"M1", "E1", "C1", "P1"}
SOURCES = {
    "S1": "spawn_join",
    "S2": "spawn_join",
    "W1": "work_stealing",
    "M1": "mail_contention",
    "M2": "cross_core",
    "L1": "ping_pong",
    "T1": "shard_compare",
    "E1": "edf",
    "C1": "carrier_blocking",
    "P1": "policy",
}
MINIMUM_COMPLETE_BLOCKS = 10
MARGINAL_WORKERS = 4


@dataclass(frozen=True)
class RevisionSpec:
    name: str
    label: str
    compiler: Path
    std: Path


@dataclass(frozen=True)
class WorkloadSpec:
    id: str
    case: str
    configuration: dict[str, Any]
    provider: str | None


def configuration(
    case: str,
    *,
    size: int,
    workers: int = 4,
    producers: int = 0,
    shards: int = 0,
    mode: str = "ws",
    policy: str = "default",
    requests: int = 1,
    payload_bytes: int = 0,
    channel_capacity: int = 0,
) -> dict[str, Any]:
    return {
        "size": size,
        "workers": workers,
        "producers": producers,
        "shards": shards,
        "mode": mode,
        "policy": policy,
        "requests": requests,
        "payload_bytes": payload_bytes,
        "channel_capacity": channel_capacity,
    }


def workload_id(case: str, cfg: dict[str, Any]) -> str:
    if case in ("S1", "S2"):
        return f"{case}-{cfg['size']}"
    if case == "W1":
        return f"W1-{cfg['workers']}w"
    return case


def workload_spec(case: str, cfg: dict[str, Any]) -> WorkloadSpec:
    return WorkloadSpec(
        id=workload_id(case, cfg),
        case=case,
        configuration=copy.deepcopy(cfg),
        provider=FEATURE_PROVIDERS.get(case),
    )


def matrix_specs(matrix: str) -> list[WorkloadSpec]:
    if matrix == "smoke":
        rows = [
            ("S1", configuration("S1", size=512, workers=4)),
            ("S2", configuration("S2", size=512, workers=4)),
            ("W1", configuration("W1", size=512, workers=1)),
            ("W1", configuration("W1", size=512, workers=2)),
            ("M1", configuration("M1", size=512, workers=1, producers=2)),
            ("M2", configuration("M2", size=512, workers=4, producers=2)),
            (
                "L1",
                configuration(
                    "L1", size=512, workers=1, channel_capacity=1
                ),
            ),
            (
                "T1",
                configuration(
                    "T1", size=512, workers=4, shards=4, mode="tpc"
                ),
            ),
            ("E1", configuration("E1", size=64, workers=1, policy="edf")),
            ("C1", configuration("C1", size=4, workers=1)),
            ("P1", configuration("P1", size=32768, workers=4)),
        ]
    elif matrix == "medium":
        rows = [
            ("S1", configuration("S1", size=100000, workers=4)),
            ("S2", configuration("S2", size=100000, workers=4)),
            ("W1", configuration("W1", size=100000, workers=1)),
            ("W1", configuration("W1", size=100000, workers=2)),
            ("W1", configuration("W1", size=100000, workers=4)),
            (
                "M1",
                configuration("M1", size=100000, workers=1, producers=4),
            ),
            (
                "M2",
                configuration("M2", size=100000, workers=4, producers=4),
            ),
            (
                "L1",
                configuration(
                    "L1", size=100000, workers=1, channel_capacity=1
                ),
            ),
            (
                "T1",
                configuration(
                    "T1",
                    size=100000,
                    workers=4,
                    shards=4,
                    mode="tpc",
                ),
            ),
            (
                "E1",
                configuration("E1", size=100000, workers=1, policy="edf"),
            ),
            ("C1", configuration("C1", size=100, workers=1)),
            ("P1", configuration("P1", size=100000, workers=4)),
        ]
    elif matrix == "full":
        rows = [
            ("S1", configuration("S1", size=100000, workers=4)),
            ("S1", configuration("S1", size=1000000, workers=4)),
            ("S2", configuration("S2", size=100000, workers=4)),
            ("S2", configuration("S2", size=1000000, workers=4)),
            ("W1", configuration("W1", size=100000, workers=1)),
            ("W1", configuration("W1", size=100000, workers=2)),
            ("W1", configuration("W1", size=100000, workers=4)),
            ("W1", configuration("W1", size=100000, workers=8)),
            (
                "M1",
                configuration("M1", size=100000, workers=1, producers=4),
            ),
            (
                "M2",
                configuration("M2", size=100000, workers=4, producers=4),
            ),
            (
                "L1",
                configuration(
                    "L1", size=100000, workers=1, channel_capacity=1
                ),
            ),
            (
                "T1",
                configuration(
                    "T1",
                    size=100000,
                    workers=4,
                    shards=4,
                    mode="tpc",
                ),
            ),
            (
                "E1",
                configuration("E1", size=100000, workers=1, policy="edf"),
            ),
            ("C1", configuration("C1", size=100, workers=1)),
            ("P1", configuration("P1", size=100000, workers=4)),
        ]
    else:
        raise ValueError(f"unknown matrix: {matrix}")
    return [workload_spec(case, cfg) for case, cfg in rows]


def default_blocks(matrix: str) -> int:
    return 10 if matrix == "full" else 2 if matrix == "smoke" else 4


def parse_sizes(text: str) -> list[int]:
    try:
        sizes = [int(item) for item in text.split(",") if item]
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected comma-separated integers") from exc
    if (
        len(sizes) < 2
        or sizes != sorted(set(sizes))
        or sizes[0] < 1
        or sizes[-1] > 1_000_000
    ):
        raise argparse.ArgumentTypeError(
            "expected at least two distinct increasing sizes in 1..1000000"
        )
    return sizes


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    for side in ("baseline", "candidate"):
        parser.add_argument(f"--{side}-compiler", type=Path, required=True)
        parser.add_argument(f"--{side}-std", type=Path, required=True)
        parser.add_argument(f"--{side}-label", required=True)
    parser.add_argument(
        "--matrix", choices=["smoke", "medium", "full"], default="smoke"
    )
    parser.add_argument("--blocks", type=int)
    parser.add_argument("--warmups", type=int, default=2)
    parser.add_argument("--order", choices=["ABBA"], default="ABBA")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument(
        "--marginal-sizes",
        type=parse_sizes,
        default=parse_sizes("10000,50000,100000"),
    )
    parser.add_argument("--marginal-samples", type=int, default=1)
    parser.add_argument("--bootstrap-resamples", type=int, default=5000)
    parser.add_argument("--bootstrap-seed", type=int, default=0xABBA)
    parser.add_argument("--timeout", type=int, default=240)
    return parser


def _digest_text(data: bytes | str) -> str:
    payload = data.encode() if isinstance(data, str) else data
    return hashlib.sha256(payload).hexdigest()


def _git_or_none(path: Path, *args: str) -> str | None:
    try:
        return vt_run.git(path, *args)
    except (OSError, sp.SubprocessError):
        return None


def identify_revision(
    name: str,
    label: str,
    compiler: Path,
    std: Path,
) -> dict[str, Any]:
    compiler = Path(compiler).resolve()
    std = Path(std).resolve()
    if not compiler.is_file():
        raise FileNotFoundError(f"{name} compiler is not a file: {compiler}")
    if not std.is_dir():
        raise FileNotFoundError(f"{name} stdlib is not a directory: {std}")
    env = dict(
        os.environ,
        KOVA_STD_DIR=str(std),
        PYTHONDONTWRITEBYTECODE="1",
    )
    version = sp.check_output(
        [str(compiler), "--version"],
        env=env,
        stderr=sp.PIPE,
        text=True,
        timeout=60,
    ).strip()
    link_text = sp.check_output(
        [str(compiler), "print-link-args"],
        env=env,
        stderr=sp.PIPE,
        text=True,
        timeout=60,
    ).strip()
    link_args = []
    for argument in shlex.split(link_text):
        if argument.endswith(".a"):
            archive = Path(argument)
            if not archive.is_absolute():
                local = compiler.parent / archive
                if local.exists():
                    archive = local.resolve()
            argument = str(archive.resolve()) if archive.exists() else str(archive)
        link_args.append(argument)
    runtime_archives = {
        argument: vt_run.digest(argument)
        for argument in link_args
        if argument.endswith(".a")
    }
    if not runtime_archives:
        raise RuntimeError(f"{name}: no runtime archives in print-link-args")
    source_revision = _git_or_none(std, "rev-parse", "HEAD")
    source_status = _git_or_none(
        std, "status", "--porcelain", "--untracked-files=no"
    )
    compiler_sha256 = vt_run.digest(compiler)
    return {
        "label": label,
        "compiler": str(compiler),
        "compiler_sha256": compiler_sha256,
        "compiler_sha256_verified": compiler_sha256,
        "std": str(std),
        "version": version or "unknown",
        "build_flags": ["-O3"],
        "link_args": link_args,
        "runtime_archives": runtime_archives,
        "source_revision": source_revision,
        "source_dirty": bool(source_status) if source_status is not None else None,
    }


def host_info() -> dict[str, Any]:
    info = dict(vt_run.host())
    info["python"] = (
        f"{platform.python_implementation()} {platform.python_version()}"
    )
    return info


def harness_info() -> dict[str, Any]:
    revision = _git_or_none(ROOT, "rev-parse", "HEAD") or "unknown"
    status = _git_or_none(ROOT, "status", "--porcelain")
    return {"revision": revision, "dirty": True if status is None else bool(status)}


def _source_path(spec: WorkloadSpec) -> Path:
    name = SOURCES[spec.case]
    if spec.case in PROBE_CASES:
        return HERE / "probes" / f"{name}.c"
    return HERE / "workloads" / f"{name}.kova"


def _source_label(source: Path) -> str:
    return str(source.relative_to(HERE))


def _object_path(revision: dict[str, Any], provider: str) -> Path:
    return Path(revision["std"]).parent / "runtime" / "native" / provider


def compile_workload(
    revision_name: str,
    revision: dict[str, Any],
    spec: WorkloadSpec,
    scratch: Path,
    tools: dict[str, Any],
    cache: dict[tuple[str, str], dict[str, Any]],
    *,
    timeout: int = 300,
) -> dict[str, Any]:
    source = _source_path(spec)
    cache_key = (revision_name, source.name)
    if cache_key in cache:
        return dict(cache[cache_key])
    binary = scratch / revision_name / source.stem
    binary.parent.mkdir(parents=True, exist_ok=True)
    if spec.case in PROBE_CASES:
        cc = tools["cc"]
        runtime = Path(revision["std"]).parent / "runtime"
        command = [
            cc["path"],
            *cc["flags"],
            "-I",
            str(runtime / "native"),
            "-I",
            str(runtime / "abi/include"),
            str(source),
            *revision["link_args"],
            "-o",
            str(binary),
        ]
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    else:
        command = [
            revision["compiler"],
            "build",
            str(source),
            *revision["build_flags"],
            "-o",
            str(binary),
        ]
        env = dict(
            os.environ,
            KOVA_STD_DIR=revision["std"],
            PYTHONDONTWRITEBYTECODE="1",
        )
    result = {
        "status": "failed",
        "command": [str(item) for item in command],
        "source": _source_label(source),
        "binary": None,
        "binary_sha256": None,
        "reason": None,
    }
    try:
        proc = sp.run(
            command,
            cwd=str(binary.parent),
            env=env,
            capture_output=True,
            timeout=timeout,
        )
    except sp.TimeoutExpired:
        binary.unlink(missing_ok=True)
        result["reason"] = f"build timed out after {timeout}s"
        cache[cache_key] = result
        return dict(result)
    except OSError as exc:
        binary.unlink(missing_ok=True)
        result["reason"] = f"build launch failed: {exc}"
        cache[cache_key] = result
        return dict(result)
    raw = (proc.stdout or b"") + (proc.stderr or b"")
    if proc.returncode:
        binary.unlink(missing_ok=True)
        detail = raw.decode("utf-8", "replace").strip()[-2000:]
        result["reason"] = (
            f"compile exited {proc.returncode}: {detail}"
            if detail
            else f"compile exited {proc.returncode}"
        )
        cache[cache_key] = result
        return dict(result)
    current = vt_run.digest(revision["compiler"])
    if current != revision["compiler_sha256"]:
        binary.unlink(missing_ok=True)
        result["reason"] = (
            "compiler SHA-256 changed during build: "
            f"{revision['compiler_sha256']} -> {current}"
        )
        cache[cache_key] = result
        return dict(result)
    result.update(
        status="ok",
        binary=binary,
        binary_sha256=vt_run.digest(binary),
    )
    cache[cache_key] = result
    return dict(result)


def _failure_record(
    source: str,
    case: str | None,
    revision: str | None,
    phase: str,
    *,
    run: dict[str, Any] | None = None,
    size: int | None = None,
    exit_status: int | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    return {
        "source": source,
        "case": case,
        "revision": revision,
        "phase": phase,
        "sequence": run["sequence"] if run is not None else None,
        "block": run["block"] if run is not None else None,
        "slot": run["slot"] if run is not None else None,
        "size": (
            size
            if size is not None
            else (run.get("size") if run is not None else None)
        ),
        "exit_status": (
            run["exit_status"] if run is not None else exit_status
        ),
        "reason": str(reason or "failed"),
    }


def _verification_from_stdout(
    case_name: str,
    expected_size: int,
    stdout_text: str,
) -> dict[str, Any] | None:
    lines = stdout_text.splitlines()
    if not lines or not lines[0].startswith("result "):
        return None
    parts = lines[0].split()[1:]
    if len(parts) < 3:
        return None
    try:
        _, completed, checksum = map(int, parts[:3])
    except ValueError:
        return None
    if completed != expected_size:
        return None
    if checksum != abba_report.expected_checksum(case_name, expected_size):
        return None
    return {
        "submitted": expected_size,
        "completed": completed,
        "checksum": checksum,
        "valid": True,
        "failures": 0,
        "sha256": _digest_text(f"{completed} {checksum}\n"),
    }


def _mark_failed(
    run: dict[str, Any],
    reason: str,
    stdout_text: str,
    stderr_text: str,
) -> dict[str, Any]:
    run["status"] = "failed"
    run["reason"] = reason or "failed"
    if stdout_text:
        run["stdout_tail"] = stdout_text[-2000:]
    if stderr_text:
        run["stderr_tail"] = stderr_text[-2000:]
    return run


def execute_sample(
    launcher: Path,
    binary: Path,
    case_name: str,
    configuration: dict[str, Any],
    revision_name: str,
    revision: dict[str, Any],
    *,
    phase: str,
    block: int | None = None,
    slot: int | None = None,
    warmup_index: int | None = None,
    sequence: int = 0,
    timeout: int = 240,
    size: int | None = None,
) -> dict[str, Any]:
    environment = dict(
        os.environ,
        VT_N=str(configuration["size"]),
        VT_WORKERS=str(configuration["workers"]),
        VT_CASE=case_name,
        VT_PRODUCERS=str(configuration["producers"]),
        VT_REQUESTS=str(configuration["requests"]),
        VT_MODE=configuration["mode"],
        VT_POLICY=configuration["policy"],
        KOVA_STD_DIR=revision["std"],
        PYTHONDONTWRITEBYTECODE="1",
    )
    command = [str(binary)]
    if case_name == "M1":
        command.extend(
            [str(configuration["size"]), str(configuration["producers"])]
        )
    timed_out = False
    with (
        tempfile.TemporaryFile() as stdout_file,
        tempfile.TemporaryFile() as stderr_file,
        tempfile.TemporaryFile() as usage_file,
    ):
        child = sp.Popen(
            [str(launcher), str(usage_file.fileno()), *command],
            pass_fds=(usage_file.fileno(),),
            start_new_session=True,
            env=environment,
            cwd=str(binary.parent),
            stdout=stdout_file,
            stderr=stderr_file,
        )
        try:
            child.wait(timeout=timeout)
        except sp.TimeoutExpired:
            timed_out = True
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            child.wait()
        launcher_status = child.returncode
        usage_file.seek(0)
        usage_parts = usage_file.read().decode("utf-8", "replace").split()
        stdout_file.seek(0)
        stderr_file.seek(0)
        stdout_bytes = stdout_file.read()
        stderr_bytes = stderr_file.read()
    stdout_text = stdout_bytes.decode("utf-8", "replace")
    stderr_text = stderr_bytes.decode("utf-8", "replace")
    workload_status = None
    rss_bytes = 0
    cpu_ns = 0
    if len(usage_parts) == 3:
        try:
            raw_status, rss_raw, cpu_us = map(int, usage_parts)
            workload_status = os.waitstatus_to_exitcode(raw_status)
            rss_bytes = rss_raw * (1 if vt_run.MAC else 1024)
            cpu_ns = cpu_us * 1000
        except (ValueError, OverflowError):
            workload_status = None
    if timed_out:
        exit_status = -9
    elif workload_status is not None:
        exit_status = workload_status
    else:
        exit_status = launcher_status if launcher_status is not None else 1
    run: dict[str, Any] = {
        "sequence": sequence,
        "revision": revision_name,
        "phase": phase,
        "block": block,
        "slot": slot,
        "warmup_index": warmup_index,
        "size": size,
        "status": "failed",
        "exit_status": exit_status,
        "checksum_valid": False,
        "verification": None,
        "metrics": None,
        "stdout_sha256": _digest_text(stdout_bytes),
        "stderr_sha256": _digest_text(stderr_bytes),
    }
    expected_size = configuration["size"] * configuration["requests"]
    verification = _verification_from_stdout(
        case_name, expected_size, stdout_text
    )
    if verification is not None:
        run["verification"] = verification
        run["checksum_valid"] = True
    if timed_out:
        return _mark_failed(
            run,
            f"timeout after {timeout}s",
            stdout_text,
            stderr_text,
        )
    if launcher_status != 0 or len(usage_parts) != 3 or workload_status is None:
        return _mark_failed(
            run,
            f"launcher failed ({launcher_status})",
            stdout_text,
            stderr_text,
        )
    if exit_status != 0:
        return _mark_failed(
            run,
            f"process exited {exit_status}",
            stdout_text,
            stderr_text,
        )
    try:
        parsed = vt_validate.parse_round(
            case_name,
            configuration,
            stdout_text,
            rss_bytes,
            cpu_ns,
            sequence,
        )
    except (ValueError, OverflowError) as exc:
        return _mark_failed(
            run,
            f"verification failed: {exc}",
            stdout_text,
            stderr_text,
        )
    run["metrics"] = parsed["metrics"]
    run["verification"] = parsed["verification"]
    run["checksum_valid"] = True
    if case_name == "P1":
        multiplier = abba_report.POLICY_MULTIPLIER[
            configuration["policy"]
        ]
        expected_calls = expected_size * multiplier
        if run["metrics"].get("policy_calls") != expected_calls:
            return _mark_failed(
                run,
                "policy callback count mismatch: "
                f"expected {expected_calls}, got "
                f"{run['metrics'].get('policy_calls')}",
                stdout_text,
                stderr_text,
            )
    run["status"] = "measured"
    return run


def _empty_block(index: int, reason: str) -> dict[str, Any]:
    return {
        "block": index,
        "complete": False,
        "a_run_indices": [],
        "b_run_indices": [],
        "ratios": None,
        "reason": reason,
    }


def _block_ratios(block_runs: list[dict[str, Any]]) -> dict[str, float]:
    common = set.intersection(*(set(run["metrics"]) for run in block_runs))
    a_runs = [run for run in block_runs if run["revision"] == "A"]
    b_runs = [run for run in block_runs if run["revision"] == "B"]
    ratios: dict[str, float] = {}
    for metric in sorted(common):
        a_values = [run["metrics"][metric] for run in a_runs]
        b_values = [run["metrics"][metric] for run in b_runs]
        if all(
            type(value) in (int, float)
            and math.isfinite(value)
            and value > 0
            for value in a_values + b_values
        ):
            ratios[metric] = abba_report.paired_block_ratio(
                a_values, b_values
            )
    for required in (
        "elapsed_ns",
        "operations_per_second",
        "peak_rss_bytes",
    ):
        if required not in ratios:
            raise RuntimeError(f"missing required block ratio: {required}")
    return ratios


def _derive_blocks(
    runs: list[dict[str, Any]],
    blocks: int,
    *,
    paired: bool,
    fallback_reason: str,
) -> list[dict[str, Any]]:
    entries = []
    for block_index in range(blocks):
        a_indices = [
            index
            for index, run in enumerate(runs)
            if run["phase"] == "measured"
            and run["block"] == block_index
            and run["revision"] == "A"
        ]
        b_indices = [
            index
            for index, run in enumerate(runs)
            if run["phase"] == "measured"
            and run["block"] == block_index
            and run["revision"] == "B"
        ]
        block_runs = sorted(
            (runs[index] for index in a_indices + b_indices),
            key=lambda run: run["slot"],
        )
        complete = (
            paired
            and len(a_indices) == 2
            and len(b_indices) == 2
            and [run["slot"] for run in block_runs] == [0, 1, 2, 3]
            and [run["revision"] for run in block_runs]
            == list(abba_report.ABBA_ORDER)
            and all(
                run["status"] == "measured" and run["checksum_valid"]
                for run in block_runs
            )
        )
        if complete:
            entries.append(
                {
                    "block": block_index,
                    "complete": True,
                    "a_run_indices": a_indices,
                    "b_run_indices": b_indices,
                    "ratios": _block_ratios(block_runs),
                }
            )
            continue
        failed = [run for run in block_runs if run["status"] == "failed"]
        if failed:
            reason = (
                f"{failed[0]['revision']} {failed[0]['phase']} failed: "
                f"{failed[0].get('reason', 'failed')}"
            )
        elif not block_runs:
            reason = fallback_reason
        else:
            reason = fallback_reason
        entries.append(
            {
                "block": block_index,
                "complete": False,
                "a_run_indices": a_indices,
                "b_run_indices": b_indices,
                "ratios": None,
                "reason": reason,
            }
        )
    return entries


def _case_statistics(
    blocks: list[dict[str, Any]],
    expected_blocks: int,
    bootstrap_resamples: int,
    bootstrap_seed: int,
) -> dict[str, Any]:
    common_metrics = set.intersection(*(set(block["ratios"]) for block in blocks))
    metrics = {}
    for metric in sorted(common_metrics):
        ratios = [block["ratios"][metric] for block in blocks]
        metrics[metric] = {
            "direction": abba_report.METRIC_DIRECTIONS.get(metric, "neutral"),
            "median_paired_ratio": abba_report.median_paired_ratio(ratios),
            "ci95": abba_report.bootstrap_ci(
                ratios,
                confidence=0.95,
                resamples=bootstrap_resamples,
                seed=bootstrap_seed,
            ),
            "ratios": ratios,
        }
    return {
        "complete_blocks": len(blocks),
        "expected_blocks": expected_blocks,
        "minimum_complete_blocks": MINIMUM_COMPLETE_BLOCKS,
        "minimum_met": len(blocks) >= MINIMUM_COMPLETE_BLOCKS,
        "metrics": metrics,
    }


def _make_case(
    spec: WorkloadSpec,
    cfg: dict[str, Any],
    status: str,
    revisions: dict[str, Any],
    runs: list[dict[str, Any]],
    blocks: list[dict[str, Any]],
    statistics: dict[str, Any] | None,
    reason: str | None = None,
) -> dict[str, Any]:
    case = {
        "id": spec.id,
        "case": spec.case,
        "configuration": cfg,
        "provider": spec.provider,
        "status": status,
        "revisions": revisions,
        "runs": runs,
        "blocks": blocks,
        "statistics": statistics,
    }
    if reason is not None:
        case["reason"] = reason
    return case


def run_configuration(
    spec: WorkloadSpec,
    revisions: dict[str, dict[str, Any]],
    scratch: Path,
    tools: dict[str, Any],
    launcher: Path,
    cache: dict[tuple[str, str], dict[str, Any]],
    *,
    blocks: int,
    warmups: int,
    bootstrap_resamples: int,
    bootstrap_seed: int,
    timeout: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    cfg = copy.deepcopy(spec.configuration)
    failures: list[dict[str, Any]] = []
    revision_states: dict[str, dict[str, Any]] = {}
    builds: dict[str, dict[str, Any]] = {}
    for name in ("A", "B"):
        revision = revisions[name]
        provider_present = (
            spec.provider is None
            or _object_path(revision, spec.provider).is_file()
        )
        if spec.provider is not None and not provider_present:
            reason = f"provider missing: {spec.provider}"
            revision_states[name] = {
                "status": "feature_unavailable",
                "provider_present": False,
                "reason": reason,
                "build": {
                    "status": "not_run",
                    "command": [],
                    "reason": reason,
                },
            }
            continue
        build = compile_workload(
            name, revision, spec, scratch, tools, cache
        )
        builds[name] = build
        if build["status"] == "failed":
            reason = build["reason"] or "build failed"
            revision_states[name] = {
                "status": "failed",
                "provider_present": True,
                "reason": reason,
                "build": {
                    "status": "failed",
                    "command": build["command"],
                    "reason": reason,
                },
            }
            failures.append(
                _failure_record(
                    "matrix",
                    spec.id,
                    name,
                    "build",
                    reason=reason,
                )
            )
        else:
            revision_states[name] = {
                "status": "measured",
                "provider_present": True,
                "build": {
                    "status": "ok",
                    "command": build["command"],
                },
                "binary_sha256": build["binary_sha256"],
                "source": build["source"],
            }
    unavailable = [
        name
        for name in ("A", "B")
        if revision_states[name]["status"] == "feature_unavailable"
    ]
    failed_builds = [
        name
        for name in ("A", "B")
        if revision_states[name]["build"]["status"] == "failed"
    ]
    if failed_builds:
        for name in ("A", "B"):
            if name not in failed_builds and revision_states[name]["status"] == "measured":
                revision_states[name]["status"] = "failed"
                revision_states[name]["reason"] = "not executed: peer build failed"
        block_entries = [
            _empty_block(index, "build failed") for index in range(blocks)
        ]
        reason = "build failed: " + "; ".join(
            f"{name}: {revision_states[name]['reason']}"
            for name in failed_builds
        )
        return (
            _make_case(
                spec,
                cfg,
                "failed",
                revision_states,
                [],
                block_entries,
                None,
                reason,
            ),
            failures,
        )
    if len(unavailable) == 2:
        block_entries = [
            _empty_block(
                index, f"feature_unavailable: {spec.provider}"
            )
            for index in range(blocks)
        ]
        return (
            _make_case(
                spec,
                cfg,
                "feature_unavailable",
                revision_states,
                [],
                block_entries,
                None,
                f"feature_unavailable on A and B: {spec.provider}",
            ),
            failures,
        )
    if unavailable == ["B"]:
        revision_states["A"]["status"] = "failed"
        revision_states["A"]["reason"] = (
            "not executed: candidate feature_unavailable"
        )
        reason = (
            "candidate lost feature support: "
            f"{revision_states['B']['reason']}"
        )
        failures.append(
            _failure_record(
                "matrix", spec.id, "B", "preflight", reason=reason
            )
        )
        block_entries = [
            _empty_block(
                index,
                f"candidate feature_unavailable: {spec.provider}",
            )
            for index in range(blocks)
        ]
        return (
            _make_case(
                spec,
                cfg,
                "failed",
                revision_states,
                [],
                block_entries,
                None,
                reason,
            ),
            failures,
        )
    runs: list[dict[str, Any]] = []
    sequence = 0
    failure_reason: str | None = None
    aborted_phase: str | None = None

    def record_run(
        revision_name: str,
        phase: str,
        block: int | None = None,
        slot: int | None = None,
        warmup_index: int | None = None,
    ) -> dict[str, Any]:
        nonlocal sequence
        run = execute_sample(
            launcher,
            builds[revision_name]["binary"],
            spec.case,
            cfg,
            revision_name,
            revisions[revision_name],
            phase=phase,
            block=block,
            slot=slot,
            warmup_index=warmup_index,
            sequence=sequence,
            timeout=timeout,
        )
        sequence += 1
        runs.append(run)
        return run

    def note_failure(revision_name: str, run: dict[str, Any]) -> None:
        nonlocal failure_reason
        reason = run.get("reason") or "run failed"
        revision_states[revision_name]["status"] = "failed"
        revision_states[revision_name]["reason"] = reason
        failures.append(
            _failure_record(
                "matrix",
                spec.id,
                revision_name,
                run["phase"],
                run=run,
                reason=reason,
            )
        )
        if failure_reason is None:
            failure_reason = reason

    warmups_schedule = [
        name
        for name in abba_report.balanced_schedule(warmups)
        if revision_states[name]["status"] == "measured"
    ]
    warmup_counts = {"A": 0, "B": 0}
    for revision_name in warmups_schedule:
        run = record_run(
            revision_name,
            "warmup",
            warmup_index=warmup_counts[revision_name],
        )
        warmup_counts[revision_name] += 1
        if run["status"] != "measured":
            note_failure(revision_name, run)
            aborted_phase = "warmup"
            break
    paired = len(unavailable) == 0
    if aborted_phase is None:
        for block_index in range(blocks):
            for slot, revision_name in enumerate(abba_report.ABBA_ORDER):
                if revision_states[revision_name]["status"] != "measured":
                    continue
                run = record_run(
                    revision_name,
                    "measured",
                    block=block_index,
                    slot=slot,
                )
                if run["status"] != "measured":
                    note_failure(revision_name, run)
                    aborted_phase = "measured"
                    break
            if aborted_phase is not None:
                break
    fallback = (
        "not run after warmup failure"
        if aborted_phase == "warmup"
        else "not run after failure"
    )
    if unavailable == ["A"]:
        fallback = (
            fallback
            if failure_reason is not None
            else f"feature_unavailable: A ({revision_states['A']['reason']})"
        )
    block_entries = _derive_blocks(
        runs, blocks, paired=paired, fallback_reason=fallback
    )
    if failure_reason is not None:
        for name in ("A", "B"):
            if revision_states[name]["status"] == "measured" and not any(
                run["revision"] == name and run["status"] == "measured"
                for run in runs
            ):
                revision_states[name]["status"] = "failed"
                revision_states[name]["reason"] = (
                    "not executed: no measured samples after failure"
                )
        return (
            _make_case(
                spec,
                cfg,
                "failed",
                revision_states,
                runs,
                block_entries,
                None,
                failure_reason,
            ),
            failures,
        )
    if unavailable == ["A"]:
        reason = (
            f"A: feature_unavailable ({revision_states['A']['reason']}); "
            "B: measured"
        )
        return (
            _make_case(
                spec,
                cfg,
                "feature_unavailable",
                revision_states,
                runs,
                block_entries,
                None,
                reason,
            ),
            failures,
        )
    if not all(block["complete"] for block in block_entries):
        reason = "incomplete ABBA block without recorded run failure"
        failures.append(
            _failure_record("matrix", spec.id, None, "preflight", reason=reason)
        )
        return (
            _make_case(
                spec,
                cfg,
                "failed",
                revision_states,
                runs,
                block_entries,
                None,
                reason,
            ),
            failures,
        )
    statistics = _case_statistics(
        block_entries,
        blocks,
        bootstrap_resamples,
        bootstrap_seed,
    )
    return (
        _make_case(
            spec,
            cfg,
            "measured",
            revision_states,
            runs,
            block_entries,
            statistics,
        ),
        failures,
    )


def _marginal_points(
    runs: list[dict[str, Any]],
    revision_name: str,
    sizes: list[int],
    samples_per_size: int,
) -> list[dict[str, Any]]:
    points = []
    for size in sizes:
        indices = [
            index
            for index, run in enumerate(runs)
            if run["revision"] == revision_name and run.get("size") == size
        ]
        if len(indices) != samples_per_size:
            break
        if any(runs[index]["status"] != "measured" for index in indices):
            break
        points.append(
            {
                "size": size,
                "run_indices": indices,
                "peak_rss_bytes": statistics.median(
                    runs[index]["metrics"]["peak_rss_bytes"]
                    for index in indices
                ),
            }
        )
    return points


def run_marginal_auditor(
    revisions: dict[str, dict[str, Any]],
    scratch: Path,
    tools: dict[str, Any],
    launcher: Path,
    cache: dict[tuple[str, str], dict[str, Any]],
    *,
    sizes: list[int],
    samples_per_size: int,
    timeout: int,
    workers: int = MARGINAL_WORKERS,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    build_cfg = configuration("S2", size=sizes[0], workers=workers)
    s2_spec = workload_spec("S2", build_cfg)
    failures: list[dict[str, Any]] = []
    builds: dict[str, dict[str, Any]] = {}
    build_failures: dict[str, str] = {}
    for name in ("A", "B"):
        build = compile_workload(
            name, revisions[name], s2_spec, scratch, tools, cache
        )
        builds[name] = build
        if build["status"] == "failed":
            reason = build["reason"] or "build failed"
            build_failures[name] = reason
            failures.append(
                _failure_record(
                    "marginal",
                    "marginal",
                    name,
                    "build",
                    reason=reason,
                )
            )
    runs: list[dict[str, Any]] = []
    sequence = 0
    run_failures: dict[str, str] = {}
    for size in sizes:
        cfg = configuration("S2", size=size, workers=workers)
        for revision_name in abba_report.balanced_schedule(samples_per_size):
            if (
                revision_name in build_failures
                or revision_name in run_failures
            ):
                continue
            run = execute_sample(
                launcher,
                builds[revision_name]["binary"],
                "S2",
                cfg,
                revision_name,
                revisions[revision_name],
                phase="measured",
                sequence=sequence,
                timeout=timeout,
                size=size,
            )
            sequence += 1
            runs.append(run)
            if run["status"] != "measured":
                reason = run.get("reason") or "run failed"
                run_failures[revision_name] = reason
                failures.append(
                    _failure_record(
                        "marginal",
                        "marginal",
                        revision_name,
                        "measured",
                        run=run,
                        size=size,
                        reason=reason,
                    )
                )
    revision_results: dict[str, dict[str, Any]] = {}
    for name in ("A", "B"):
        if name in build_failures:
            revision_results[name] = {
                "status": "failed",
                "reason": build_failures[name],
                "points": [],
                "marginal": [],
                "linear": None,
            }
            continue
        if name in run_failures:
            revision_results[name] = {
                "status": "failed",
                "reason": run_failures[name],
                "points": _marginal_points(
                    runs, name, sizes, samples_per_size
                ),
                "marginal": [],
                "linear": None,
            }
            continue
        points = _marginal_points(runs, name, sizes, samples_per_size)
        if len(points) != len(sizes):
            raise RuntimeError(
                f"marginal {name}: incomplete samples without failure"
            )
        summary = abba_report.summarize_marginal(
            sizes, [point["peak_rss_bytes"] for point in points]
        )
        linear = {
            key: summary[key]
            for key in (
                "slope_bytes_per_task",
                "b_marginal_bytes_per_task",
                "fixed_bytes_intercept",
                "r_squared",
            )
        }
        revision_results[name] = {
            "status": "measured",
            "points": points,
            "marginal": summary["pairs"],
            "linear": linear,
        }
    a_slope = (
        revision_results["A"]["linear"]["b_marginal_bytes_per_task"]
        if revision_results["A"]["status"] == "measured"
        else None
    )
    b_slope = (
        revision_results["B"]["linear"]["b_marginal_bytes_per_task"]
        if revision_results["B"]["status"] == "measured"
        else None
    )
    comparison: dict[str, Any] = {
        "A_bytes_per_task": a_slope,
        "B_bytes_per_task": b_slope,
        "candidate_over_baseline": None,
    }
    if a_slope is not None and b_slope is not None:
        if a_slope > 0:
            comparison["candidate_over_baseline"] = b_slope / a_slope
        else:
            comparison["reason"] = "baseline marginal slope is non-positive"
    marginal = {
        "method": "wait4_peak_rss_pairwise_slope",
        "formula": abba_report.MARGINAL_FORMULA,
        "workers": workers,
        "sizes": list(sizes),
        "samples_per_size": samples_per_size,
        "runs": runs,
        "revisions": revision_results,
        "comparison": comparison,
    }
    return marginal, failures


def _manifest_revisions(
    args: argparse.Namespace,
) -> dict[str, dict[str, Any]]:
    return {
        "A": identify_revision(
            "A",
            args.baseline_label,
            args.baseline_compiler,
            args.baseline_std,
        ),
        "B": identify_revision(
            "B",
            args.candidate_label,
            args.candidate_compiler,
            args.candidate_std,
        ),
    }


def run_abba(args: argparse.Namespace) -> dict[str, Any]:
    order = list(abba_report.block_order(args.order))
    specs = matrix_specs(args.matrix)
    revisions = _manifest_revisions(args)
    host = host_info()
    harness = harness_info()
    tools: dict[str, Any] = {}
    try:
        vt_run.c_compiler(tools)
    except vt_run.Skip as exc:
        raise RuntimeError(str(exc)) from exc
    cases = []
    failures: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="vt-abba-") as temporary:
        scratch = Path(temporary)
        launcher = vt_run.build_launcher(scratch, tools)
        tools["launcher"] = {
            "path": str(launcher),
            "sha256": vt_run.digest(launcher),
            "source_sha256": vt_run.digest(
                HERE / "probes" / "measure_exec.c"
            ),
        }
        cache: dict[tuple[str, str], dict[str, Any]] = {}
        for spec in specs:
            case, case_failures = run_configuration(
                spec,
                revisions,
                scratch,
                tools,
                launcher,
                cache,
                blocks=args.blocks,
                warmups=args.warmups,
                bootstrap_resamples=args.bootstrap_resamples,
                bootstrap_seed=args.bootstrap_seed,
                timeout=args.timeout,
            )
            cases.append(case)
            failures.extend(case_failures)
        marginal, marginal_failures = run_marginal_auditor(
            revisions,
            scratch,
            tools,
            launcher,
            cache,
            sizes=list(args.marginal_sizes),
            samples_per_size=args.marginal_samples,
            timeout=args.timeout,
        )
        failures.extend(marginal_failures)
    for name in ("A", "B"):
        revision = revisions[name]
        try:
            verified = vt_run.digest(revision["compiler"])
        except OSError:
            verified = "0" * 64
        revision["compiler_sha256_verified"] = verified
        if verified != revision["compiler_sha256"]:
            failures.append(
                _failure_record(
                    "provenance",
                    None,
                    name,
                    "provenance",
                    reason=(
                        "compiler SHA-256 changed during run: "
                        f"{revision['compiler_sha256']} -> {verified}"
                    ),
                )
            )
    manifest = {
        "schema": SCHEMA,
        "matrix": args.matrix,
        "revisions": revisions,
        "execution": {
            "order": order,
            "blocks": args.blocks,
            "warmup_per_revision": args.warmups,
            "concurrent_benchmarks": 1,
            "paired_seeds": True,
            "fresh_process_per_sample": True,
            "missing_workload": "fail",
            "unsupported_workload": "classify",
        },
        "statistics": {
            "unit": "paired_block",
            "estimator": "median_paired_ratio",
            "confidence_interval": "bootstrap_95",
            "minimum_complete_blocks": MINIMUM_COMPLETE_BLOCKS,
            "bootstrap_resamples": args.bootstrap_resamples,
            "bootstrap_seed": args.bootstrap_seed,
        },
        "workloads": [
            {
                "id": spec.id,
                "case": spec.case,
                "configuration": copy.deepcopy(spec.configuration),
                "provider": spec.provider,
            }
            for spec in specs
        ],
    }
    report = {
        "schema": SCHEMA,
        "schema_version": 1,
        "suite": "vt_next_4_abba",
        "status": "failed" if failures else "complete",
        "generated_utc": datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        ),
        "harness": harness,
        "host": host,
        "manifest": manifest,
        "tools": tools,
        "cases": cases,
        "marginal": marginal,
        "failures": failures,
    }
    return abba_report.validate_report(report)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.blocks is not None and args.blocks < 1:
        parser.error("--blocks must be positive")
    if args.warmups < 0 or args.marginal_samples < 1:
        parser.error("--warmups must be non-negative and samples positive")
    if args.bootstrap_resamples < 1 or args.timeout < 1:
        parser.error("bootstrap resamples and timeout must be positive")
    if args.blocks is None:
        args.blocks = default_blocks(args.matrix)
    try:
        report = run_abba(args)
        abba_report.write_report(report, args.output_dir)
    except (OSError, RuntimeError, ValueError, sp.SubprocessError) as exc:
        print(f"abba: {exc}", file=sys.stderr)
        return 2
    return 1 if report["status"] == "failed" else 0


if __name__ == "__main__":
    sys.exit(main())
