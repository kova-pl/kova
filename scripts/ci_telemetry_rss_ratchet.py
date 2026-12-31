#!/usr/bin/env python3
# verify_cmd: python3 -B scripts/audit_stage1_boundaries.py && python3 -B scripts/audit_std_core_boundaries.py && python3 -B scripts/check_arch_ratchet.py && python3 -B scripts/check_cpp_loc_guard.py && python3 -m unittest tests/tooling/test_ci_telemetry_rss_ratchet.py && git diff --check
"""Validate and summarize Kova compiler telemetry and peak RSS ratchets for CI.

Supports three modes:
1. `--timings-json <path>` / `--build-cmd <cmd...>`:
   Validates `keel.build-timings.v1` JSON (e.g., single-file `hello.kova` smoke)
   and enforces `peak_rss_mib <= --max-rss-mib`.
2. `--monorepo-json <path>`:
   Validates `scripts/bench_incremental_monorepo.py` summary JSON across all
   monorepo scenarios (`cold`, `leaf_body_edit`, `root_interface_edit`,
   `worktree2_cold`) and enforces peak RSS `<= --max-rss-mib`.
3. `--aggregate-rss-cmd <cmd...>`:
   Runs a full build command (such as the Linux self-hosted build), streaming
   stdout/stderr live while sampling aggregate process-tree RSS on Linux via
   `/proc` (plus `os.wait4` `ru_maxrss` floor), and enforces the aggregate peak
   RSS ceiling (e.g., `<= 12288.0 MiB` = 12 GiB on 15 GiB Linux runners).
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

SCHEMA = "keel.build-timings.v1"
PHASES = ("parse_us", "typecheck_us", "borrowcheck_us", "pir_lower_us",
          "cgu_lower_us", "llvm_opt_us", "link_us")
MONOREPO_SCENARIOS = (
    "cold",
    "leaf_body_edit",
    "leaf_body_edit_warm",
    "root_interface_edit",
    "root_interface_edit_warm",
    "worktree2_cold",
    "worktree2_warm",
)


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


def load_monorepo_report(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
        value = json.loads(raw)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"cannot read monorepo summary JSON {path}: {exc}") from exc
    if not isinstance(value, dict) or "packages" not in value or "cold" not in value:
        raise ValueError("monorepo summary JSON must include 'packages' and 'cold'")
    return value


def monorepo_peak_rss_mib(report: Mapping[str, Any]) -> tuple[float, dict[str, float]]:
    per_scenario: dict[str, float] = {}
    for scenario in MONOREPO_SCENARIOS:
        entry = report.get(scenario)
        if isinstance(entry, Mapping) and "peak_rss_mib" in entry:
            per_scenario[scenario] = number(entry, "peak_rss_mib")
    top_level = number(report, "peak_rss_mib", 0.0) if "peak_rss_mib" in report else 0.0
    if not per_scenario and top_level <= 0.0:
        raise ValueError("monorepo summary JSON is missing numeric 'peak_rss_mib'")
    peak = max([top_level, *per_scenario.values()])
    return peak, per_scenario


def format_monorepo_summary(
    report: Mapping[str, Any],
    *,
    source: str,
    peak_rss_mib: float,
    per_scenario: Mapping[str, float],
    max_rss_mib: float,
) -> str:
    packages = int(number(report, "packages", 0))
    source_lines = int(number(report, "source_lines", 0))
    lines = [
        "### Kova monorepo RSS ratchet",
        "",
        f"Source | `{source}`",
        "--- | ---",
        f"Packages | {packages} ({source_lines} LOC)",
        f"Peak RSS | {peak_rss_mib:.1f} MiB (limit {max_rss_mib:.1f} MiB)",
        "",
        "Scenario | Wall (ms) | Peak RSS (MiB)",
        "--- | --- | ---",
    ]
    for scenario in MONOREPO_SCENARIOS:
        entry = report.get(scenario)
        if not isinstance(entry, Mapping):
            continue
        wall_ms = number(entry, "wall_ms", 0.0)
        rss = per_scenario.get(scenario, 0.0)
        lines.append(f"{scenario} | {wall_ms:.1f} | {rss:.1f}")
    return "\n".join(lines) + "\n"


def _sample_proc_tree_rss_mib(root_pid: int) -> float:
    """Return aggregate VmRSS (MiB) of `root_pid` and all descendants on Linux."""
    proc = Path("/proc")
    if not proc.is_dir():
        return 0.0
    children: dict[int, list[int]] = {}
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            stat_text = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            rparen = stat_text.rfind(")")
            if rparen == -1:
                continue
            fields = stat_text[rparen + 2 :].split()
            if len(fields) < 2:
                continue
            ppid = int(fields[1])
            children.setdefault(ppid, []).append(pid)
        except (OSError, ValueError):
            continue

    tree_pids: list[int] = []
    stack = [root_pid]
    seen: set[int] = set()
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        tree_pids.append(current)
        stack.extend(children.get(current, ()))

    total_kb = 0
    for pid in tree_pids:
        try:
            status_text = (proc / str(pid) / "status").read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            continue
        for line in status_text.splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    total_kb += int(parts[1])
                break
    return total_kb / 1024.0


def _sample_windows_tree_rss_mib(root_pid: int) -> tuple[float, bool]:
    """Return (aggregate WorkingSetSize MiB, measurement_available) on Windows via Win32 APIs."""
    if sys.platform != "win32" or not hasattr(ctypes, "WinDLL"):
        return 0.0, False
    from ctypes import wintypes

    TH32CS_SNAPPROCESS = 0x00000002
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    PROCESS_VM_READ = 0x0010

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except OSError:
        return 0.0, False

    get_mem_info = getattr(kernel32, "K32GetProcessMemoryInfo", None)
    if get_mem_info is None:
        try:
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            get_mem_info = getattr(psapi, "GetProcessMemoryInfo", None)
        except OSError:
            get_mem_info = None
    if get_mem_info is None:
        return 0.0, False

    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    get_mem_info.restype = wintypes.BOOL
    get_mem_info.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), wintypes.DWORD]

    children: dict[int, list[int]] = {}
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == INVALID_HANDLE_VALUE:
        return 0.0, False
    snapshot_populated = False
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            snapshot_populated = True
            children.setdefault(int(entry.th32ParentProcessID), []).append(int(entry.th32ProcessID))
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    if not snapshot_populated:
        return 0.0, False

    tree_pids: list[int] = []
    stack = [root_pid]
    seen: set[int] = set()
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        tree_pids.append(current)
        stack.extend(children.get(current, ()))

    total_bytes = 0
    measured_count = 0
    root_measured = False
    for pid in tree_pids:
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, False, pid)
        if not handle:
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            continue
        try:
            counters = PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
            if get_mem_info(handle, ctypes.byref(counters), counters.cb):
                # Sum simultaneous current WorkingSetSize per live process; never sum
                # historical PeakWorkingSetSize across processes (double-counts non-simultaneous peaks).
                total_bytes += int(counters.WorkingSetSize)
                measured_count += 1
                if pid == root_pid:
                    root_measured = True
        finally:
            kernel32.CloseHandle(handle)
    if measured_count == 0 or (not root_measured and total_bytes <= 0):
        return 0.0, False
    return total_bytes / (1024.0 * 1024.0), True


def _sample_process_tree_rss_mib(root_pid: int) -> tuple[float, bool]:
    """Return (aggregate RSS MiB, measurement_available) for the active platform."""
    if Path("/proc").is_dir():
        return _sample_proc_tree_rss_mib(root_pid), True
    if sys.platform == "win32":
        return _sample_windows_tree_rss_mib(root_pid)
    return 0.0, False


def run_aggregate_rss_command_with_status(
    command: Sequence[str],
    *,
    poll_interval_s: float = 0.2,
) -> tuple[int, float, float, bool]:
    """Run `command` transparently while tracking peak aggregate process-tree RSS (MiB).

    Returns `(returncode, peak_rss_mib, elapsed_s, measurement_available)`.
    """
    started = time.monotonic()
    process = subprocess.Popen(command)
    stop_event = threading.Event()
    peak_tree_mib = 0.0
    sampler_available = False

    def monitor() -> None:
        nonlocal peak_tree_mib, sampler_available
        while True:
            rss, available = _sample_process_tree_rss_mib(process.pid)
            if available:
                sampler_available = True
                if rss > peak_tree_mib:
                    peak_tree_mib = rss
            if stop_event.wait(poll_interval_s):
                break

    sampler = threading.Thread(target=monitor, daemon=True)
    sampler.start()
    wait4_rss_mib = 0.0
    wait4_available = False
    try:
        if hasattr(os, "wait4"):
            _, wait_status, usage = os.wait4(process.pid, 0)
            returncode = os.waitstatus_to_exitcode(wait_status)
            wait4_rss_mib = usage.ru_maxrss / (
                1024 * 1024 if sys.platform == "darwin" else 1024
            )
            wait4_available = True
        else:
            returncode = process.wait()
    finally:
        stop_event.set()
        sampler.join(timeout=2.0)

    elapsed = time.monotonic() - started
    measurement_available = sampler_available or wait4_available
    return returncode, max(peak_tree_mib, wait4_rss_mib), elapsed, measurement_available


def run_aggregate_rss_command(
    command: Sequence[str],
    *,
    poll_interval_s: float = 0.2,
) -> tuple[int, float, float]:
    """Run `command` transparently while tracking peak aggregate process-tree RSS (MiB).

    Fails closed (raises RuntimeError) when no RSS measurement backend is available.
    """
    returncode, peak_rss_mib, elapsed, measurement_available = run_aggregate_rss_command_with_status(
        command,
        poll_interval_s=poll_interval_s,
    )
    if not measurement_available:
        raise RuntimeError(
            "aggregate RSS measurement unavailable (measurement_available=False): "
            "neither /proc, Windows GetProcessMemoryInfo, nor os.wait4 is available"
        )
    return returncode, peak_rss_mib, elapsed


def format_aggregate_summary(
    *,
    source: str,
    peak_rss_mib: float,
    max_rss_mib: float,
    elapsed_s: float,
) -> str:
    lines = [
        "### Kova build aggregate RSS ratchet",
        "",
        f"Command | `{source}`",
        "--- | ---",
        f"Elapsed | {elapsed_s:.1f} s",
        f"Peak aggregate RSS | {peak_rss_mib:.1f} MiB (limit {max_rss_mib:.1f} MiB)",
    ]
    return "\n".join(lines) + "\n"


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


def _write_summary(summary: str, summary_out: Path | None) -> None:
    destination = summary_out or (
        Path(os.environ["GITHUB_STEP_SUMMARY"])
        if os.environ.get("GITHUB_STEP_SUMMARY")
        else None
    )
    if destination:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("a", encoding="utf-8") as handle:
            handle.write(summary)
    sys.stdout.write(summary)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    raw = list(sys.argv[1:] if argv is None else argv)
    passthrough_cmd: list[str] | None = None
    if "--aggregate-rss-cmd" in raw:
        idx = raw.index("--aggregate-rss-cmd")
        tail = raw[idx + 1 :]
        if tail and tail[0] == "--":
            tail = tail[1:]
        passthrough_cmd = tail
        raw = raw[: idx + 1]

    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--timings-json", type=Path, help="timings JSON file")
    source.add_argument("--build-cmd", nargs="+", help="command that emits timings JSON on stdout")
    source.add_argument(
        "--monorepo-json",
        type=Path,
        help="summary JSON file written by scripts/bench_incremental_monorepo.py",
    )
    source.add_argument(
        "--aggregate-rss-cmd",
        action="store_true",
        help="run the command following --aggregate-rss-cmd (or --) while enforcing aggregate RSS ceiling",
    )
    parser.add_argument("--max-rss-mib", type=float, default=1024.0)
    parser.add_argument("--poll-interval-s", type=float, default=0.2)
    parser.add_argument("--summary-out", type=Path, help="summary file, defaulting to GITHUB_STEP_SUMMARY")
    parser.add_argument("--allow-missing-timings", action="store_true",
                        help="succeed without a report when the requested source is unavailable")
    args = parser.parse_args(raw)
    if args.aggregate_rss_cmd:
        if not passthrough_cmd:
            parser.error("--aggregate-rss-cmd requires a command to execute")
        args.aggregate_rss_cmd = passthrough_cmd
    else:
        args.aggregate_rss_cmd = None
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args.monorepo_json:
            if not args.monorepo_json.exists() and args.allow_missing_timings:
                return 0
            report = load_monorepo_report(args.monorepo_json)
            rss, per_scenario = monorepo_peak_rss_mib(report)
            summary = format_monorepo_summary(
                report,
                source=str(args.monorepo_json),
                peak_rss_mib=rss,
                per_scenario=per_scenario,
                max_rss_mib=args.max_rss_mib,
            )
            _write_summary(summary, args.summary_out)
            if rss > args.max_rss_mib:
                print(
                    f"Monorepo Peak RSS ratchet exceeded: {rss:.1f} MiB > {args.max_rss_mib:.1f} MiB",
                    file=sys.stderr,
                )
                return 1
            return 0

        if args.aggregate_rss_cmd:
            returncode, rss, elapsed = run_aggregate_rss_command(
                args.aggregate_rss_cmd,
                poll_interval_s=args.poll_interval_s,
            )
            summary = format_aggregate_summary(
                source=" ".join(args.aggregate_rss_cmd),
                peak_rss_mib=rss,
                max_rss_mib=args.max_rss_mib,
                elapsed_s=elapsed,
            )
            _write_summary(summary, args.summary_out)
            if returncode != 0:
                print(
                    f"aggregate RSS command failed with exit code {returncode}",
                    file=sys.stderr,
                )
                return returncode
            if rss > args.max_rss_mib:
                print(
                    f"Aggregate Peak RSS ratchet exceeded: {rss:.1f} MiB > {args.max_rss_mib:.1f} MiB",
                    file=sys.stderr,
                )
                return 1
            return 0

        if args.timings_json:
            if not args.timings_json.exists() and args.allow_missing_timings:
                return 0
            report = load_report(args.timings_json)
            source = str(args.timings_json)
        else:
            report, elapsed = run_build(args.build_cmd)
            source = f"{args.build_cmd[0]} ({elapsed:.1f}s)"
        summary = format_summary(report, source=source)
        _write_summary(summary, args.summary_out)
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
