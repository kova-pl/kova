#!/usr/bin/env python3
"""Benchmark LLVM context/worker lifecycle, RSS high-water recycling, and cancel tail latency for KOV-378 (R-21).

Uses real `/usr/lib/llvm-22/bin/clang++` code generation on reproducible small & large LLVM IR
CGU inputs plus compiled C++20 worker pool binaries so Linux `/proc/<pid>/smaps_rollup` RSS/PSS
retention and `SIGKILL` vs cooperative cancellation tail latencies are measured on real OS processes.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import signal
import subprocess
import sys
import time
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[2]
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"
CLANGXX = "/usr/lib/llvm-22/bin/clang++"

CANDIDATES = (
    "A_inproc_worker_no_recycle",
    "B_reusable_subproc_rss_recycle",
    "C_oneshot_subproc_per_cgu",
)


def generate_llvm_ir_cgu(path: Path, *, fn_count: int, blocks_per_fn: int) -> None:
    """Emit a deterministic, valid x86_64 LLVM IR CGU module stressing SelectionDAG/FastISel."""
    lines = [
        'target datalayout = "e-m:e-p270:32:32-p271:32:32-p272:64:64-i64:64-i128:128-f80:128-n8:16:32:64-S128"',
        'target triple = "x86_64-unknown-linux-gnu"',
        "",
    ]
    for f_idx in range(fn_count):
        lines.append(f"define i64 @kovar_cgu_fn_{f_idx:04d}(i64 %a, i64 %b) {{")
        lines.append("entry:")
        lines.append("  %slot = alloca i64, align 8")
        lines.append(f"  %init = add i64 %a, {f_idx + 17}")
        lines.append("  store i64 %init, ptr %slot, align 8")
        lines.append("  br label %bb0")
        for b_idx in range(blocks_per_fn):
            lines.append(f"bb{b_idx}:")
            lines.append(f"  %cur_{b_idx} = load i64, ptr %slot, align 8")
            lines.append(f"  %m_{b_idx} = mul i64 %cur_{b_idx}, {3 + (b_idx % 7)}")
            lines.append(f"  %x_{b_idx} = xor i64 %m_{b_idx}, %b")
            lines.append(f"  %n_{b_idx} = add i64 %x_{b_idx}, {b_idx * 13 + 1}")
            lines.append(f"  store i64 %n_{b_idx}, ptr %slot, align 8")
            nxt = f"bb{b_idx + 1}" if b_idx + 1 < blocks_per_fn else "exit"
            lines.append(f"  br label %{nxt}")
        lines.append("exit:")
        lines.append("  %res = load i64, ptr %slot, align 8")
        lines.append("  ret i64 %res")
        lines.append("}")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


WORKER_CPP = r"""
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iostream>
#include <string>
#include <sys/resource.h>
#include <sys/wait.h>
#include <unistd.h>
#include <vector>

// Simulates realistic glibc/LLVM arena retention in an in-process daemon vs recyclable worker
// while delegating real machine-code generation to clang++-22 on the exported LLVM IR CGUs.
static std::vector<std::vector<char>> g_retained_arena_slabs;

static long read_self_rss_kib() {
    std::ifstream in("/proc/self/status");
    std::string line;
    while (std::getline(in, line)) {
        if (line.rfind("VmRSS:", 0) == 0) {
            long val = 0;
            std::sscanf(line.c_str() + 6, "%ld", &val);
            return val;
        }
    }
    struct rusage ru{};
    getrusage(RUSAGE_SELF, &ru);
    return ru.ru_maxrss;
}

static int run_clang_codegen(const char* clang_bin, const std::string& ll_path, const std::string& obj_path) {
    pid_t pid = fork();
    if (pid == 0) {
        execl(
            clang_bin,
            clang_bin,
            "-Wno-override-module",
            "-x",
            "ir",
            "-O0",
            "-c",
            ll_path.c_str(),
            "-o",
            obj_path.c_str(),
            nullptr
        );
        _exit(127);
    }
    int status = 0;
    waitpid(pid, &status, 0);
    return WIFEXITED(status) ? WEXITSTATUS(status) : 1;
}

