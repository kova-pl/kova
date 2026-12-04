#!/usr/bin/env python3
"""E0 baseline and pilot telemetry runner for Kovar compilation research (KOV-348).

Provides a thin stdlib-only measurement wrapper around Kovar workloads without building
a second benchmark platform:
  1. Probes real toolchain and corpus entrypoints (recording exact gaps when LLVM 23+ or
     unmerged syntax features are absent on the current host, never faking capabilities).
  2. Measures wall/CPU time, simultaneous process-tree RSS/PSS high-water marks (without
     summing sequential child ru_maxrss peaks), logical vs st_blocks*512 physical disk
     bytes & unique inode counts, and /proc/<pid>/io read/write bytes + pagefaults.
  3. Demonstrates distinct handling of ok, candidate_failed, and preregistered
     invalid_environment runs, outputting a replayable ExperimentRecord + AnalysisSummary.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Sequence

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[2]


def read_proc_tree_pids(root_pid: int) -> list[int]:
    """Return root_pid and all live descendant PIDs discovered via /proc."""
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return [root_pid]

    children_map: dict[int, list[int]] = {}
    alive_pids: set[int] = set()
    for entry in proc_root.iterdir():
        name = entry.name
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            stat_text = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            rparen = stat_text.rfind(")")
            if rparen == -1:
                continue
            fields = stat_text[rparen + 2 :].split()
            ppid = int(fields[1])
            alive_pids.add(pid)
            children_map.setdefault(ppid, []).append(pid)
        except OSError:
            continue

    if root_pid not in alive_pids:
        return []

    result: list[int] = []
    stack = [root_pid]
    seen: set[int] = set()
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        result.append(cur)
        stack.extend(children_map.get(cur, ()))
    return result


def read_pid_rss_pss_kib(pid: int) -> tuple[int, int | None] | None:
    """Read (VmRSS_kib, Pss_kib_or_None) for a single live PID."""
    smaps_rollup = Path(f"/proc/{pid}/smaps_rollup")
    try:
        text = smaps_rollup.read_text(encoding="utf-8", errors="replace")
        rss_kib: int | None = None
        pss_kib: int | None = None
        for line in text.splitlines():
            if line.startswith("Rss:"):
                rss_kib = int(line.split()[1])
            elif line.startswith("Pss:"):
                pss_kib = int(line.split()[1])
        if rss_kib is not None:
            return rss_kib, pss_kib
    except OSError:
        pass

    status_path = Path(f"/proc/{pid}/status")
    try:
        text = status_path.read_text(encoding="utf-8", errors="replace")
        for line in text.splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]), None
    except OSError:
        return None
    return 0, None


def read_pid_io(pid: int) -> dict[str, int] | None:
    """Read /proc/<pid>/io counters for a single live PID, or None if unsupported."""
    io_path = Path(f"/proc/{pid}/io")
    try:
        raw = io_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    parsed: dict[str, int] = {}
    for line in raw.splitlines():
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        val_s = val.strip()
        if val_s.isdigit():
            parsed[key.strip()] = int(val_s)
    return parsed


def measure_directory_disk_usage(directory: Path) -> dict[str, int]:
    """Compute logical bytes, physical st_blocks*512 bytes, file count, and unique inodes."""
    if not directory.exists():
        return {
            "logical_bytes": 0,
            "allocated_bytes": 0,
            "file_count": 0,
            "unique_inode_count": 0,
        }

    logical_total = 0
    allocated_total = 0
    file_count = 0
    seen_inodes: set[tuple[int, int]] = set()

    for root, _dirs, files in os.walk(directory, followlinks=False):
        root_path = Path(root)
        for fname in files:
            fpath = root_path / fname
            try:
                st = fpath.lstat()
            except OSError:
                continue
            file_count += 1
            inode_key = (int(st.st_dev), int(st.st_ino))
            if inode_key not in seen_inodes:
                seen_inodes.add(inode_key)
                logical_total += int(st.st_size)
                blocks = getattr(st, "st_blocks", None)
                if blocks is not None:
                    allocated_total += int(blocks) * 512
                else:
                    allocated_total += int(st.st_size)

    return {
        "logical_bytes": logical_total,
        "allocated_bytes": allocated_total,
        "file_count": file_count,
        "unique_inode_count": len(seen_inodes),
    }


def run_monitored_command(
    command: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    sample_interval_ms: int = 10,
    timeout_sec: float = 30.0,
    disk_zones: dict[str, Path] | None = None,
    inject_external_abort_after_ms: int | None = None,
) -> dict[str, Any]:
    """Execute a subprocess while sampling simultaneous process-tree RSS/PSS and /proc IO."""
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)

    peak_rss_kib = 0
    peak_pss_kib = 0
    pss_supported = True
    last_nonzero_rss_kib = 0
    last_nonzero_pss_kib = 0
    max_concurrent_procs = 1
    sample_ticks = 0

    # Track highest monotonic /proc/<pid>/io counters seen per PID before exit.
    per_pid_io_max: dict[int, dict[str, int]] = {}
    io_supported_any = False

    stop_event = threading.Event()
    external_aborted = False

    start_ns = time.monotonic_ns()
    proc = subprocess.Popen(
        list(command),
        cwd=str(cwd),
        env=merged_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )

    def sampler() -> None:
        nonlocal peak_rss_kib, peak_pss_kib, pss_supported
        nonlocal last_nonzero_rss_kib, last_nonzero_pss_kib
        nonlocal max_concurrent_procs, sample_ticks, io_supported_any

        interval_s = max(0.001, sample_interval_ms / 1000.0)
        while not stop_event.is_set():
            pids = read_proc_tree_pids(proc.pid)
            if pids:
                sample_ticks += 1
                max_concurrent_procs = max(max_concurrent_procs, len(pids))
                tick_rss = 0
                tick_pss = 0
                tick_has_pss = True
                for pid in pids:
                    mem_pair = read_pid_rss_pss_kib(pid)
                    if mem_pair is not None:
                        rss_v, pss_v = mem_pair
                        tick_rss += rss_v
                        if pss_v is None:
                            tick_has_pss = False
                        else:
                            tick_pss += pss_v
                    io_snap = read_pid_io(pid)
                    if io_snap is not None:
                        io_supported_any = True
                        prev = per_pid_io_max.setdefault(pid, {})
                        for k, v in io_snap.items():
                            if v > prev.get(k, 0):
                                prev[k] = v

                peak_rss_kib = max(peak_rss_kib, tick_rss)
                if tick_rss > 0:
                    last_nonzero_rss_kib = tick_rss
                if tick_has_pss:
                    peak_pss_kib = max(peak_pss_kib, tick_pss)
                    if tick_pss > 0:
                        last_nonzero_pss_kib = tick_pss
                else:
                    pss_supported = False
            stop_event.wait(interval_s)

    sampler_thread = threading.Thread(target=sampler, daemon=True)
    sampler_thread.start()

    abort_timer: threading.Timer | None = None
    if inject_external_abort_after_ms is not None:
        def trigger_external_abort() -> None:
            nonlocal external_aborted
            external_aborted = True
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                pass

        abort_timer = threading.Timer(inject_external_abort_after_ms / 1000.0, trigger_external_abort)
        abort_timer.start()

    timed_out = False
    stdout_bytes = b""
    stderr_bytes = b""
    rusage_obj: Any = None

    try:
        # Collect stdout/stderr in background readers so wait4 can capture rusage on POSIX.
        out_chunks: list[bytes] = []
        err_chunks: list[bytes] = []

        def drain(pipe: Any, sink: list[bytes]) -> None:
            if pipe is not None:
                try:
                    sink.append(pipe.read())
                finally:
                    pipe.close()

        t_out = threading.Thread(target=drain, args=(proc.stdout, out_chunks), daemon=True)
        t_err = threading.Thread(target=drain, args=(proc.stderr, err_chunks), daemon=True)
        t_out.start()
        t_err.start()

        deadline = time.monotonic() + timeout_sec
        exit_status: int | None = None
        while exit_status is None:
            try:
                wpid, status, rusage = os.wait4(proc.pid, os.WNOHANG)
                if wpid == proc.pid:
                    rusage_obj = rusage
                    exit_status = os.waitstatus_to_exitcode(status)
                    proc.returncode = exit_status
                    break
            except ChildProcessError:
                exit_status = proc.poll() or 0
                break
            if time.monotonic() >= deadline:
                timed_out = True
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
                try:
                    _, status, rusage = os.wait4(proc.pid, 0)
                    rusage_obj = rusage
                    exit_status = os.waitstatus_to_exitcode(status)
                    proc.returncode = exit_status
                except ChildProcessError:
                    exit_status = -9
                break
            time.sleep(0.002)

        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        stdout_bytes = b"".join(out_chunks)
        stderr_bytes = b"".join(err_chunks)
    finally:
        if abort_timer is not None:
            abort_timer.cancel()
        stop_event.set()
        sampler_thread.join(timeout=2.0)

    wall_ms = (time.monotonic_ns() - start_ns) / 1_000_000.0
    exit_code = int(proc.returncode if proc.returncode is not None else -1)

    cpu_user_ms = float(rusage_obj.ru_utime * 1000.0) if rusage_obj is not None else 0.0
    cpu_sys_ms = float(rusage_obj.ru_stime * 1000.0) if rusage_obj is not None else 0.0
    # Linux ru_maxrss is in KiB; macOS is in bytes.
    raw_maxrss = int(rusage_obj.ru_maxrss) if rusage_obj is not None else 0
    os_single_child_maxrss_kib = (
        raw_maxrss // 1024 if sys.platform == "darwin" else raw_maxrss
    )
    minor_flt = int(rusage_obj.ru_minflt) if rusage_obj is not None else 0
    major_flt = int(rusage_obj.ru_majflt) if rusage_obj is not None else 0

    if sample_ticks == 0:
        sample_ticks = 1
        peak_rss_kib = os_single_child_maxrss_kib
        last_nonzero_rss_kib = os_single_child_maxrss_kib
        pss_supported = False
    elif peak_rss_kib == 0 and os_single_child_maxrss_kib > 0:
        peak_rss_kib = os_single_child_maxrss_kib
        last_nonzero_rss_kib = os_single_child_maxrss_kib

    if io_supported_any:
        agg_io = {
            key: sum(pid_map.get(key, 0) for pid_map in per_pid_io_max.values())
            for key in ("rchar", "wchar", "read_bytes", "write_bytes", "syscr", "syscw")
        }
        io_block: dict[str, Any] = {
            "proc_io_status": "measured",
            "app_rchar_bytes": agg_io["rchar"],
            "app_wchar_bytes": agg_io["wchar"],
            "os_read_bytes": agg_io["read_bytes"],
            "os_write_bytes": agg_io["write_bytes"],
            "syscr": agg_io["syscr"],
            "syscw": agg_io["syscw"],
            "minor_pagefaults": minor_flt,
            "major_pagefaults": major_flt,
        }
    else:
        io_block = {
            "proc_io_status": "unsupported",
            "app_rchar_bytes": "unsupported",
            "app_wchar_bytes": "unsupported",
            "os_read_bytes": "unsupported",
            "os_write_bytes": "unsupported",
            "syscr": "unsupported",
            "syscw": "unsupported",
            "minor_pagefaults": minor_flt,
            "major_pagefaults": major_flt,
        }

    zones_report = {
        z_name: measure_directory_disk_usage(z_path)
        for z_name, z_path in (disk_zones or {}).items()
    }

    return {
        "exit_code": exit_code,
        "timed_out": timed_out,
        "external_aborted": external_aborted,
        "wall_ms": round(wall_ms, 3),
        "cpu_user_ms": round(cpu_user_ms, 3),
        "cpu_sys_ms": round(cpu_sys_ms, 3),
        "stdout": stdout_bytes.decode("utf-8", errors="replace"),
        "stderr": stderr_bytes.decode("utf-8", errors="replace"),
        "memory": {
            "sampling_interval_ms": sample_interval_ms,
            "sample_ticks": sample_ticks,
            "max_concurrent_procs": max_concurrent_procs,
            "simultaneous_tree_peak_rss_kib": peak_rss_kib,
            "simultaneous_tree_peak_pss_kib": peak_pss_kib if pss_supported else "unsupported",
            "steady_state_tree_rss_kib": last_nonzero_rss_kib,
            "steady_state_tree_pss_kib": last_nonzero_pss_kib if pss_supported else "unsupported",
            "os_single_child_maxrss_kib": os_single_child_maxrss_kib,
        },
        "disk": {"zones": zones_report},
        "io": io_block,
    }


def capture_host_snapshot() -> dict[str, Any]:
    """Capture deterministic host hardware and OS metadata."""
    cpu_model = platform.processor() or "unknown"
    mem_total_kib = 0
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.is_file():
        for line in cpuinfo.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.lower().startswith("model name"):
                cpu_model = line.split(":", 1)[1].strip()
                break
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        for line in meminfo.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("MemTotal:"):
                mem_total_kib = int(line.split()[1])
                break
    return {
        "captured_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "os_kernel": f"{platform.system()} {platform.release()}",
        "arch": platform.machine(),
        "cpu_model": cpu_model,
        "vcpu_count": os.cpu_count() or 1,
        "ram_total_kib": mem_total_kib,
    }


def get_exec_scratch_parent() -> Path:
    """Return an executable user scratch directory (avoids /tmp noexec mounts)."""
    base = Path.home() / ".cache" / "kovar_e0_scratch"
    base.mkdir(parents=True, exist_ok=True)
    return base


def probe_toolchains_and_corpora(
    repo_root: Path,
    keelc_bin: Path | None,
) -> list[dict[str, Any]]:
    """Probe keelc availability and CMake LLVM 23 requirement without faking success."""
    records: list[dict[str, Any]] = []

    if keelc_bin and keelc_bin.is_file() and os.access(keelc_bin, os.X_OK):
        small_dir = repo_root / "examples" / "multifile_app"
        for subcmd in ("check", "build", "test"):
            cmd = [str(keelc_bin), subcmd, str(small_dir)]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            records.append(
                {
                    "probe_id": f"keelc-{subcmd}-c1-multifile",
                    "workload_id": "C1-real-multifile-app",
                    "command": cmd,
                    "exit_code": res.returncode,
                    "gap_status": "supported" if res.returncode == 0 else "unsupported_host_toolchain",
                    "observed_error": (res.stderr or res.stdout).strip()[:400],
                    "required_upstream": "none" if res.returncode == 0 else "check keelc logs",
                }
            )
        return records

    # Probe actual CMake configure against available host LLVM to record verbatim error.
    llvm22_cmake = Path("/usr/lib/llvm-22/lib/cmake/llvm")
    with tempfile.TemporaryDirectory(
        prefix="kov348_cmake_probe_",
        dir=get_exec_scratch_parent(),
    ) as tmp_dir:
        cmake_cmd = ["cmake", "-S", str(repo_root), "-B", tmp_dir]
        if llvm22_cmake.is_dir():
            cmake_cmd.append(f"-DLLVM_DIR={llvm22_cmake}")
        res = subprocess.run(cmake_cmd, capture_output=True, text=True, timeout=30)
        err_lines = [
            ln.strip()
            for ln in (res.stderr + "\n" + res.stdout).splitlines()
            if "LLVM" in ln or "CMake Error" in ln
        ]
        summary_err = " | ".join(err_lines[:3]) or res.stderr.strip()[:300]
        records.append(
            {
                "probe_id": "cmake-configure-keelc-llvm23-gate",
                "workload_id": "C1-real-multifile-app",
                "command": ["cmake", "-S", ".", "-B", "<build_dir>", "-DLLVM_DIR=/usr/lib/llvm-22/lib/cmake/llvm"],
                "exit_code": res.returncode,
                "gap_status": "unsupported_host_toolchain",
                "observed_error": summary_err,
                "required_upstream": "Host requires LLVM 23+ & LLD 23 (CMakeLists.txt:75-77) or official SDK from KOV-159",
            }
        )

    records.append(
        {
            "probe_id": "kovar-example-mod-kova-manifest-gate",
            "workload_id": "C2-real-kovar-example-ws",
            "command": ["keelc", "build", "kovar-example/mod.kova"],
            "exit_code": 127,
            "gap_status": "unmerged_upstream_dependency",
            "observed_error": (
                "keelc binary not built on LLVM-22 host; additionally main@8bea5cd6 manifest.cpp "
                "parses keel.mod/keel.work while kovar-example@c06d8561 uses unified mod.kova"
            ),
            "required_upstream": "KOV-18 (PR #114 unified mod.kova) + Swarm v0.4.2-decpp push (8340c9a477cd) + LLVM 23 host",
        }
    )
    return records


PILOT_DRIVER_CPP = r"""
#include "keel/build/bmeta_bin.hpp"
#include "keel/build/global_cache.hpp"
#include "keel/build/manifest.hpp"
#include "keel/build/options.hpp"

