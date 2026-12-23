#!/usr/bin/env python3
# verify_cmd: python3 -B scripts/audit_stage1_boundaries.py && python3 -B scripts/audit_std_core_boundaries.py && python3 -B scripts/check_arch_ratchet.py && python3 -B scripts/check_cpp_loc_guard.py && python3 -m unittest tests/tooling/test_ci_telemetry_rss_ratchet.py && git diff --check
"""Validate and summarize keel.build-timings.v1 telemetry for CI."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

SCHEMA = "keel.build-timings.v1"
PHASES = ("parse_us", "typecheck_us", "borrowcheck_us", "pir_lower_us",
          "cgu_lower_us", "llvm_opt_us", "link_us")


def load_report(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
        for line in reversed(raw.splitlines()):
            if line.strip():
                value = json.loads(line)
                break
        else:
            raise ValueError("file is empty")
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"cannot read timings JSON {path}: {exc}") from exc
    if not isinstance(value, dict) or value.get("schema") != SCHEMA:
        raise ValueError(f"timings JSON must have schema {SCHEMA!r}")
    return value


def run_build(command: Sequence[str]) -> tuple[dict[str, Any], float]:
    started = time.monotonic()
    peak_rss_mib = None
    with tempfile.TemporaryFile(mode="w+b") as stdout_file, tempfile.TemporaryFile(mode="w+b") as stderr_file:
        process = subprocess.Popen(command, stdout=stdout_file, stderr=stderr_file)
        if hasattr(os, "wait4"):
            _, wait_status, usage = os.wait4(process.pid, 0)
            process.returncode = os.waitstatus_to_exitcode(wait_status)
            peak_rss_mib = usage.ru_maxrss / (1024 * 1024 if sys.platform == "darwin" else 1024)
        else:
            process.wait()
        stdout_file.seek(0)
        stderr_file.seek(0)
        stdout = stdout_file.read().decode(errors="replace")
        stderr = stderr_file.read().decode(errors="replace")
    elapsed = time.monotonic() - started
    if process.returncode:
        raise RuntimeError(
            f"build command failed with exit code {process.returncode}\n"
            f"{stderr[-4000:]}"
        )
    try:
        report = json.loads(next(line for line in reversed(stdout.splitlines()) if line.strip()))
    except (StopIteration, json.JSONDecodeError) as exc:
        raise ValueError(f"build command did not emit a timings JSON object: {exc}") from exc
    if report.get("schema") != SCHEMA:
        raise ValueError(f"build JSON must have schema {SCHEMA!r}")
    if peak_rss_mib is not None:
        report.setdefault("os_wait4_peak_rss_mib", peak_rss_mib)
    return report, elapsed


def number(report: Mapping[str, Any], key: str, default: float = 0.0) -> float:
    value = report.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"timings field {key!r} must be numeric")
    return float(value)


def format_summary(report: Mapping[str, Any], *, source: str = "timings report") -> str:
    wall_ms = number(report, "total_wall_us") / 1000.0
    rss = number(report, "peak_rss_mib")
    hit_rate = number(report, "cache_hit_rate")
    lines = [
        "### Kova build telemetry",
        "",
        f"Source | `{source}`",
        "--- | ---",
        f"Wall time | {wall_ms:.1f} ms",
        f"Peak RSS | {rss:.1f} MiB",
        f"Cache hit rate | {hit_rate:.1%}",
        f"Rechecked functions | {int(number(report, 'rechecked_fns'))}",
        f"Recompiled CGUs | {int(number(report, 'recompiled_cgus'))}",
        "",
        "Phase | Time",
        "--- | ---",
    ]
    for phase in PHASES:
        lines.append(f"{phase.removesuffix('_us')} | {number(report, phase):.0f} μs")
    return "\n".join(lines) + "\n"


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--timings-json", type=Path, help="timings JSON file")
    source.add_argument("--build-cmd", nargs="+", help="command that emits timings JSON on stdout")
    parser.add_argument("--max-rss-mib", type=float, default=1024.0)
    parser.add_argument("--summary-out", type=Path, help="summary file, defaulting to GITHUB_STEP_SUMMARY")
    parser.add_argument("--allow-missing-timings", action="store_true",
                        help="succeed without a report when the requested source is unavailable")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args.timings_json:
            if not args.timings_json.exists() and args.allow_missing_timings:
                return 0
            report = load_report(args.timings_json)
            source = str(args.timings_json)
        else:
            report, elapsed = run_build(args.build_cmd)
            source = f"{args.build_cmd[0]} ({elapsed:.1f}s)"
        summary = format_summary(report, source=source)
        destination = args.summary_out or (Path(os.environ["GITHUB_STEP_SUMMARY"])
                                           if os.environ.get("GITHUB_STEP_SUMMARY") else None)
        if destination:
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("a", encoding="utf-8") as handle:
                handle.write(summary)
        sys.stdout.write(summary)
        rss = number(report, "peak_rss_mib")
        if rss > args.max_rss_mib:
            print(f"Peak RSS ratchet exceeded: {rss:.1f} MiB > {args.max_rss_mib:.1f} MiB", file=sys.stderr)
            return 1
        return 0
    except (RuntimeError, ValueError, OSError) as exc:
        if args.allow_missing_timings:
            return 0
        print(f"ci telemetry error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
