#!/usr/bin/env python3
"""KOV-304: OBS Off vs Always-On Default vs Active Capture Cost Comparison & Safety Harness.

Reproducible, fixed-toolchain, fixed-workload benchmark and verification suite
implementing RFC 0038 / RFC 0031 cost comparison requirements:
  1. 3 OBS operating modes:
     - obs_off (`--obs=off`, zero-capture baseline, safety checks 100% preserved)
     - obs_always_on_default (`--obs=lite`, bound flight recorder, no active window)
     - obs_active_capture (`--obs=lite`, bound flight recorder + active capture window + drain + freeze)
  2. 3 explicit stress/edge sub-scenarios:
     - slow_exporter_backpressure (non-blocking bounded drop + ring conservation)
     - low_sampling_rate (1-in-N stride sampling + verified ppm/denominator accounting)
     - cancellation_storm (high-frequency task cancellation + cleanup across all 3 modes)
  3. Safety-preservation verification under `--obs=off` (positive & negative checks).
  4. Structured JSON + Markdown cost ledger with environment metadata & honest noise detection.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any


SCHEMA_VERSION = "kova.obs.cost_ledger.v1"
SUITE_DIR = Path(__file__).resolve().parent
WORKLOAD_DIR = SUITE_DIR / "workloads"
REPO_ROOT = SUITE_DIR.parents[1]

CORE_MODES = ("obs_off", "obs_always_on_default", "obs_active_capture")
LOW_SAMPLING_STRATA = (
    ("off_0pct", 0),
    ("low_1pct", 100),
    ("always_100pct", 1),
)
OBS_STRIPPED_MARKERS = (
    "kova_obs_emit_slot",
    "kova_obs_ring_freeze",
    "kova_exec_bind_worker",
)
OBS_PRESENT_MARKERS = (
    "kova_obs_ring_freeze",
    "kova_exec_bind_worker",
)

DEFAULT_CV_THRESHOLD = 0.15
DEFAULT_TAIL_CV_THRESHOLD = 0.35


def exe_path(directory: Path, stem: str) -> Path:
    suffix = ".exe" if os.name == "nt" else ""
    return directory / f"{stem}{suffix}"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1 << 16)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def probe_cmd(args: list[str], *, cwd: Path | None = None, timeout: int = 15) -> str:
    try:
        proc = subprocess.run(
            args,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unavailable"
    out = proc.stdout.strip()
    return out if proc.returncode == 0 and out else "unavailable"


def detect_kova_binary(explicit: str | None) -> Path:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        candidates.append(Path(env_bin).expanduser())
    suffix = ".exe" if os.name == "nt" else ""
    candidates.extend([
        REPO_ROOT / "build" / f"kova{suffix}",
        REPO_ROOT / "build" / "macos-arm64-release" / f"kova{suffix}",
        REPO_ROOT / "build" / "linux-x64-release" / f"kova{suffix}",
        REPO_ROOT / "build" / "windows-x64-release" / f"kova{suffix}",
    ])
    for cand in candidates:
        if cand.is_file() and (os.name == "nt" or os.access(cand, os.X_OK)):
            return cand.resolve()
    raise FileNotFoundError(
        "Unable to locate kova compiler binary; pass --kova PATH or set KOVA_BIN."
    )


def _windows_peak_rss(handle: int) -> int | None:
    if os.name != "nt":
        return None
    try:
        import ctypes

        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_uint32),
                ("PageFaultCount", ctypes.c_uint32),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        pmc = PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(pmc)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
        psapi.GetProcessMemoryInfo.restype = ctypes.c_int
        ok = psapi.GetProcessMemoryInfo(
            ctypes.c_void_p(handle), ctypes.byref(pmc), pmc.cb
        )
        if ok:
            return int(pmc.PeakWorkingSetSize)
    except Exception:
        return None
    return None


def run_timed_process(
    cmd: list[str],
    *,
    env: dict[str, str],
    cwd: Path | None = None,
    timeout: int = 240,
) -> dict[str, Any]:
    """Run a child process and collect returncode, stdout, stderr, wall_ns, and exact peak RSS."""
    t0 = time.perf_counter_ns()
    proc = subprocess.Popen(
        [str(c) for c in cmd],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []

    def _drain(stream: Any, sink: list[bytes]) -> None:
        if stream is None:
            return
        try:
            sink.append(stream.read())
        finally:
            stream.close()

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()

    peak_rss_bytes: int | None = None
    timed_out = False

    if hasattr(os, "wait4"):
        # POSIX (macOS / Linux): reap via os.wait4 to get exact child ru_maxrss.
        deadline = time.monotonic() + timeout
        rc: int | None = None
        while True:
            pid, status, rusage = os.wait4(proc.pid, os.WNOHANG)
            if pid == proc.pid:
                rc = os.waitstatus_to_exitcode(status)
                proc.returncode = rc
                raw_rss = int(rusage.ru_maxrss)
                if raw_rss > 0:
                    peak_rss_bytes = raw_rss if sys.platform == "darwin" else raw_rss * 1024
                break
            if time.monotonic() >= deadline:
                timed_out = True
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                _, status, rusage = os.wait4(proc.pid, 0)
                rc = os.waitstatus_to_exitcode(status)
                proc.returncode = rc
                break
            time.sleep(0.002)
    else:
        # Windows fallback using Popen.wait + GetProcessMemoryInfo before handle close.
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            proc.wait()
        handle = getattr(proc, "_handle", None)
        if handle is not None:
            peak_rss_bytes = _windows_peak_rss(int(handle))

    t_out.join(timeout=5)
    t_err.join(timeout=5)
    wall_ns = time.perf_counter_ns() - t0

    stdout_text = b"".join(out_chunks).decode("utf-8", errors="replace")
    stderr_text = b"".join(err_chunks).decode("utf-8", errors="replace")
    if timed_out:
        raise TimeoutError(f"Command timed out after {timeout}s: {' '.join(cmd)}")
    return {
        "returncode": int(proc.returncode if proc.returncode is not None else -1),
        "stdout": stdout_text,
        "stderr": stderr_text,
        "wall_ns": wall_ns,
        "peak_rss_bytes": peak_rss_bytes,
    }


def collect_environment_metadata(
    kova: Path, build_flags: list[str]
) -> dict[str, Any]:
    sys_name = platform.system()
    cpu_model = platform.processor() or "unknown"
    mem_bytes: int | None = None

    if sys_name == "Darwin":
        brand = probe_cmd(["sysctl", "-n", "machdep.cpu.brand_string"])
        if brand != "unavailable":
            cpu_model = brand
        mem_raw = probe_cmd(["sysctl", "-n", "hw.memsize"])
        if mem_raw.isdigit():
            mem_bytes = int(mem_raw)
    elif sys_name == "Linux":
        try:
            for line in Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="replace").splitlines():
                if line.lower().startswith("model name"):
                    cpu_model = line.split(":", 1)[1].strip()
                    break
        except OSError:
            pass
        try:
            for line in Path("/proc/meminfo").read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("MemTotal:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        mem_bytes = int(parts[1]) * 1024
                    break
        except OSError:
            pass

    git_sha = probe_cmd(["git", "rev-parse", "HEAD"], cwd=REPO_ROOT)
    git_status = probe_cmd(["git", "status", "--porcelain"], cwd=REPO_ROOT)
    git_dirty = git_status not in ("", "unavailable")

    return {
        "os_name": sys_name,
        "os_release": platform.release(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cpu_model": cpu_model,
        "logical_cpus": os.cpu_count() or 1,
        "memory_bytes": mem_bytes,
        "python_version": platform.python_version(),
        "git_head_sha": git_sha,
        "git_dirty": git_dirty,
        "kova_binary": str(kova),
        "kova_sha256": sha256_file(kova),
        "kova_version": probe_cmd([str(kova), "--version"]),
        "build_flags": list(build_flags),
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
    }


def inspect_binary_symbols(binary: Path) -> set[str] | None:
    if os.name == "nt":
        return None
    nm_bin = shutil.which("nm") or shutil.which("llvm-nm")
    if not nm_bin:
        return None
    try:
        proc = subprocess.run(
            [nm_bin, str(binary)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    found: set[str] = set()
    for match in re.finditer(r"\s_?(kova_(?:obs|exec)_[A-Za-z0-9_]+)", proc.stdout):
        found.add(match.group(1))
    return found


def build_kova_program(
    kova: Path,
    source: Path,
    output: Path,
    *,
    obs_mode: str,
    opt_flag: str,
    cache_dir: Path,
    local_cache_dir: Path,
    base_env: dict[str, str],
) -> None:
    cmd = [
        str(kova),
        "build",
        opt_flag,
        f"--obs={obs_mode}",
        "--global-cache-dir",
        str(cache_dir),
        str(source),
        "-o",
        str(output),
    ]
    env = {
        **base_env,
        "KOVA_LOCAL_CACHE_DIR": str(local_cache_dir),
        "KOVA_STD_DIR": str(REPO_ROOT / "std"),
        "KEEL_STD_DIR": str(REPO_ROOT / "std"),
        "KOVA_DAEMON": "0",
    }
    res = subprocess.run(
        cmd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=240,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"Failed to build {source.name} (--obs={obs_mode}, {opt_flag}):\n"
            f"CMD: {' '.join(cmd)}\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )


def parse_json_stdout(stdout: str, label: str) -> dict[str, Any]:
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    for line in reversed(lines):
        if line.startswith("{") and line.endswith("}"):
            return json.loads(line)
    raise ValueError(f"{label} did not emit a JSON line on stdout:\n{stdout}")


def metric_stats(values: list[float]) -> dict[str, float]:
    if not values:
        return {"median": 0.0, "mean": 0.0, "min": 0.0, "max": 0.0, "stdev": 0.0, "cv": 0.0}
    mean_v = statistics.fmean(values)
    med_v = statistics.median(values)
    min_v = min(values)
    max_v = max(values)
    if len(values) >= 2:
        sd_v = statistics.stdev(values)
        cv_v = (sd_v / mean_v) if mean_v > 0.0 else 0.0
    else:
        sd_v = 0.0
        cv_v = 0.0
    return {
        "median": float(med_v),
        "mean": float(mean_v),
        "min": float(min_v),
        "max": float(max_v),
        "stdev": float(sd_v),
        "cv": float(cv_v),
    }


def pct_delta(value: float, baseline: float) -> float | None:
    if baseline == 0.0:
        return None
    return ((value - baseline) / baseline) * 100.0


def rotated_order(items: tuple[str, ...], offset: int) -> tuple[str, ...]:
    n = len(items)
    shift = offset % n
    return items[shift:] + items[:shift]


def assess_noise(
    modes_summary: dict[str, dict[str, Any]],
    *,
    cv_threshold: float = DEFAULT_CV_THRESHOLD,
    tail_cv_threshold: float = DEFAULT_TAIL_CV_THRESHOLD,
    extra_scopes: dict[str, dict[str, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Evaluate run-to-run variance (CV) honestly and flag needs_retest if noisy."""
    noisy_metrics: list[dict[str, Any]] = []
    max_cv = 0.0

    def _check(scope: str, mode: str, metric_name: str, cv: float, thresh: float, n: int) -> None:
        nonlocal max_cv
        if n < 2:
            return
        if not math.isfinite(cv):
            return
        if cv > max_cv:
            max_cv = cv
        if cv > thresh:
            noisy_metrics.append({
                "scope": scope,
                "mode": mode,
                "metric": metric_name,
                "cv": round(cv, 6),
                "threshold": thresh,
            })

    for mode, data in modes_summary.items():
        n = int(data.get("sample_size_n", 0))
        tp_cv = float(data.get("throughput_ops_per_sec", {}).get("cv", 0.0))
        _check("core_modes", mode, "throughput_ops_per_sec", tp_cv, cv_threshold, n)
        lat = data.get("latency_ns", {})
        _check("core_modes", mode, "p50_ns", float(lat.get("p50_ns", {}).get("cv", 0.0)), cv_threshold, n)
        _check("core_modes", mode, "p99_ns", float(lat.get("p99_ns", {}).get("cv", 0.0)), tail_cv_threshold, n)

    if extra_scopes:
        for scope_name, group in extra_scopes.items():
            for mode, data in group.items():
                n = int(data.get("sample_size_n", 0))
                tp_cv = float(data.get("throughput_ops_per_sec", {}).get("cv", 0.0))
                _check(scope_name, mode, "throughput_ops_per_sec", tp_cv, cv_threshold, n)

    noise_detected = len(noisy_metrics) > 0
    return {
        "cv_threshold": cv_threshold,
        "tail_cv_threshold": tail_cv_threshold,
        "noise_detected": noise_detected,
        "needs_retest": noise_detected,
        "max_observed_cv": round(max_cv, 6),
        "noisy_metrics": noisy_metrics,
        "verdict": "needs_retest" if noise_detected else "clean",
    }