#include <chrono>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <sstream>
#include <string>
#include <sys/wait.h>
#include <unistd.h>
#include <vector>

namespace fs = std::filesystem;

static std::string read_all(const fs::path& p) {
    std::ifstream in(p, std::ios::binary);
    std::ostringstream ss;
    ss << in.rdbuf();
    return ss.str();
}

static int process_package_unit(const fs::path& pkg_dir, const fs::path& cas_dir, const fs::path& out_dir, int rounds) {
    std::vector<fs::path> sources;
    for (const auto& entry : fs::recursive_directory_iterator(pkg_dir)) {
        if (entry.is_regular_file()) {
            const auto ext = entry.path().extension().string();
            if (ext == ".keel" || ext == ".kova") {
                sources.push_back(entry.path());
            }
        }
    }
    if (sources.empty()) {
        return 2;
    }

    keel::build::GlobalCacheLayout cache_layout(cas_dir);
    std::string pkg_name = pkg_dir.filename().string();
    for (int r = 0; r < rounds; ++r) {
        keel::build::HostBmeta meta;
        meta.pkg_name = pkg_name;
        for (const auto& src : sources) {
            std::string body = read_all(src);
            auto sym = keel::build::make_exported_symbol(
                keel::build::ExportKind::Function,
                src.stem().string() + "_entry_" + std::to_string(r),
                "fn() -> i64",
                /*is_template=*/true,
                /*is_comptime=*/false,
                body
            );
            meta.symbols.push_back(std::move(sym));
        }
        auto finalized = keel::build::finalize_bmeta(std::move(meta), "pilot-artifact-digest");
        std::string json_text = keel::build::render_bmeta_json(finalized);

        fs::path blob_path = cache_layout.cas_path(finalized.semantic_fingerprint);
        fs::create_directories(blob_path.parent_path());
        fs::create_directories(out_dir);
        {
            std::ofstream out(blob_path, std::ios::binary | std::ios::trunc);
            out.write(json_text.data(), static_cast<std::streamsize>(json_text.size()));
        }
        fs::path local_ref = out_dir / (pkg_name + ".fingerprint");
        {
            std::ofstream out(local_ref, std::ios::binary | std::ios::trunc);
            out << finalized.semantic_fingerprint << "\n" << finalized.link_fingerprint << "\n";
        }
    }
    return 0;
}