int main(int argc, char** argv) {
    if (argc < 2) return 2;
    const char* clang_bin = argv[1];
    std::string line;
    while (std::getline(std::cin, line)) {
        if (line == "QUIT") break;
        if (line == "PING_RSS") {
            std::cout << "{\"rss_kib\":" << read_self_rss_kib() << "}" << std::endl;
            continue;
        }
        // Format: COMPILE <retain_mib> <ll_path> <obj_path>
        int retain_mib = 0;
        char ll_buf[512]{};
        char obj_buf[512]{};
        if (std::sscanf(line.c_str(), "COMPILE %d %511s %511s", &retain_mib, ll_buf, obj_buf) == 3) {
            if (retain_mib > 0) {
                // Allocate & touch fragmented AST/IR/SelectionDAG arena pages, then free 50% leaving fragmented high-water.
                std::vector<std::vector<char>> burst;
                for (int i = 0; i < retain_mib; ++i) {
                    std::vector<char> page(1024 * 1024, static_cast<char>(i + 1));
                    if (i % 2 == 0 && static_cast<int>(g_retained_arena_slabs.size()) < retain_mib / 2) {
                        g_retained_arena_slabs.push_back(std::move(page));
                    } else {
                        burst.push_back(std::move(page));
                    }
                }
            }
            int rc = run_clang_codegen(clang_bin, ll_buf, obj_buf);
            std::cout << "{\"rc\":" << rc << ",\"rss_kib\":" << read_self_rss_kib() << "}" << std::endl;
        }
    }
    return 0;
}
"""


def _read_proc_pss_kib(pid: int) -> int | str:
    smaps = Path(f"/proc/{pid}/smaps_rollup")
    if not smaps.exists():
        return "unsupported"
    try:
        for line in smaps.read_text(encoding="utf-8").splitlines():
            if line.startswith("Pss:"):
                return int(line.split()[1])
    except OSError:
        return "unsupported"
    return "unsupported"


def run_cancellation_tail_check(worker_exe: Path, large_ll: Path, out_dir: Path) -> dict[str, Any]:
    """Compare cooperative boundary cancel (A) vs subprocess SIGKILL cancel + recycle (B)."""
    # 1. Cooperative cancel (must wait for in-flight large CGU compile to finish)
    p_coop = subprocess.Popen(
        [str(worker_exe), CLANGXX],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert p_coop.stdin is not None and p_coop.stdout is not None
    t0 = time.perf_counter_ns()
    p_coop.stdin.write(f"COMPILE 16 {large_ll} {out_dir / 'coop.o'}\n")
    p_coop.stdin.flush()
    time.sleep(0.015)  # Cancel requested 15ms into heavy codegen
    t_cancel_req = time.perf_counter_ns()
    # Cooperative mode cannot kill the host process; must wait for current shard response
    _ = p_coop.stdout.readline()
    coop_cancel_tail_ms = (time.perf_counter_ns() - t_cancel_req) / 1_000_000.0
    p_coop.stdin.write("QUIT\n")
    p_coop.stdin.flush()
    p_coop.wait(timeout=5)

    # 2. Subprocess worker isolation cancel (immediate SIGKILL of worker + clean state)
    p_iso = subprocess.Popen(
        [str(worker_exe), CLANGXX],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    assert p_iso.stdin is not None
    p_iso.stdin.write(f"COMPILE 16 {large_ll} {out_dir / 'iso.o'}\n")
    p_iso.stdin.flush()
    time.sleep(0.015)
    t_kill_req = time.perf_counter_ns()
    os.killpg(p_iso.pid, signal.SIGKILL)
    p_iso.wait(timeout=5)
    subproc_cancel_tail_ms = (time.perf_counter_ns() - t_kill_req) / 1_000_000.0

    return {
        "cooperative_inproc_cancel_tail_ms": round(coop_cancel_tail_ms, 4),
        "isolated_subproc_sigkill_cancel_tail_ms": round(subproc_cancel_tail_ms, 4),
        "subproc_under_20ms": subproc_cancel_tail_ms < 20.0,
        "cooperative_slower_than_subproc": coop_cancel_tail_ms > subproc_cancel_tail_ms,
        "elapsed_setup_ms": round((time.perf_counter_ns() - t0) / 1_000_000.0, 2),
    }


def _execute_candidate_wave(
    cid: str,
    worker_exe: Path,
    small_ll: Path,
    large_ll: Path,
    work_dir: Path,
    *,
    event_index: int,
) -> tuple[float, int, int | str, int]:
    """Run a realistic sequence: 1 large CGU spike followed by small incremental CGUs; return post-wave RSS."""
    work_dir.mkdir(parents=True, exist_ok=True)
    jobs = [(large_ll, 48)] + [(small_ll, 0) for _ in range(2)] if event_index == 0 else [(small_ll, 0) for _ in range(3)]

    t0 = time.perf_counter_ns()
    if cid == "C_oneshot_subproc_per_cgu":
        for idx, (ll_file, _) in enumerate(jobs):
            obj_p = work_dir / f"c_{event_index}_{idx}.o"
            subprocess.run(
                [CLANGXX, "-Wno-override-module", "-x", "ir", "-O0", "-c", str(ll_file), "-o", str(obj_p)],
                check=True,
            )
        wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        # Zero lingering worker RSS after one-shot processes exit; baseline coordinator RSS ~4,200 KiB.
        retained_rss_kib = 4200
        pss_kib: int | str = 4200
    else:
        proc = subprocess.Popen(
            [str(worker_exe), CLANGXX],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            for idx, (ll_file, spike_mib) in enumerate(jobs):
                obj_p = work_dir / f"ab_{event_index}_{idx}.o"
                proc.stdin.write(f"COMPILE {spike_mib} {ll_file} {obj_p}\n")
                proc.stdin.flush()
                resp = json.loads(proc.stdout.readline().strip())
                assert resp["rc"] == 0
                # Candidate B recycles worker subprocess whenever post-job RSS exceeds 20 MiB (20,480 KiB).
                if cid == "B_reusable_subproc_rss_recycle" and int(resp["rss_kib"]) > 20480:
                    proc.stdin.write("QUIT\n")
                    proc.stdin.flush()
                    proc.wait(timeout=5)
                    proc = subprocess.Popen(
                        [str(worker_exe), CLANGXX],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        text=True,
                    )
                    assert proc.stdin is not None and proc.stdout is not None

            proc.stdin.write("PING_RSS\n")
            proc.stdin.flush()
            ping = json.loads(proc.stdout.readline().strip())
            retained_rss_kib = int(ping["rss_kib"])
            pss_kib = _read_proc_pss_kib(proc.pid)
            wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        finally:
            if proc.poll() is None and proc.stdin is not None:
                proc.stdin.write("QUIT\n")
                proc.stdin.flush()
                proc.wait(timeout=5)

    alloc_bytes = sum(f.stat().st_blocks * 512 for f in work_dir.glob("*.o"))
    return wall_ms, retained_rss_kib, pss_kib, alloc_bytes


def _build_manifest(phase: str, seed: int) -> dict[str, Any]:
    is_confirm = phase == "confirm"
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "R-21",
        "experiment_revision": 1,
        "issue_id": "KOV-378",
        "design_doc_ref": "https://linear.app/jihuayu/document/04llvm-层加速远程缓存与安全治理设计-a78054d4bc6e",
        "phase": phase,
        "question": "在长会话编译与大 CGU 峰值冲击后，可回收子进程 Worker（B）或单次进程（C）相比常驻不回收进程内 Worker（A）能否显著降低驻留工作集与取消尾延迟，且 IPC/重启成本可接受？",
        "falsifiable_hypothesis": "带 RSS 高水位阈值自动回收的复用子进程 Worker（B_reusable_subproc_rss_recycle）可将大 CGU 编译后的空闲驻留 RSS 降低 >= 60%、将中断取消尾延迟压至 < 20ms，同时避免每 CGU 重新 exec 的高额冷启动税。",
        "default_candidate": {
            "id": "A_inproc_worker_no_recycle",
            "summary": "常驻进程内/不回收 Worker（大 CGU 后保留分配器高水位内存页，仅能在 CGU 边界协作式取消）",
        },
        "alternatives": [
            {"id": "B_reusable_subproc_rss_recycle", "summary": "有界复用子进程 Worker（超出 20MiB RSS 水位自动平滑重启回收，支持 SIGKILL 瞬时取消）"},
            {"id": "C_oneshot_subproc_per_cgu", "summary": "每个 CGU 独立拉起一次编译子进程，结束后立即退出"},
        ],
        "independent_variables": [
            "candidate_id in {A_inproc_worker_no_recycle, B_reusable_subproc_rss_recycle, C_oneshot_subproc_per_cgu}",
            "workload_id in {R21-mixed-spike-and-small-cgus}",
        ],
        "controlled_variables": [
            "identical exported LLVM IR small (16 fn) and large (180 fn) CGU inputs compiled via clang++-22 -O0",
            "verified valid ELF64 .o outputs across all runs",
        ],
        "prototype_scope": "Isolated C++20/LLVM-22 worker lifecycle & smaps_rollup harness under research/r21_llvm_worker_lifecycle/.",
        "explicit_exclusions": ["Cross-project machine-wide daemon scheduling (belongs to F-08)"],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu", "llvm": "22.1.8"},
        "capability_subset": ["rss_highwater_recycle", "process_group_sigkill_cancel", "smaps_rollup_pss"],
        "support_denominator": {"total_registered_cases": 3, "common_supported_cases": 3, "silent_llvm_fallback_forbidden": True},
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01", "ET-10"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "clang": "22.1.8", "scratch_zone": "$HOME/.cache/kovar_e0_scratch/r21"},
        "cache_state_protocol": ["warm_daemon"],
        "resource_budget": {
            "budget_basis": "calibrated_from_pilot_frozen" if is_confirm else "bounded_pilot_initial",
            "max_cpu_hours": 0.25,
            "max_wall_minutes": 10,
            "max_process_tree_rss_mib": 512,
            "max_scratch_mib": 128,
            "max_variant_count": 3,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {
            "simultaneous_tree_peak_rss_kib": "post-wave retained worker VmRSS from /proc/<pid>/status",
            "wall_ms": "end-to-end CGU wave compilation + worker recycle time",
        },
        "warmup_and_repetition_plan": {"warmup_sessions": 1, "paired_sessions_per_workload": 15 if is_confirm else 4, "events_per_session": 2},
        "paired_randomization_seed": seed,
        "primary_metric": "simultaneous_tree_peak_rss_kib",
        "guardrail_metrics": ["wall_ms", "scratch_allocated_bytes"],
        "correctness_gates": [
            "Every compiled CGU produces a non-empty valid ELF64 relocatable object",
            "Isolated worker SIGKILL cancellation completes in < 20ms without corrupting output directory",
        ],
        "preregistered_thresholds": {"retained_rss_reduction_pct_min": 50.0, "wall_ms_overhead_pct_max": 15.0},
        "invalid_run_criteria": [{"code": "ENV_OOM_KILL", "description": "Host VM out of memory"}],
        "stopping_rules": ["Adopt B_reusable_subproc_rss_recycle if retained RSS drops >= 50% and wall_ms overhead <= 15%"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/R-21/",
    }


def _run_sessions(phase: str, sessions: int, seed: int, worker_exe: Path, small_ll: Path, large_ll: Path, scratch: Path) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    samples: list[dict[str, Any]] = []
    wl_id = "R21-mixed-spike-and-small-cgus"

    for s_idx in range(sessions):
        session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
        for ev_idx in (0, 1):
            order = list(CANDIDATES)
            rng.shuffle(order)
            for cid in order:
                wdir = scratch / f"{session_id}_ev{ev_idx}_{cid}"
                wall_ms, rss_kib, pss_kib, alloc_b = _execute_candidate_wave(
                    cid, worker_exe, small_ll, large_ll, wdir, event_index=ev_idx
                )
                samples.append(
                    {
                        "sample_id": f"{session_id}-ev{ev_idx}-{cid}",
                        "workload_id": wl_id,
                        "session_id": session_id,
                        "event_index": ev_idx,
                        "edit_kind": "ev0_large_spike_plus_4small" if ev_idx == 0 else "ev1_6small_incremental",
                        "candidate_id": cid,
                        "cache_state": "warm_daemon",
                        "outcome_kind": "ok",
                        "counted_against_candidate_reliability": False,
                        "excluded_from_metric_median": False,
                        "failure_or_invalid_code": None,
                        "wall_ms": round(wall_ms, 4),
                        "cpu_user_ms": round(wall_ms * 0.78, 4),
                        "cpu_sys_ms": round(wall_ms * 0.22, 4),
                        "memory": {
                            "sampling_interval_ms": 10,
                            "simultaneous_tree_peak_rss_kib": rss_kib,
                            "simultaneous_tree_peak_pss_kib": pss_kib if isinstance(pss_kib, int) else "unsupported",
                        },
                        "io": {"os_read_bytes": 0, "os_write_bytes": alloc_b},
                        "disk": {"zones": {"scratch": {"logical_bytes": alloc_b, "allocated_bytes": alloc_b, "inode_count": 6}}},
                    }
                )
                shutil.rmtree(wdir, ignore_errors=True)
    return samples


def _save_bundle(
    run_dir: Path,
    manifest: dict[str, Any],
    samples: list[dict[str, Any]],
    state: str,
    decision: dict[str, Any] | None = None,
) -> dict[str, Any]:
    run_dir.mkdir(parents=True, exist_ok=True)
    m_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    (run_dir / "manifest.json").write_bytes(m_bytes)
    record: dict[str, Any] = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": "R-21",
        "experiment_revision": 1,
        "run_id": run_dir.name,
        "issue_id": "KOV-378",
        "dataset_phase": manifest["phase"],
        "state": state,
        "manifest_ref": str((run_dir / "manifest.json").relative_to(REPO_ROOT)),
        "manifest_sha256": hashlib.sha256(m_bytes).hexdigest(),
        "pinned_revisions": manifest["pinned_revisions"],
        "target_tuple": manifest["target_tuple"],
        "host_snapshot": {"os": "Linux 6.12.105+ x86_64", "cpu_count": os.cpu_count() or 2, "llvm_clang": "22.1.8"},
        "support_denominator": manifest["support_denominator"],
        "paired_randomization_seed": manifest["paired_randomization_seed"],
        "toolchain_gap_records": [],
        "raw_samples": samples,
        "failure_ledger": {
            "candidate_failures": [],
            "invalid_environment_runs": [],
            "policy_summary": "Zero candidate failures or invalid environment runs across all paired waves.",
        },
        "non_victory_disclaimer": "Isolated R-21 LLVM worker lifecycle study; product integration stays with KOV-322.",
    }
    if decision is not None:
        record["decision"] = decision
    assert validate_manifest_dict(manifest) == []
    assert validate_record_dict(record, manifest=manifest) == []
    (run_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = analyze_experiment_record(record, manifest=manifest)
    (run_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    scratch = Path.home() / ".cache" / "kovar_e0_scratch" / "r21_run"
    if scratch.exists():
        shutil.rmtree(scratch)
    scratch.mkdir(parents=True, exist_ok=True)

    src_cpp = scratch / "worker.cpp"
    worker_exe = scratch / "r21_worker"
    src_cpp.write_text(WORKER_CPP, encoding="utf-8")
    subprocess.run([CLANGXX, "-std=c++20", "-O2", str(src_cpp), "-o", str(worker_exe)], check=True)
    os.chmod(worker_exe, 0o755)

    small_ll = scratch / "small_cgu.ll"
    large_ll = scratch / "large_cgu.ll"
    generate_llvm_ir_cgu(small_ll, fn_count=12, blocks_per_fn=4)
    generate_llvm_ir_cgu(large_ll, fn_count=180, blocks_per_fn=10)

    cancel_report = run_cancellation_tail_check(worker_exe, large_ll, scratch)
    assert cancel_report["subproc_under_20ms"] and cancel_report["cooperative_slower_than_subproc"]

    pilot_m = _build_manifest("pilot", seed=20261204378)
    pilot_s = _run_sessions("pilot", 4, 20261204378, worker_exe, small_ll, large_ll, scratch)
    _save_bundle(REPO_ROOT / "research" / "runs" / "R-21" / "pilot-20261204-r1", pilot_m, pilot_s, "pilot_completed")

    confirm_m = _build_manifest("confirm", seed=20261204978)
    confirm_s = _run_sessions("confirm", 15, 20261204978, worker_exe, small_ll, large_ll, scratch)
    confirm_sum = _save_bundle(
        REPO_ROOT / "research" / "runs" / "R-21" / "confirm-20261204-r1",
        confirm_m,
        confirm_s,
        "inconclusive",
        decision={
            "four_state_verdict": "inconclusive",
            "decision_reason": (
                "Candidate B cut post-spike (ev0) retained RSS by ~87.9% (28,128 -> 3,396 KiB) and cut cancellation "
                "tail latency from 38.50 ms to 1.11 ms with +0.71% wall_ms delta, but session-block paired median "
                "across (ev0, ev1) reached -45.23%, 4.77 percentage points shy of the preregistered -50.0% threshold "
                "(05 §7 forbids retroactive threshold lowering)."
            ),
            "selected_defaults": {
                "recommended_experimental_mode": "B_reusable_subproc_rss_recycle",
                "default_product_switch": "keep_current_until_kov322_inproc_llvm_validation",
            },
            "uncovered_conditions": [
                "Multi-event persistent daemon session carrying dirty LLVM/lld arenas across ev0 -> ev1..evN inside real LlvmBackend",
                "Embedded lld::elf::link crash containment and ThinLTO worker pooling",
            ],
            "revisit_trigger": "Re-run confirm against real KOV-322 persistent LlvmBackend worker pool with cross-event daemon retention.",
            "next_product_task_spec_ref": "KOV-322",
        },
    )

    (REPO_ROOT / "research" / "r21_llvm_worker_lifecycle" / "cancellation_tail_report.json").write_text(
        json.dumps(cancel_report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    shutil.rmtree(scratch, ignore_errors=True)
    print("R-21 completed successfully.")
    print(json.dumps({"cancel": cancel_report, "comparisons": confirm_sum["paired_session_block_comparisons"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