def summarize_mode_rounds(mode: str, round_records: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(round_records)
    ops_per_round = int(round_records[0]["ops"]) if n > 0 else 0
    throughputs = [float(r["throughput_ops_per_sec"]) for r in round_records]
    p50s = [float(r["p50_ns"]) for r in round_records]
    p99s = [float(r["p99_ns"]) for r in round_records]
    p999s = [float(r["p999_ns"]) for r in round_records]
    maxs = [float(r["max_ns"]) for r in round_records]
    rss_vals = [int(r["peak_rss_bytes"]) for r in round_records if r.get("peak_rss_bytes") is not None]

    emitted = int(statistics.median([int(r.get("emitted_events", 0)) for r in round_records])) if n else 0
    captured = int(statistics.median([int(r.get("captured_events", 0)) for r in round_records])) if n else 0
    exported = int(statistics.median([int(r.get("exported_events", 0)) for r in round_records])) if n else 0
    dropped = int(statistics.median([int(r.get("dropped_events", 0)) for r in round_records])) if n else 0
    drop_denom = emitted if emitted > 0 else (captured if captured > 0 else 0)
    drop_rate = (float(dropped) / float(drop_denom)) if drop_denom > 0 else 0.0
    sampling_ppm = int(round_records[-1].get("sampling_rate_ppm", 0)) if n else 0

    return {
        "mode": mode,
        "sample_size_n": n,
        "ops_per_round": ops_per_round,
        "total_ops": ops_per_round * n,
        "throughput_ops_per_sec": metric_stats(throughputs),
        "latency_ns": {
            "p50_ns": metric_stats(p50s),
            "p99_ns": metric_stats(p99s),
            "p999_ns": metric_stats(p999s),
            "max_ns": metric_stats(maxs),
        },
        "peak_rss_bytes": {
            "median": int(statistics.median(rss_vals)) if rss_vals else None,
            "max": max(rss_vals) if rss_vals else None,
            "min": min(rss_vals) if rss_vals else None,
            "samples": rss_vals,
        },
        "drop_accounting": {
            "emitted_events": emitted,
            "captured_events": captured,
            "exported_events": exported,
            "dropped_events": dropped,
            "drop_rate": drop_rate,
            "sampling_rate_ppm": sampling_ppm,
            "active_windows_opened": int(round_records[-1].get("active_windows_opened", 0)) if n else 0,
            "ring_frozen": all(bool(r.get("ring_frozen", False)) for r in round_records) if n else False,
        },
        "rounds": round_records,
    }


def attach_deltas_vs_baseline(
    modes_summary: dict[str, dict[str, Any]], baseline_key: str = "obs_off"
) -> None:
    base = modes_summary[baseline_key]
    base_tp = base["throughput_ops_per_sec"]["median"]
    base_p50 = base["latency_ns"]["p50_ns"]["median"]
    base_p99 = base["latency_ns"]["p99_ns"]["median"]
    base_p999 = base["latency_ns"]["p999_ns"]["median"]
    base_rss = base["peak_rss_bytes"]["median"]

    for key, summary in modes_summary.items():
        rss_med = summary["peak_rss_bytes"]["median"]
        summary["deltas_vs_obs_off"] = {
            "throughput_pct": 0.0 if key == baseline_key else pct_delta(summary["throughput_ops_per_sec"]["median"], base_tp),
            "p50_pct": 0.0 if key == baseline_key else pct_delta(summary["latency_ns"]["p50_ns"]["median"], base_p50),
            "p99_pct": 0.0 if key == baseline_key else pct_delta(summary["latency_ns"]["p99_ns"]["median"], base_p99),
            "p999_pct": 0.0 if key == baseline_key else pct_delta(summary["latency_ns"]["p999_ns"]["median"], base_p999),
            "peak_rss_pct": (
                0.0
                if key == baseline_key
                else (pct_delta(float(rss_med), float(base_rss)) if (rss_med is not None and base_rss) else None)
            ),
        }


def run_safety_preservation_suite(
    kova: Path,
    work_dir: Path,
    cache_dir: Path,
    local_cache_dir: Path,
    opt_flag: str,
    base_env: dict[str, str],
) -> dict[str, Any]:
    """Verify disabling OBS (`--obs=off`) NEVER disables runtime safety checks."""
    safety_bin = exe_path(work_dir, "safety_preservation_off")
    build_kova_program(
        kova,
        WORKLOAD_DIR / "safety_preservation.kova",
        safety_bin,
        obs_mode="off",
        opt_flag=opt_flag,
        cache_dir=cache_dir,
        local_cache_dir=local_cache_dir,
        base_env=base_env,
    )

    syms = inspect_binary_symbols(safety_bin)
    obs_symbols_stripped: bool | None = None
    if syms is not None:
        obs_symbols_stripped = not any(marker in syms for marker in OBS_STRIPPED_MARKERS)

    checks: list[dict[str, Any]] = []

    # 1. Positive + in-process negative safety suite under -O2 --obs=off.
    env_all = {**base_env, "KOVA_SAFETY_CASE": "all_safe_checks", "KOVA_SAFETY_IDX": "5"}
    res_all = run_timed_process([str(safety_bin)], env=env_all, cwd=work_dir)
    if res_all["returncode"] != 0:
        raise RuntimeError(
            f"Safety preservation suite failed under --obs=off (rc={res_all['returncode']}):\n"
            f"STDOUT:\n{res_all['stdout']}\nSTDERR:\n{res_all['stderr']}"
        )
    payload = parse_json_stdout(res_all["stdout"], "safety_preservation(all_safe_checks)")

    in_process_map = [
        ("bounds_in_range_positive", "positive", "bounds_positive", "valid slice/array access succeeds under --obs=off"),
        ("scope_arena_valid_positive", "positive", "arena_positive", "ScopeArena alloc/read/drop succeeds under --obs=off"),
        ("scope_arena_stale_handle_aba", "negative", "arena_stale_handle_rejected", "ScopeRef after arena.step() returns ArenaErr.StaleHandle"),
        ("scope_arena_cap_bound", "negative", "arena_cap_bound_rejected", "oversized alloc rejected by ScopeArena hard cap"),
        ("object_pool_valid_positive", "positive", "pool_positive", "ObjectPool insert/with_ref/with_mut/remove succeeds"),
        ("object_pool_borrow_conflict", "negative", "pool_borrow_conflict_rejected", "nested with_mut inside with_ref returns PoolError.BorrowConflict"),
        ("object_pool_stale_handle_aba", "negative", "pool_stale_handle_rejected", "removed+reused PoolHandle returns PoolError.StaleHandle"),
        ("task_cancel_cleanup_positive", "positive", "cancel_cleanup_positive", "TaskScope.cancel() runs errdefer & Drop once with zero double-drops"),
        ("task_cancel_propagation", "negative", "cancel_propagation_verified", "scope.join() returns Err(SpawnErr.Canceled) and is_canceled()==true"),
        ("runtime_trap_isolate_active", "negative", "runtime_trap_isolate_active", "std.err.isolate catches runtime assert trap under --obs=off"),
    ]
    for name, kind, field, detail in in_process_map:
        checks.append({
            "name": name,
            "kind": kind,
            "mode": "obs_off",
            "passed": bool(payload.get(field, False)),
            "detail": detail,
        })

    # 2. Out-of-process negative test: runtime slice OOB index MUST trap under -O2 --obs=off.
    env_slice_oob = {**base_env, "KOVA_SAFETY_CASE": "neg_slice_oob_trap", "KOVA_SAFETY_IDX": "8"}
    res_slice = run_timed_process([str(safety_bin)], env=env_slice_oob, cwd=work_dir)
    combined_slice = (res_slice["stdout"] + "\n" + res_slice["stderr"]).lower()
    slice_trapped = (
        res_slice["returncode"] != 0
        and "unreachable_oob_val=" not in res_slice["stdout"]
        and ("out of bounds" in combined_slice or "bounds" in combined_slice or res_slice["returncode"] < 0)
    )
    checks.append({
        "name": "slice_oob_runtime_trap",
        "kind": "negative",
        "mode": "obs_off",
        "passed": slice_trapped,
        "detail": f"rc={res_slice['returncode']} (must trap non-zero on OOB slice read under --obs=off)",
    })

    # 3. Out-of-process negative test: runtime fixed-array OOB write MUST trap under -O2 --obs=off.
    env_arr_oob = {**base_env, "KOVA_SAFETY_CASE": "neg_array_oob_trap", "KOVA_SAFETY_IDX": "12"}
    res_arr = run_timed_process([str(safety_bin)], env=env_arr_oob, cwd=work_dir)
    combined_arr = (res_arr["stdout"] + "\n" + res_arr["stderr"]).lower()
    arr_trapped = (
        res_arr["returncode"] != 0
        and "unreachable_arr_val=" not in res_arr["stdout"]
        and ("out of bounds" in combined_arr or "bounds" in combined_arr or res_arr["returncode"] < 0)
    )
    checks.append({
        "name": "fixed_array_oob_runtime_trap",
        "kind": "negative",
        "mode": "obs_off",
        "passed": arr_trapped,
        "detail": f"rc={res_arr['returncode']} (must trap non-zero on OOB fixed-array write under --obs=off)",
    })

    all_passed = all(c["passed"] for c in checks) and (obs_symbols_stripped is not False)
    return {
        "obs_off_verified": all_passed,
        "obs_symbols_stripped": obs_symbols_stripped,
        "passed_count": sum(1 for c in checks if c["passed"]),
        "total_count": len(checks),
        "checks": checks,
    }


def run_harness(args: argparse.Namespace) -> dict[str, Any]:
    kova = detect_kova_binary(args.kova)
    opt_flag = args.opt_level
    rounds = args.rounds
    warmup = args.warmup
    core_ops = args.ops
    slow_ops = args.slow_ops
    sample_ops = args.sample_ops
    cancel_waves = args.cancel_waves
    cancel_tasks = args.cancel_tasks_per_wave

    if args.smoke:
        rounds = args.rounds if args.rounds_explicit else 2
        warmup = args.warmup if args.warmup_explicit else 0
        core_ops = args.ops if args.ops_explicit else 400
        slow_ops = args.slow_ops if args.slow_ops_explicit else 400
        sample_ops = args.sample_ops if args.sample_ops_explicit else 500
        cancel_waves = args.cancel_waves if args.cancel_waves_explicit else 8
        cancel_tasks = args.cancel_tasks_per_wave if args.cancel_tasks_explicit else 2

    base_env = dict(os.environ)
    build_flags = [opt_flag, "--obs=off (obs_off)", "--obs=lite (obs_always_on_default, obs_active_capture)"]
    env_meta = collect_environment_metadata(kova, build_flags)

    with tempfile.TemporaryDirectory(prefix="kova_obs_cost_") as tmp_str:
        work = Path(tmp_str)
        cache_dir = work / "global_cache"
        local_cache_dir = work / "local_cache"
        ring_dir = work / "rings"
        ring_dir.mkdir(parents=True, exist_ok=True)

        # Build all fixed-toolchain binaries once.
        bin_core_off = exe_path(work, "core_obs_off")
        bin_core_obs = exe_path(work, "core_obs_lite")
        bin_slow = exe_path(work, "stress_slow_exporter")
        bin_sample = exe_path(work, "stress_low_sampling")
        bin_cancel_off = exe_path(work, "stress_cancel_off")
        bin_cancel_obs = exe_path(work, "stress_cancel_obs")

        build_kova_program(kova, WORKLOAD_DIR / "core_workload_off.kova", bin_core_off,
                           obs_mode="off", opt_flag=opt_flag, cache_dir=cache_dir,
                           local_cache_dir=local_cache_dir, base_env=base_env)
        build_kova_program(kova, WORKLOAD_DIR / "core_workload_obs.kova", bin_core_obs,
                           obs_mode="lite", opt_flag=opt_flag, cache_dir=cache_dir,
                           local_cache_dir=local_cache_dir, base_env=base_env)
        build_kova_program(kova, WORKLOAD_DIR / "stress_slow_exporter.kova", bin_slow,
                           obs_mode="lite", opt_flag=opt_flag, cache_dir=cache_dir,
                           local_cache_dir=local_cache_dir, base_env=base_env)
        build_kova_program(kova, WORKLOAD_DIR / "stress_low_sampling.kova", bin_sample,
                           obs_mode="lite", opt_flag=opt_flag, cache_dir=cache_dir,
                           local_cache_dir=local_cache_dir, base_env=base_env)
        build_kova_program(kova, WORKLOAD_DIR / "stress_cancel_storm_off.kova", bin_cancel_off,
                           obs_mode="off", opt_flag=opt_flag, cache_dir=cache_dir,
                           local_cache_dir=local_cache_dir, base_env=base_env)
        build_kova_program(kova, WORKLOAD_DIR / "stress_cancel_storm_obs.kova", bin_cancel_obs,
                           obs_mode="lite", opt_flag=opt_flag, cache_dir=cache_dir,
                           local_cache_dir=local_cache_dir, base_env=base_env)

        # Verify OBS binary symbol separation (best-effort when nm/llvm-nm exists).
        core_off_syms = inspect_binary_symbols(bin_core_off)
        core_obs_syms = inspect_binary_symbols(bin_core_obs)
        symbol_audit = {
            "nm_available": core_off_syms is not None and core_obs_syms is not None,
            "obs_off_stripped": (
                None if core_off_syms is None else not any(m in core_off_syms for m in OBS_STRIPPED_MARKERS)
            ),
            "obs_lite_present": (
                None if core_obs_syms is None else all(m in core_obs_syms for m in OBS_PRESENT_MARKERS)
            ),
        }
        if symbol_audit["obs_off_stripped"] is False:
            raise RuntimeError(f"OBS symbols unexpectedly present in --obs=off binary: {sorted(core_off_syms or ())}")
        if symbol_audit["obs_lite_present"] is False:
            raise RuntimeError(f"Expected OBS symbols missing in --obs=lite binary: {sorted(core_obs_syms or ())}")

        # ------------------------------------------------------------------
        # 1. Core 3-Mode Comparison (paired rotated schedule across rounds)
        # ------------------------------------------------------------------
        core_rounds: dict[str, list[dict[str, Any]]] = {m: [] for m in CORE_MODES}
        core_checksums: set[int] = set()

        for r_idx in range(-warmup, rounds):
            order = rotated_order(CORE_MODES, max(r_idx, 0))
            for mode in order:
                run_ring_dir = ring_dir / f"core_{mode}_{r_idx + warmup}"
                run_ring_dir.mkdir(parents=True, exist_ok=True)
                run_env = {
                    **base_env,
                    "KOVA_OBS_BENCH_OPS": str(core_ops),
                    "KOVA_OBS_RING_DIR": str(run_ring_dir),
                    "KOVA_OBS_RING_SLOTS": "4096",
                }
                if mode == "obs_off":
                    binary = bin_core_off
                elif mode == "obs_always_on_default":
                    binary = bin_core_obs
                    run_env["KOVA_OBS_BENCH_MODE"] = "always_on_default"
                else:
                    binary = bin_core_obs
                    run_env["KOVA_OBS_BENCH_MODE"] = "active_capture"

                proc = run_timed_process([str(binary)], env=run_env, cwd=work)
                if proc["returncode"] != 0:
                    raise RuntimeError(
                        f"Core workload failed ({mode}, rc={proc['returncode']}):\n"
                        f"{proc['stdout']}\n{proc['stderr']}"
                    )
                data = parse_json_stdout(proc["stdout"], f"core/{mode}")
                core_checksums.add(int(data["checksum"]))
                if r_idx < 0:
                    continue
                elapsed_ns = max(1, int(data["elapsed_ns"]))
                ops_done = int(data["ops"])
                data["round"] = r_idx + 1
                data["throughput_ops_per_sec"] = (ops_done * 1_000_000_000.0) / float(elapsed_ns)
                data["wall_ns"] = proc["wall_ns"]
                data["peak_rss_bytes"] = proc["peak_rss_bytes"]
                core_rounds[mode].append(data)

        if len(core_checksums) != 1:
            raise RuntimeError(f"Business checksum mismatch across OBS modes: {core_checksums}")

        modes_summary = {m: summarize_mode_rounds(m, core_rounds[m]) for m in CORE_MODES}
        attach_deltas_vs_baseline(modes_summary, "obs_off")

        # ------------------------------------------------------------------
        # 2. Stress Sub-Scenario A: Slow Exporter / Slow Consumer Backpressure
        # ------------------------------------------------------------------
        slow_rounds: list[dict[str, Any]] = []
        slow_checksums: set[int] = set()
        for r_idx in range(-warmup, rounds):
            run_env = {
                **base_env,
                "KOVA_OBS_STRESS_OPS": str(slow_ops),
                "KOVA_OBS_SLOW_CHAN_CAP": "16",
                "KOVA_OBS_SLOW_DRAIN_EVERY": "128",
                "KOVA_OBS_SLOW_BURN": "1500",
            }
            proc = run_timed_process([str(bin_slow)], env=run_env, cwd=work)
            if proc["returncode"] != 0:
                raise RuntimeError(f"Slow exporter scenario failed (rc={proc['returncode']}):\n{proc['stderr']}")
            data = parse_json_stdout(proc["stdout"], "stress/slow_exporter")
            slow_checksums.add(int(data["checksum"]))
            if not data.get("ring_conserved", False):
                raise RuntimeError(f"ObsEventRing conservation violated in slow exporter scenario: {data}")
            if not data.get("non_blocking_bounded_drop", False) or int(data.get("dropped_events", 0)) <= 0:
                raise RuntimeError(f"Expected non-blocking bounded drops in slow exporter scenario: {data}")
            if r_idx < 0:
                continue
            hot_ns = max(1, int(data["elapsed_ns"]))
            data["round"] = r_idx + 1
            data["throughput_ops_per_sec"] = (int(data["ops"]) * 1_000_000_000.0) / float(hot_ns)
            data["wall_ns"] = proc["wall_ns"]
            data["peak_rss_bytes"] = proc["peak_rss_bytes"]
            slow_rounds.append(data)

        if len(slow_checksums) != 1:
            raise RuntimeError(f"Checksum mismatch in slow exporter stress runs: {slow_checksums}")
        slow_summary = summarize_mode_rounds("slow_exporter_backpressure", slow_rounds)
        slow_summary["ring_conserved"] = all(bool(r["ring_conserved"]) for r in slow_rounds)
        slow_summary["non_blocking_bounded_drop"] = all(bool(r["non_blocking_bounded_drop"]) for r in slow_rounds)
        slow_summary["channel_capacity"] = int(slow_rounds[-1]["channel_capacity"])
        slow_summary["drain_elapsed_ns_median"] = float(
            statistics.median([int(r["drain_elapsed_ns"]) for r in slow_rounds])
        )

        # ------------------------------------------------------------------
        # 3. Stress Sub-Scenario B: Low Sampling Rate Accounting & Cost
        # ------------------------------------------------------------------
        sample_rounds: dict[str, list[dict[str, Any]]] = {name: [] for name, _ in LOW_SAMPLING_STRATA}
        sample_checksums: set[int] = set()
        for r_idx in range(-warmup, rounds):
            strata_names = tuple(name for name, _ in LOW_SAMPLING_STRATA)
            stride_map = dict(LOW_SAMPLING_STRATA)
            for stratum in rotated_order(strata_names, max(r_idx, 0)):
                stride = stride_map[stratum]
                run_env = {
                    **base_env,
                    "KOVA_OBS_STRESS_OPS": str(sample_ops),
                    "KOVA_OBS_SAMPLE_STRIDE": str(stride),
                }
                proc = run_timed_process([str(bin_sample)], env=run_env, cwd=work)
                if proc["returncode"] != 0:
                    raise RuntimeError(f"Low sampling scenario failed ({stratum}, rc={proc['returncode']}):\n{proc['stderr']}")
                data = parse_json_stdout(proc["stdout"], f"stress/low_sampling/{stratum}")
                sample_checksums.add(int(data["checksum"]))
                ops_done = int(data["ops"])
                admitted = int(data["admitted_count"])
                suppressed = int(data["suppressed_count"])
                denom = int(data["drop_denominator"])
                if admitted + suppressed != ops_done or denom != ops_done:
                    raise RuntimeError(f"Sampling accounting mismatch for {stratum}: {data}")
                if stride == 0:
                    if int(data["sampling_rate_ppm"]) != 0 or admitted != 0:
                        raise RuntimeError(f"Expected 0% sampling for stride=0: {data}")
                elif stride == 1:
                    if int(data["sampling_rate_ppm"]) != 1_000_000 or admitted != ops_done:
                        raise RuntimeError(f"Expected 100% sampling for stride=1: {data}")
                else:
                    expected_ppm = 1_000_000 // stride
                    expected_admitted = (ops_done + stride - 1) // stride
                    if int(data["sampling_rate_ppm"]) != expected_ppm or int(data["sample_denominator"]) != stride:
                        raise RuntimeError(f"Configured sample rate mismatch for stride={stride}: {data}")
                    if admitted != expected_admitted:
                        raise RuntimeError(
                            f"Observed admitted_count {admitted} != expected {expected_admitted} for stride={stride}"
                        )
                if r_idx < 0:
                    continue
                elapsed_ns = max(1, int(data["elapsed_ns"]))
                data["round"] = r_idx + 1
                data["throughput_ops_per_sec"] = (ops_done * 1_000_000_000.0) / float(elapsed_ns)
                data["observed_sample_rate"] = float(admitted) / float(ops_done)
                data["wall_ns"] = proc["wall_ns"]
                data["peak_rss_bytes"] = proc["peak_rss_bytes"]
                sample_rounds[stratum].append(data)

        if len(sample_checksums) != 1:
            raise RuntimeError(f"Business checksum mismatch across low-sampling strata: {sample_checksums}")

        low_sampling_summary: dict[str, dict[str, Any]] = {}
        for stratum, stride in LOW_SAMPLING_STRATA:
            summary = summarize_mode_rounds(stratum, sample_rounds[stratum])
            last = sample_rounds[stratum][-1]
            summary["stride"] = stride
            summary["effective_epoch"] = int(last["effective_epoch"])
            summary["sampling_rate_ppm"] = int(last["sampling_rate_ppm"])
            summary["sample_denominator"] = int(last["sample_denominator"])
            summary["drop_denominator"] = int(last["drop_denominator"])
            summary["admitted_count"] = int(last["admitted_count"])
            summary["suppressed_count"] = int(last["suppressed_count"])
            summary["observed_sample_rate"] = float(last["observed_sample_rate"])
            low_sampling_summary[stratum] = summary
        attach_deltas_vs_baseline(low_sampling_summary, "off_0pct")

        # ------------------------------------------------------------------
        # 4. Stress Sub-Scenario C: Cancellation Storm Pressure (all 3 modes)
        # ------------------------------------------------------------------
        cancel_rounds: dict[str, list[dict[str, Any]]] = {m: [] for m in CORE_MODES}
        expected_tasks = cancel_waves * cancel_tasks
        for r_idx in range(-warmup, rounds):
            for mode in rotated_order(CORE_MODES, max(r_idx, 0)):
                run_ring_dir = ring_dir / f"cancel_{mode}_{r_idx + warmup}"
                run_ring_dir.mkdir(parents=True, exist_ok=True)
                run_env = {
                    **base_env,
                    "KOVA_OBS_CANCEL_WAVES": str(cancel_waves),
                    "KOVA_OBS_CANCEL_TASKS_PER_WAVE": str(cancel_tasks),
                    "KOVA_OBS_RING_DIR": str(run_ring_dir),
                    "KOVA_OBS_RING_SLOTS": "4096",
                }
                if mode == "obs_off":
                    binary = bin_cancel_off
                elif mode == "obs_always_on_default":
                    binary = bin_cancel_obs
                    run_env["KOVA_OBS_BENCH_MODE"] = "always_on_default"
                else:
                    binary = bin_cancel_obs
                    run_env["KOVA_OBS_BENCH_MODE"] = "active_capture"

                proc = run_timed_process([str(binary)], env=run_env, cwd=work)
                if proc["returncode"] != 0:
                    raise RuntimeError(
                        f"Cancellation storm failed ({mode}, rc={proc['returncode']}):\n"
                        f"{proc['stdout']}\n{proc['stderr']}"
                    )
                data = parse_json_stdout(proc["stdout"], f"stress/cancellation_storm/{mode}")
                if (
                    int(data["created"]) != expected_tasks
                    or int(data["dropped"]) != expected_tasks
                    or int(data["double_drops"]) != 0
                    or int(data["errdefer_hits"]) != expected_tasks
                    or int(data["canceled_tasks"]) != expected_tasks
                ):
                    raise RuntimeError(f"Cancellation cleanup invariant failed ({mode}): {data}")
                if r_idx < 0:
                    continue
                elapsed_ns = max(1, int(data["elapsed_ns"]))
                data["round"] = r_idx + 1
                data["throughput_ops_per_sec"] = (expected_tasks * 1_000_000_000.0) / float(elapsed_ns)
                data["wall_ns"] = proc["wall_ns"]
                data["peak_rss_bytes"] = proc["peak_rss_bytes"]
                cancel_rounds[mode].append(data)

        cancel_summary: dict[str, dict[str, Any]] = {}
        for mode in CORE_MODES:
            summary = summarize_mode_rounds(mode, cancel_rounds[mode])
            last = cancel_rounds[mode][-1]
            summary["cleanup_audit"] = {
                "waves": int(last["waves"]),
                "tasks_per_wave": int(last["tasks_per_wave"]),
                "created": int(last["created"]),
                "dropped": int(last["dropped"]),
                "double_drops": int(last["double_drops"]),
                "errdefer_hits": int(last["errdefer_hits"]),
                "canceled_tasks": int(last["canceled_tasks"]),
                "clean_resource_cleanup": True,
            }
            cancel_summary[mode] = summary
        attach_deltas_vs_baseline(cancel_summary, "obs_off")

        # ------------------------------------------------------------------
        # 5. Safety-Preservation Verification under `--obs=off`
        # ------------------------------------------------------------------
        if args.skip_safety:
            safety_report = {
                "obs_off_verified": None,
                "obs_symbols_stripped": None,
                "passed_count": 0,
                "total_count": 0,
                "checks": [],
                "skipped": True,
            }
        else:
            safety_report = run_safety_preservation_suite(
                kova, work, cache_dir, local_cache_dir, opt_flag, base_env
            )
            if not safety_report["obs_off_verified"]:
                raise RuntimeError(
                    f"Safety-preservation invariant failed under --obs=off:\n"
                    f"{json.dumps(safety_report, indent=2)}"
                )

    noise = assess_noise(
        modes_summary,
        cv_threshold=args.cv_threshold,
        tail_cv_threshold=args.tail_cv_threshold,
        extra_scopes={
            "slow_exporter_backpressure": {"slow_exporter": slow_summary},
            "low_sampling_rate": low_sampling_summary,
            "cancellation_storm": cancel_summary,
        },
    )

    ledger: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "issue": "KOV-304",
        "rfcs": ["RFC-0038", "RFC-0031"],
        "environment": env_meta,
        "config": {
            "rounds": rounds,
            "warmup_rounds": warmup,
            "ops_per_round": core_ops,
            "slow_exporter_ops": slow_ops,
            "low_sampling_ops": sample_ops,
            "cancel_waves": cancel_waves,
            "cancel_tasks_per_wave": cancel_tasks,
            "opt_level": opt_flag,
            "cv_threshold": args.cv_threshold,
            "tail_cv_threshold": args.tail_cv_threshold,
            "smoke": bool(args.smoke),
        },
        "symbol_audit": symbol_audit,
        "core_checksum": next(iter(core_checksums)),
        "modes": modes_summary,
        "stress_scenarios": {
            "slow_exporter_backpressure": slow_summary,
            "low_sampling_rate": low_sampling_summary,
            "cancellation_storm": cancel_summary,
        },
        "safety_preservation": safety_report,
        "noise_assessment": noise,
    }
    return ledger