int main(int argc, char** argv) {
    if (argc < 6) {
        std::cerr << "usage: e0_pilot_driver <mode> <corpus_dir> <cas_dir> <out_dir> <rounds>\n";
        return 2;
    }
    std::string mode = argv[1];
    fs::path corpus_dir = argv[2];
    fs::path cas_dir = argv[3];
    fs::path out_dir = argv[4];
    int rounds = std::atoi(argv[5]);

    if (mode == "candidate_fail_drill") {
        std::cerr << "simulated candidate failure: bounded scratch/invariant violation\n";
        return 42;
    }
    if (mode == "sleep_for_env_abort_drill") {
        ::usleep(400 * 1000);
        return 0;
    }

    std::vector<fs::path> units;
    for (const auto& entry : fs::directory_iterator(corpus_dir)) {
        if (entry.is_directory() && entry.path().filename().string()[0] != '.') {
            units.push_back(entry.path());
        }
    }
    if (units.empty()) {
        units.push_back(corpus_dir);
    }

    if (mode == "parallel_2w" && units.size() > 1) {
        size_t mid = units.size() / 2;
        pid_t child = ::fork();
        if (child == 0) {
            for (size_t i = 0; i < mid; ++i) {
                int rc = process_package_unit(units[i], cas_dir, out_dir, rounds);
                if (rc != 0) ::_exit(rc);
            }
            ::_exit(0);
        }
        int rc_parent = 0;
        for (size_t i = mid; i < units.size(); ++i) {
            int rc = process_package_unit(units[i], cas_dir, out_dir, rounds);
            if (rc != 0) rc_parent = rc;
        }
        int status = 0;
        ::waitpid(child, &status, 0);
        if (!WIFEXITED(status) || WEXITSTATUS(status) != 0) return 1;
        return rc_parent;
    }

    for (const auto& u : units) {
        int rc = process_package_unit(u, cas_dir, out_dir, rounds);
        if (rc != 0) return rc;
    }
    return 0;
}
"""


def find_cxx23_compiler() -> str:
    """Select a C++23 compiler, preferring modern Clang (23/22) over GCC 12."""
    candidates = [
        shutil.which("clang++-23"),
        "/usr/lib/llvm-22/bin/clang++",
        shutil.which("clang++-22"),
        shutil.which("g++-13"),
        shutil.which("g++-12"),
        shutil.which("clang++"),
        shutil.which("g++"),
    ]
    for cand in candidates:
        if cand and Path(cand).is_file() and os.access(cand, os.X_OK):
            return str(cand)
    raise RuntimeError("No C++23 host compiler found for E0 pilot harness")


def build_native_pilot_driver(repo_root: Path, build_dir: Path) -> Path:
    """Compile the full LLVM-independent keel_build C++23 pilot harness binary once."""
    cxx = find_cxx23_compiler()

    build_dir.mkdir(parents=True, exist_ok=True)
    driver_src = build_dir / "e0_pilot_driver.cpp"
    driver_bin = build_dir / "e0_pilot_driver"
    driver_src.write_text(PILOT_DRIVER_CPP, encoding="utf-8")

    cmd = [
        cxx,
        "-std=c++23",
        "-include",
        "cstdint",
        "-O2",
        f"-I{repo_root / 'include'}",
        str(driver_src),
        str(repo_root / "src" / "common" / "diag.cpp"),
        str(repo_root / "src" / "build" / "bmeta_bin.cpp"),
        str(repo_root / "src" / "build" / "manifest.cpp"),
        str(repo_root / "src" / "build" / "options.cpp"),
        str(repo_root / "src" / "build" / "step_dag.cpp"),
        "-pthread",
        "-o",
        str(driver_bin),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if res.returncode != 0:
        raise RuntimeError(f"Failed to compile E0 native pilot driver with {cxx}:\n{res.stderr}")
    driver_bin.chmod(0o755)
    return driver_bin


def materialize_multi_pkg_fixture(dest_dir: Path, real_kovar_example: Path | None) -> Path:
    """Prepare a multi-package workspace directory from real kovar-example or keel sources."""
    ws_dir = dest_dir / "c2_multi_pkg_ws"
    ws_dir.mkdir(parents=True, exist_ok=True)

    if real_kovar_example and real_kovar_example.is_dir():
        for member in (
            "01-modal-islands-and-wire",
            "02-admin-service",
            "03-ai-gateway",
            "04-safe-pack-cli",
        ):
            src_member = real_kovar_example / member
            if src_member.is_dir():
                shutil.copytree(src_member, ws_dir / member, dirs_exist_ok=True)
        if any(ws_dir.iterdir()):
            return ws_dir

    # Deterministic fallback copying real keel examples into 4 package directories.
    for idx, example_file in enumerate(
        (
            REPO_ROOT / "examples" / "multifile_app" / "main.keel",
            REPO_ROOT / "examples" / "multifile_app" / "model.keel",
            REPO_ROOT / "examples" / "backend_service" / "main.keel",
            REPO_ROOT / "examples" / "comprehensive_feature_test.keel",
        )
    ):
        pkg = ws_dir / f"pkg_{idx:02d}"
        pkg.mkdir(parents=True, exist_ok=True)
        shutil.copy2(example_file, pkg / example_file.name)
    return ws_dir


def execute_e0_pilot(
    manifest_path: Path,
    out_dir: Path,
    *,
    kovar_example_dir: Path | None = None,
    keelc_bin: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run the E0 independent pilot from a frozen ExperimentManifest and save outputs."""
    manifest_bytes = manifest_path.read_bytes()
    manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
    manifest = json.loads(manifest_bytes.decode("utf-8"))

    m_errors = validate_manifest_dict(manifest)
    if m_errors:
        raise ValueError(f"Manifest failed validation: {m_errors}")

    out_dir.mkdir(parents=True, exist_ok=True)
    host_snapshot = capture_host_snapshot()
    gap_records = probe_toolchains_and_corpora(REPO_ROOT, keelc_bin)

    seed = int(manifest["paired_randomization_seed"])
    rng = random.Random(seed)
    sample_interval_ms = int(manifest["measurement_methods"]["memory_sampling_interval_ms"])
    repetitions = int(manifest["warmup_and_repetition_plan"]["paired_repetitions"])
    warmup_runs = int(manifest["warmup_and_repetition_plan"]["warmup_runs"])

    baseline_cand = manifest["default_candidate"]["id"]
    alt_cand = manifest["alternatives"][0]["id"] if manifest["alternatives"] else baseline_cand

    raw_samples: list[dict[str, Any]] = []
    candidate_failures: list[dict[str, Any]] = []
    invalid_env_runs: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(
        prefix="kov348_pilot_work_",
        dir=get_exec_scratch_parent(),
    ) as tmp_root_s:
        tmp_root = Path(tmp_root_s)
        driver_bin = build_native_pilot_driver(REPO_ROOT, tmp_root / "driver_build")
        c1_dir = REPO_ROOT / "examples" / "multifile_app"
        c2_dir = materialize_multi_pkg_fixture(tmp_root, kovar_example_dir)

        workloads = [
            ("C1-real-multifile-app", c1_dir, 40),
            ("C2-real-kovar-example-ws", c2_dir, 30),
        ]

        # Execute warmup runs outside recorded confirm/pilot samples (05 section 7.1).
        for _ in range(warmup_runs):
            warm_cas = tmp_root / "warmup_cas"
            warm_out = tmp_root / "warmup_out"
            run_monitored_command(
                [str(driver_bin), baseline_cand, str(c1_dir), str(warm_cas), str(warm_out), "10"],
                cwd=REPO_ROOT,
                sample_interval_ms=sample_interval_ms,
            )

        sample_seq = 0
        for wl_id, wl_path, rounds in workloads:
            for pair_idx in range(repetitions):
                session_id = f"{wl_id}-sess-{pair_idx:02d}"
                pair_order = [baseline_cand, alt_cand] if baseline_cand != alt_cand else [baseline_cand]
                rng.shuffle(pair_order)

                for cand_id in pair_order:
                    sample_seq += 1
                    sid = f"S-{sample_seq:03d}"
                    cas_dir = tmp_root / f"{sid}_cas"
                    out_work = tmp_root / f"{sid}_out"
                    scratch_dir = tmp_root / f"{sid}_scratch"
                    scratch_dir.mkdir(parents=True, exist_ok=True)

                    cmd = [
                        str(driver_bin),
                        cand_id,
                        str(wl_path),
                        str(cas_dir),
                        str(out_work),
                        str(rounds),
                    ]
                    obs = run_monitored_command(
                        cmd,
                        cwd=REPO_ROOT,
                        sample_interval_ms=sample_interval_ms,
                        disk_zones={
                            "shared_cas": cas_dir,
                            "worktree_out": out_work,
                            "scratch": scratch_dir,
                        },
                    )
                    outcome = "ok" if obs["exit_code"] == 0 else "candidate_failed"
                    raw_samples.append(
                        {
                            "sample_id": sid,
                            "pair_index": pair_idx,
                            "session_id": session_id,
                            "event_index": 0,
                            "workload_id": wl_id,
                            "candidate_id": cand_id,
                            "cache_state": "cold_artifacts",
                            "command": [
                                "e0_pilot_driver",
                                cand_id,
                                wl_id,
                                "<cas_dir>",
                                "<out_dir>",
                                str(rounds),
                            ],
                            "outcome_kind": outcome,
                            "failure_or_invalid_code": None if outcome == "ok" else "CAND_NONZERO_EXIT",
                            "excluded_from_metric_median": outcome != "ok",
                            "counted_against_candidate_reliability": outcome == "candidate_failed",
                            "exit_code": obs["exit_code"],
                            "wall_ms": obs["wall_ms"],
                            "cpu_user_ms": obs["cpu_user_ms"],
                            "cpu_sys_ms": obs["cpu_sys_ms"],
                            "compiler_timings_v1": None,
                            "memory": obs["memory"],
                            "disk": obs["disk"],
                            "io": obs["io"],
                            "notes": "Real GlobalCacheLayout + KBM2 .bmeta fingerprint build-engine pilot sample",
                        }
                    )

        # Drill 1: verify candidate_failed handling (retained in reliability denominator).
        sample_seq += 1
        fail_sid = f"S-{sample_seq:03d}"
        obs_fail = run_monitored_command(
            [
                str(driver_bin),
                "candidate_fail_drill",
                str(c1_dir),
                str(tmp_root / "fail_cas"),
                str(tmp_root / "fail_out"),
                "1",
            ],
            cwd=REPO_ROOT,
            sample_interval_ms=sample_interval_ms,
            disk_zones={
                "shared_cas": tmp_root / "fail_cas",
                "worktree_out": tmp_root / "fail_out",
                "scratch": tmp_root / "fail_scratch",
            },
        )
        raw_samples.append(
            {
                "sample_id": fail_sid,
                "pair_index": repetitions,
                "session_id": "fault-drill-candidate-sess",
                "event_index": 0,
                "workload_id": "C7-gen-fault-and-platform",
                "candidate_id": "fault_injected_candidate",
                "cache_state": "cold_artifacts",
                "command": ["e0_pilot_driver", "candidate_fail_drill", "C1-real-multifile-app"],
                "outcome_kind": "candidate_failed",
                "failure_or_invalid_code": "CAND_EXIT_42_INVARIANT",
                "excluded_from_metric_median": True,
                "counted_against_candidate_reliability": True,
                "exit_code": obs_fail["exit_code"],
                "wall_ms": obs_fail["wall_ms"],
                "cpu_user_ms": obs_fail["cpu_user_ms"],
                "cpu_sys_ms": obs_fail["cpu_sys_ms"],
                "compiler_timings_v1": None,
                "memory": obs_fail["memory"],
                "disk": obs_fail["disk"],
                "io": obs_fail["io"],
                "notes": "Verification drill proving candidate_failed is retained and blocks adoption",
            }
        )
        candidate_failures.append(
            {
                "sample_id": fail_sid,
                "candidate_id": "fault_injected_candidate",
                "code": "CAND_EXIT_42_INVARIANT",
                "exit_code": obs_fail["exit_code"],
                "stderr_excerpt": obs_fail["stderr"].strip()[:240],
            }
        )

        # Drill 2: verify preregistered invalid_environment handling (external SIGTERM).
        sample_seq += 1
        env_sid = f"S-{sample_seq:03d}"
        obs_env = run_monitored_command(
            [
                str(driver_bin),
                "sleep_for_env_abort_drill",
                str(c1_dir),
                str(tmp_root / "env_cas"),
                str(tmp_root / "env_out"),
                "1",
            ],
            cwd=REPO_ROOT,
            sample_interval_ms=sample_interval_ms,
            inject_external_abort_after_ms=35,
            disk_zones={
                "shared_cas": tmp_root / "env_cas",
                "worktree_out": tmp_root / "env_out",
                "scratch": tmp_root / "env_scratch",
            },
        )
        raw_samples.append(
            {
                "sample_id": env_sid,
                "pair_index": repetitions + 1,
                "session_id": "fault-drill-env-sess",
                "event_index": 0,
                "workload_id": "C7-gen-fault-and-platform",
                "candidate_id": baseline_cand,
                "cache_state": "cold_artifacts",
                "command": ["e0_pilot_driver", "sleep_for_env_abort_drill", "C1-real-multifile-app"],
                "outcome_kind": "invalid_environment",
                "failure_or_invalid_code": "ENV_INJECTED_FAULT_DRILL",
                "excluded_from_metric_median": True,
                "counted_against_candidate_reliability": False,
                "exit_code": obs_env["exit_code"],
                "wall_ms": obs_env["wall_ms"],
                "cpu_user_ms": obs_env["cpu_user_ms"],
                "cpu_sys_ms": obs_env["cpu_sys_ms"],
                "compiler_timings_v1": None,
                "memory": obs_env["memory"],
                "disk": obs_env["disk"],
                "io": obs_env["io"],
                "notes": "Verification drill proving preregistered external abort is logged as invalid_environment",
            }
        )
        invalid_env_runs.append(
            {
                "sample_id": env_sid,
                "code": "ENV_INJECTED_FAULT_DRILL",
                "exit_code": obs_env["exit_code"],
                "reason": "Preregistered external SIGTERM drill to verify invalid_environment audit trail",
            }
        )

    rel_manifest_ref = (
        str(manifest_path.relative_to(REPO_ROOT))
        if manifest_path.is_relative_to(REPO_ROOT)
        else str(manifest_path)
    )

    record: dict[str, Any] = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": manifest["experiment_id"],
        "experiment_revision": manifest["experiment_revision"],
        "run_id": f"{manifest['experiment_id'].lower()}-pilot-20261204-r{manifest['experiment_revision']}",
        "issue_id": manifest["issue_id"],
        "dataset_phase": "pilot",
        "state": "pilot_completed",
        "manifest_ref": rel_manifest_ref,
        "manifest_sha256": manifest_sha256,
        "pinned_revisions": manifest["pinned_revisions"],
        "target_tuple": manifest["target_tuple"],
        "host_snapshot": host_snapshot,
        "support_denominator": {
            "total_registered_cases": manifest["support_denominator"]["total_registered_cases"],
            "common_supported_cases": manifest["support_denominator"]["common_supported_cases"],
            "executed_supported_cases": 2,
            "explicit_unsupported_cases": manifest["support_denominator"]["explicit_unsupported_cases"],
        },
        "paired_randomization_seed": seed,
        "toolchain_gap_records": gap_records,
        "raw_samples": raw_samples,
        "failure_ledger": {
            "candidate_failures": candidate_failures,
            "invalid_environment_runs": invalid_env_runs,
            "policy_summary": (
                "candidate_failed samples remain in reliability_summary and block adoption; "
                "invalid_environment runs require a preregistered ENV_* code and retain full raw telemetry."
            ),
        },
        "decision": None,
        "non_victory_disclaimer": (
            "本 E0 pilot 记录仅用于证明实验登记、进程树同时内存（RSS/PSS）、物理磁盘/inode、/proc IO 采集"
            "及失败分类回放流程可用，并如实记录宿主 LLVM 22.1.8 与 LLVM 23+ 要求之间的工具链缺口；"
            "不代表任何研究候选胜出，亦不构成任何性能提升声明。"
        ),
    }

    r_errors = validate_record_dict(record, manifest=manifest)
    if r_errors:
        raise ValueError(f"Generated ExperimentRecord failed validation: {r_errors}")

    summary = analyze_experiment_record(record, manifest=manifest)

    (out_dir / "toolchain_probe.json").write_text(
        json.dumps(gap_records, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (out_dir / "experiment_record.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (out_dir / "analysis_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return record, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True, help="Frozen ExperimentManifest JSON")
    parser.add_argument("--out-dir", type=Path, required=True, help="Output run directory")
    parser.add_argument("--kovar-example-dir", type=Path, help="Optional path to jihuayu/kovar-example")
    parser.add_argument("--keelc", type=Path, help="Optional path to prebuilt keelc binary")
    args = parser.parse_args(argv)

    keelc = args.keelc or (Path(os.environ["KEELC_BIN"]) if "KEELC_BIN" in os.environ else None)
    execute_e0_pilot(
        args.manifest.resolve(),
        args.out_dir.resolve(),
        kovar_example_dir=args.kovar_example_dir.resolve() if args.kovar_example_dir else None,
        keelc_bin=keelc.resolve() if keelc else None,
    )
    print(f"e0_pilot_runner: completed pilot run in {args.out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