def _fmt_num(val: float | int | None, digits: int = 1) -> str:
    if val is None:
        return "n/a"
    if isinstance(val, int):
        return f"{val:,}"
    return f"{val:,.{digits}f}"


def _fmt_pct(val: float | None) -> str:
    if val is None:
        return "n/a"
    return f"{val:+.2f}%"


def _fmt_rss(val: int | None) -> str:
    if val is None:
        return "n/a"
    return f"{val / (1024 * 1024):.2f} MiB ({val:,} B)"


def render_markdown_ledger(ledger: dict[str, Any]) -> str:
    env = ledger["environment"]
    cfg = ledger["config"]
    noise = ledger["noise_assessment"]
    modes = ledger["modes"]
    stress = ledger["stress_scenarios"]
    safety = ledger["safety_preservation"]

    lines: list[str] = []
    lines.append("# KOV-304 OBS Cost Comparison & Safety-Preservation Ledger")
    lines.append("")
    verdict_banner = (
        f"**NEEDS RETEST (`noise_detected=true`, max CV={noise['max_observed_cv']:.4f})**"
        if noise["needs_retest"]
        else f"**CLEAN (`noise_detected=false`, max CV={noise['max_observed_cv']:.4f})**"
    )
    lines.append(f"- **Schema**: `{ledger['schema_version']}`")
    lines.append(f"- **Noise Verdict**: {verdict_banner}")
    lines.append(f"- **Sample Size `N`**: {cfg['rounds']} measured rounds ({cfg['warmup_rounds']} warmup, {cfg['ops_per_round']:,} ops/round)")
    lines.append("")

    lines.append("## 1. Environment Metadata")
    lines.append("")
    lines.append("| Field | Value |")
    lines.append("| :--- | :--- |")
    lines.append(f"| OS / Arch | `{env['os_name']} {env['os_release']} ({env['machine']})` |")
    lines.append(f"| CPU | `{env['cpu_model']}` ({env['logical_cpus']} logical CPUs) |")
    lines.append(f"| Memory | `{_fmt_rss(env['memory_bytes'])}` |")
    lines.append(f"| Git Commit | `{env['git_head_sha']}` (dirty=`{env['git_dirty']}`) |")
    lines.append(f"| Kova Binary SHA-256 | `{env['kova_sha256']}` |")
    lines.append(f"| Build Flags | `{', '.join(env['build_flags'])}` |")
    lines.append(f"| Timestamp (UTC) | `{env['timestamp_utc']}` |")
    lines.append("")

    lines.append("## 2. Core 3-Mode Comparison (`obs_off` vs `obs_always_on_default` vs `obs_active_capture`)")
    lines.append("")
    lines.append("| Mode | N | Throughput (ops/s) | Delta vs Off | p50 (ns) | p99 (ns) | p99.9 (ns) | Peak RSS | Drop Rate | CV (tp) |")
    lines.append("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for mode in CORE_MODES:
        m = modes[mode]
        d = m["deltas_vs_obs_off"]
        lat = m["latency_ns"]
        drop = m["drop_accounting"]
        lines.append(
            f"| `{mode}` | {m['sample_size_n']} | {_fmt_num(m['throughput_ops_per_sec']['median'], 1)} | "
            f"{_fmt_pct(d['throughput_pct'])} | {_fmt_num(lat['p50_ns']['median'], 0)} | "
            f"{_fmt_num(lat['p99_ns']['median'], 0)} | {_fmt_num(lat['p999_ns']['median'], 0)} | "
            f"{_fmt_rss(m['peak_rss_bytes']['median'])} | {drop['drop_rate'] * 100:.2f}% ({drop['dropped_events']}/{drop['emitted_events']}) | "
            f"{m['throughput_ops_per_sec']['cv'] * 100:.2f}% |"
        )
    lines.append("")

    lines.append("## 3. Stress & Edge Sub-Scenarios")
    lines.append("")

    # 3.1 Slow Exporter Backpressure
    slow = stress["slow_exporter_backpressure"]
    s_lat = slow["latency_ns"]
    s_drop = slow["drop_accounting"]
    lines.append("### 3.1 Slow Exporter / Slow Consumer Backpressure")
    lines.append("")
    lines.append("| Metric | Value |")
    lines.append("| :--- | :--- |")
    lines.append(f"| Sample Size `N` | {slow['sample_size_n']} rounds x {slow['ops_per_round']:,} ops (channel cap={slow['channel_capacity']}) |")
    lines.append(f"| Hot-Path Throughput | {_fmt_num(slow['throughput_ops_per_sec']['median'], 1)} ops/s |")
    lines.append(f"| Hot-Path Tail Latency | p50={_fmt_num(s_lat['p50_ns']['median'], 0)} ns, p99={_fmt_num(s_lat['p99_ns']['median'], 0)} ns, p99.9={_fmt_num(s_lat['p999_ns']['median'], 0)} ns |")
    lines.append(f"| Peak RSS | {_fmt_rss(slow['peak_rss_bytes']['median'])} |")
    lines.append(f"| Drop Accounting | emitted={s_drop['emitted_events']}, exported={s_drop['exported_events']}, dropped={s_drop['dropped_events']}, drop_rate={s_drop['drop_rate'] * 100:.2f}% |")
    lines.append(f"| Non-Blocking Bounded Drop & Ring Conservation | `non_blocking={slow['non_blocking_bounded_drop']}`, `ring_conserved={slow['ring_conserved']}` |")
    lines.append("")

    # 3.2 Low Sampling Rate
    lines.append("### 3.2 Low Sampling Rate Accounting & Overhead")
    lines.append("")
    lines.append("| Stratum | Stride | Configured PPM | Admitted / Total | Observed Rate | Throughput (ops/s) | p50 (ns) | p99 (ns) | p99.9 (ns) | Peak RSS |")
    lines.append("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for stratum, _ in LOW_SAMPLING_STRATA:
        ls = stress["low_sampling_rate"][stratum]
        lat = ls["latency_ns"]
        lines.append(
            f"| `{stratum}` | {ls['stride']} | {ls['sampling_rate_ppm']:,} | "
            f"{ls['admitted_count']:,} / {ls['drop_denominator']:,} | {ls['observed_sample_rate'] * 100:.2f}% | "
            f"{_fmt_num(ls['throughput_ops_per_sec']['median'], 1)} | {_fmt_num(lat['p50_ns']['median'], 0)} | "
            f"{_fmt_num(lat['p99_ns']['median'], 0)} | {_fmt_num(lat['p999_ns']['median'], 0)} | "
            f"{_fmt_rss(ls['peak_rss_bytes']['median'])} |"
        )
    lines.append("")

    # 3.3 Cancellation Storm
    lines.append("### 3.3 Cancellation Storm Pressure")
    lines.append("")
    lines.append("| Mode | N | Tasks/s | Delta vs Off | Wave p50 (ns) | Wave p99 (ns) | Wave p99.9 (ns) | Peak RSS | Cleanup (created/dropped/double) |")
    lines.append("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |")
    for mode in CORE_MODES:
        cs = stress["cancellation_storm"][mode]
        lat = cs["latency_ns"]
        ca = cs["cleanup_audit"]
        lines.append(
            f"| `{mode}` | {cs['sample_size_n']} | {_fmt_num(cs['throughput_ops_per_sec']['median'], 1)} | "
            f"{_fmt_pct(cs['deltas_vs_obs_off']['throughput_pct'])} | {_fmt_num(lat['p50_ns']['median'], 0)} | "
            f"{_fmt_num(lat['p99_ns']['median'], 0)} | {_fmt_num(lat['p999_ns']['median'], 0)} | "
            f"{_fmt_rss(cs['peak_rss_bytes']['median'])} | `{ca['created']}/{ca['dropped']}/{ca['double_drops']}` |"
        )
    lines.append("")

    # 4. Safety-Preservation under OBS Off
    lines.append("## 4. Safety-Preservation Under OBS Off (`--obs=off`)")
    lines.append("")
    lines.append(
        f"- **Verified**: `{safety.get('obs_off_verified')}` "
        f"({safety.get('passed_count', 0)}/{safety.get('total_count', 0)} checks passed; "
        f"`obs_symbols_stripped={safety.get('obs_symbols_stripped')}`)"
    )
    lines.append("")
    if safety.get("checks"):
        lines.append("| Check | Kind | Passed | Detail |")
        lines.append("| :--- | :--- | :---: | :--- |")
        for chk in safety["checks"]:
            mark = "PASS" if chk["passed"] else "FAIL"
            lines.append(f"| `{chk['name']}` | `{chk['kind']}` | {mark} | {chk['detail']} |")
        lines.append("")

    # 5. Honest Noise Assessment
    lines.append("## 5. Honest Noise Assessment")
    lines.append("")
    lines.append(
        f"- `noise_detected`: `{noise['noise_detected']}`, `needs_retest`: `{noise['needs_retest']}`, "
        f"`cv_threshold`: `{noise['cv_threshold']}`, `tail_cv_threshold`: `{noise['tail_cv_threshold']}`, "
        f"`max_observed_cv`: `{noise['max_observed_cv']}`"
    )
    if noise["noisy_metrics"]:
        lines.append("")
        lines.append("| Scope | Mode | Metric | Observed CV | Threshold |")
        lines.append("| :--- | :--- | :--- | ---: | ---: |")
        for nm in noise["noisy_metrics"]:
            lines.append(
                f"| `{nm['scope']}` | `{nm['mode']}` | `{nm['metric']}` | "
                f"{nm['cv'] * 100:.2f}% | {nm['threshold'] * 100:.2f}% |"
            )
    lines.append("")
    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="KOV-304 OBS 3-mode cost comparison & safety-preservation harness")
    p.add_argument("--kova", default=None, help="Path to kova compiler binary (default: KOVA_BIN or build/kova)")
    p.add_argument("--out-dir", required=True, help="Directory to write obs_cost_ledger.json and obs_cost_ledger.md")
    p.add_argument("--rounds", type=int, default=6, help="Measured rounds per mode (default: 6; smoke: 2)")
    p.add_argument("--warmup", type=int, default=1, help="Warmup rounds per mode (default: 1; smoke: 0)")
    p.add_argument("--ops", type=int, default=2500, help="Core workload operations per round (default: 2500; smoke: 400)")
    p.add_argument("--slow-ops", type=int, default=2000, help="Slow-exporter stress ops per round (default: 2000; smoke: 400)")
    p.add_argument("--sample-ops", type=int, default=2500, help="Low-sampling stress ops per round (default: 2500; smoke: 500)")
    p.add_argument("--cancel-waves", type=int, default=24, help="Cancellation storm waves per round")
    p.add_argument("--cancel-tasks-per-wave", type=int, default=4, help="Tasks per cancellation storm wave")
    p.add_argument("--opt-level", default="-O2", help="Compiler optimization flag (default: -O2)")
    p.add_argument("--cv-threshold", type=float, default=DEFAULT_CV_THRESHOLD, help="CV threshold for core metrics (default: 0.15)")
    p.add_argument("--tail-cv-threshold", type=float, default=DEFAULT_TAIL_CV_THRESHOLD, help="CV threshold for tail metrics (default: 0.35)")
    p.add_argument("--smoke", action="store_true", help="Fast deterministic E2E mode suitable for CTest")
    p.add_argument("--skip-safety", action="store_true", help="Skip OBS-off safety-preservation checks")
    p.add_argument("--fail-on-noise", action="store_true", help="Exit non-zero if noise_detected is true")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(raw_argv)
    args.rounds_explicit = any(a == "--rounds" or a.startswith("--rounds=") for a in raw_argv)
    args.warmup_explicit = any(a == "--warmup" or a.startswith("--warmup=") for a in raw_argv)
    args.ops_explicit = any(a == "--ops" or a.startswith("--ops=") for a in raw_argv)
    args.slow_ops_explicit = any(a == "--slow-ops" or a.startswith("--slow-ops=") for a in raw_argv)
    args.sample_ops_explicit = any(a == "--sample-ops" or a.startswith("--sample-ops=") for a in raw_argv)
    args.cancel_waves_explicit = any(a == "--cancel-waves" or a.startswith("--cancel-waves=") for a in raw_argv)
    args.cancel_tasks_explicit = any(
        a == "--cancel-tasks-per-wave" or a.startswith("--cancel-tasks-per-wave=") for a in raw_argv
    )

    out_dir = Path(args.out_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    ledger = run_harness(args)
    json_path = out_dir / "obs_cost_ledger.json"
    md_path = out_dir / "obs_cost_ledger.md"

    json_path.write_text(json.dumps(ledger, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    md_path.write_text(render_markdown_ledger(ledger), encoding="utf-8")

    noise = ledger["noise_assessment"]
    print(
        f"[KOV-304] wrote {json_path} and {md_path} | "
        f"verdict={noise['verdict']} (needs_retest={noise['needs_retest']}, max_cv={noise['max_observed_cv']:.4f}) | "
        f"safety_obs_off={ledger['safety_preservation']['obs_off_verified']}"
    )
    if args.fail_on_noise and noise["needs_retest"]:
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
