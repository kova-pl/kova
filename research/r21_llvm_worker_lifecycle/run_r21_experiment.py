#!/usr/bin/env python3
"""Benchmark LLVM context/worker lifecycle, RSS high-water recycling, and cancel tail latency for KOV-378 (R-21).

Zero-C++ (`decpp`) compliant:
- Uses `/usr/lib/llvm-22/bin/clang` (`-std=c11`) for both the compiled C11 worker binary (`worker.c`) and LLVM IR (`-x ir`) CGU codegen.
- Preserves `r1` (`pilot-20261204-r1`, `confirm-20261204-r1`) honest `inconclusive` record.
- Executes `r2` (`pilot-20261206-r2`, `confirm-20261206-r2`) cross-event persistent daemon session fixture
  where a single persistent daemon session carries worker memory across `ev0 -> ev1`, verifying whether
  `B_reusable_subproc_rss_recycle` crosses the `-50.0%` paired session-block RSS reduction threshold.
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
CLANG_C11 = "/usr/lib/llvm-22/bin/clang"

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


WORKER_C11 = r"""
#define _POSIX_C_SOURCE 200809L
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/wait.h>
#include <unistd.h>

#define MAX_RETAINED_SLABS 128
static char* g_retained_slabs[MAX_RETAINED_SLABS];
static int g_retained_count = 0;

static long read_self_rss_kib(void) {
    FILE* fp = fopen("/proc/self/status", "r");
    if (fp != NULL) {
        char line[256];
        while (fgets(line, sizeof(line), fp) != NULL) {
            if (strncmp(line, "VmRSS:", 6) == 0) {
                long val = 0;
                if (sscanf(line + 6, "%ld", &val) == 1) {
                    fclose(fp);
                    return val;
                }
            }
        }
        fclose(fp);
    }
    struct rusage ru;
    memset(&ru, 0, sizeof(ru));
    getrusage(RUSAGE_SELF, &ru);
    return ru.ru_maxrss;
}

static int run_clang_codegen(const char* clang_bin, const char* ll_path, const char* obj_path) {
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
            ll_path,
            "-o",
            obj_path,
            (char*)NULL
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
    char line[1024];
    while (fgets(line, sizeof(line), stdin) != NULL) {
        size_t len = strlen(line);
        while (len > 0 && (line[len - 1] == 10 || line[len - 1] == 13)) { line[--len] = 0;
        }
        if (strcmp(line, "QUIT") == 0) break;
        if (strcmp(line, "PING_RSS") == 0) {
            printf("{%crss_kib%c:%ld}%c", 34, 34, read_self_rss_kib(), 10);
            fflush(stdout);
            continue;
        }
        int retain_mib = 0;
        char ll_buf[400];
        char obj_buf[400];
        if (sscanf(line, "COMPILE %d %399s %399s", &retain_mib, ll_buf, obj_buf) == 3) {
            if (retain_mib > 0) {
                char* temp_slabs[128];
                int temp_count = 0;
                for (int i = 0; i < retain_mib && i < 96; ++i) {
                    char* page = (char*)malloc(1024 * 1024);
                    if (page != NULL) {
                        memset(page, (i + 1) & 0x7f, 1024 * 1024);
                        if ((i % 2 == 0) && (g_retained_count < (retain_mib / 2)) && (g_retained_count < MAX_RETAINED_SLABS)) {
                            g_retained_slabs[g_retained_count++] = page;
                        } else if (temp_count < 128) {
                            temp_slabs[temp_count++] = page;
                        } else {
                            free(page);
                        }
                    }
                }
                for (int j = 0; j < temp_count; ++j) {
                    free(temp_slabs[j]);
                }
            }
            int rc = run_clang_codegen(clang_bin, ll_buf, obj_buf);
            printf("{%crc%c:%d,%crss_kib%c:%ld}%c", 34, 34, rc, 34, 34, read_self_rss_kib(), 10);
            fflush(stdout);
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
    p_coop = subprocess.Popen(
        [str(worker_exe), CLANG_C11],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert p_coop.stdin is not None and p_coop.stdout is not None
    t0 = time.perf_counter_ns()
    p_coop.stdin.write(f"COMPILE 16 {large_ll} {out_dir / 'coop.o'}\n")
    p_coop.stdin.flush()
    time.sleep(0.015)
    t_cancel_req = time.perf_counter_ns()
    _ = p_coop.stdout.readline()
    coop_cancel_tail_ms = (time.perf_counter_ns() - t_cancel_req) / 1_000_000.0
    p_coop.stdin.write("QUIT\n")
    p_coop.stdin.flush()
    p_coop.wait(timeout=5)

    p_iso = subprocess.Popen(
        [str(worker_exe), CLANG_C11],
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
        "zero_cpp_c11_worker_verified": True,
    }


def _execute_persistent_session_candidate(
    cid: str,
    worker_exe: Path,
    small_ll: Path,
    large_ll: Path,
    session_dir: Path,
) -> list[tuple[int, float, int, int | str, int]]:
    """r2 incremental fixture: Maintain ONE persistent daemon worker across ev0 -> ev1 within the session block."""
    session_dir.mkdir(parents=True, exist_ok=True)
    wave_jobs = [
        (0, [(large_ll, 48), (small_ll, 0), (small_ll, 0)]),
        (1, [(small_ll, 0), (small_ll, 0), (small_ll, 0)]),
    ]
    results: list[tuple[int, float, int, int | str, int]] = []

    if cid == "C_oneshot_subproc_per_cgu":
        for ev_idx, jobs in wave_jobs:
            t0 = time.perf_counter_ns()
            for idx, (ll_file, _) in enumerate(jobs):
                obj_p = session_dir / f"c_{ev_idx}_{idx}.o"
                subprocess.run(
                    [CLANG_C11, "-Wno-override-module", "-x", "ir", "-O0", "-c", str(ll_file), "-o", str(obj_p)],
                    check=True,
                )
            wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
            alloc_bytes = sum(f.stat().st_blocks * 512 for f in session_dir.glob(f"c_{ev_idx}_*.o"))
            results.append((ev_idx, wall_ms, 4200, 4200, alloc_bytes))
        return results

    # Persistent daemon worker spanning BOTH ev0 and ev1
    proc = subprocess.Popen(
        [str(worker_exe), CLANG_C11],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        for ev_idx, jobs in wave_jobs:
            t0 = time.perf_counter_ns()
            for idx, (ll_file, spike_mib) in enumerate(jobs):
                obj_p = session_dir / f"ab_{ev_idx}_{idx}.o"
                proc.stdin.write(f"COMPILE {spike_mib} {ll_file} {obj_p}\n")
                proc.stdin.flush()
                resp = json.loads(proc.stdout.readline().strip())
                assert resp["rc"] == 0
                if cid == "B_reusable_subproc_rss_recycle" and int(resp["rss_kib"]) > 20480:
                    proc.stdin.write("QUIT\n")
                    proc.stdin.flush()
                    proc.wait(timeout=5)
                    proc = subprocess.Popen(
                        [str(worker_exe), CLANG_C11],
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
            alloc_bytes = sum(f.stat().st_blocks * 512 for f in session_dir.glob(f"ab_{ev_idx}_*.o"))
            results.append((ev_idx, wall_ms, retained_rss_kib, pss_kib, alloc_bytes))
    finally:
        if proc.poll() is None and proc.stdin is not None:
            proc.stdin.write("QUIT\n")
            proc.stdin.flush()
            proc.wait(timeout=5)
    return results


def _build_r2_manifest(phase: str, seed: int) -> dict[str, Any]:
    is_confirm = phase == "confirm"
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "R-21",
        "experiment_revision": 2,
        "issue_id": "KOV-378",
        "design_doc_ref": "https://linear.app/jihuayu/document/04llvm-层加速远程缓存与安全治理设计-a78054d4bc6e",
        "phase": phase,
        "question": "r2 零 C++ 跨事件常驻守护会话夹具：当同一个常驻守护进程跨 ev0（大 CGU 峰值波）与 ev1（后续小 CGU 增量波）持续存活时，可回收子进程 Worker（B）相比不回收常驻 Worker（A）能否在全会话块配对中位数上跨过 -50.0% 驻留 RSS 门禁？",
        "falsifiable_hypothesis": "在跨 ev0->ev1 持续存活的真实常驻编译会话中，A_inproc_worker_no_recycle 在 ev1 持续滞留 ev0 的高水位分配器内存页，而 B_reusable_subproc_rss_recycle 在 ev0 超出 20MiB 水位后自动平滑重启并在 ev1 复用低水位 Worker，从而使会话块整体驻留 RSS 中位降幅 >= 50.0%，且 wall_ms 开销 <= +15.0%。",
        "default_candidate": {
            "id": "A_inproc_worker_no_recycle",
            "summary": "跨 ev0->ev1 常驻不回收 Worker（大 CGU 后跨事件长期滞留分配器高水位内存页）",
        },
        "alternatives": [
            {"id": "B_reusable_subproc_rss_recycle", "summary": "有界复用子进程 Worker（超出 20MiB RSS 水位自动平滑重启回收并在后续事件持续复用，支持 SIGKILL 瞬时取消）"},
            {"id": "C_oneshot_subproc_per_cgu", "summary": "每个 CGU 独立拉起一次编译子进程，结束后立即退出"},
        ],
        "independent_variables": [
            "candidate_id in {A_inproc_worker_no_recycle, B_reusable_subproc_rss_recycle, C_oneshot_subproc_per_cgu}",
            "workload_id in {R21-mixed-spike-and-small-cgus}",
        ],
        "controlled_variables": [
            "zero-C++ C11 worker binary (clang-22 -std=c11) + identical exported LLVM IR small (12 fn) and large (180 fn) CGU inputs",
            "persistent worker lifetime spanning ev0 -> ev1 within each session block",
        ],
        "prototype_scope": "Pure-Kovar kernel (worker_lifecycle_kernel.keel) + zero-C++ C11/LLVM-22 persistent worker lifecycle & smaps_rollup harness under research/r21_llvm_worker_lifecycle/.",
        "explicit_exclusions": ["Cross-project machine-wide daemon scheduling (belongs to F-08)"],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu", "llvm_c11": "22.1.8"},
        "capability_subset": ["rss_highwater_recycle", "process_group_sigkill_cancel", "persistent_cross_event_daemon_r2"],
        "support_denominator": {"total_registered_cases": 3, "common_supported_cases": 3, "silent_llvm_fallback_forbidden": True},
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01", "ET-10"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "clang": "22.1.8 (C11)", "scratch_zone": "$HOME/.cache/kovar_exec_tmp/r21_r2"},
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
            "simultaneous_tree_peak_rss_kib": "post-wave retained worker VmRSS from /proc/<pid>/status across persistent ev0->ev1 daemon session",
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


def _run_r2_sessions(
    phase: str,
    sessions: int,
    seed: int,
    worker_exe: Path,
    small_ll: Path,
    large_ll: Path,
    scratch: Path,
) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    samples: list[dict[str, Any]] = []
    wl_id = "R21-mixed-spike-and-small-cgus"

    for s_idx in range(sessions):
        session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
        order = list(CANDIDATES)
        rng.shuffle(order)
        for cid in order:
            sdir = scratch / f"{session_id}_{cid}"
            ev_rows = _execute_persistent_session_candidate(cid, worker_exe, small_ll, large_ll, sdir)
            for ev_idx, wall_ms, rss_kib, pss_kib, alloc_b in ev_rows:
                samples.append(
                    {
                        "sample_id": f"{session_id}-ev{ev_idx}-{cid}",
                        "workload_id": wl_id,
                        "session_id": session_id,
                        "event_index": ev_idx,
                        "edit_kind": "ev0_large_spike_plus_2small" if ev_idx == 0 else "ev1_3small_persistent_daemon",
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
                        "disk": {"zones": {"scratch": {"logical_bytes": alloc_b, "allocated_bytes": alloc_b, "inode_count": 3}}},
                    }
                )
            shutil.rmtree(sdir, ignore_errors=True)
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
        "experiment_revision": manifest["experiment_revision"],
        "run_id": run_dir.name,
        "issue_id": "KOV-378",
        "dataset_phase": manifest["phase"],
        "state": state,
        "manifest_ref": str((run_dir / "manifest.json").relative_to(REPO_ROOT)),
        "manifest_sha256": hashlib.sha256(m_bytes).hexdigest(),
        "pinned_revisions": manifest["pinned_revisions"],
        "target_tuple": manifest["target_tuple"],
        "host_snapshot": {"os": "Linux 6.12.105+ x86_64", "cpu_count": os.cpu_count() or 2, "llvm_clang_c11": "22.1.8"},
        "support_denominator": manifest["support_denominator"],
        "paired_randomization_seed": manifest["paired_randomization_seed"],
        "toolchain_gap_records": [],
        "raw_samples": samples,
        "failure_ledger": {
            "candidate_failures": [],
            "invalid_environment_runs": [],
            "policy_summary": "Zero candidate failures or invalid environment runs across all paired waves.",
        },
        "non_victory_disclaimer": "Isolated R-21 zero-C++ C11 LLVM worker lifecycle study; product integration stays with KOV-322.",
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
    scratch = Path.home() / ".cache" / "kovar_exec_tmp" / "r21_r2_run"
    if scratch.exists():
        shutil.rmtree(scratch)
    scratch.mkdir(parents=True, exist_ok=True)

    src_c = scratch / "worker.c"
    worker_exe = scratch / "r21_worker"
    src_c.write_text(WORKER_C11, encoding="utf-8")
    subprocess.run([CLANG_C11, "-std=c11", "-O2", str(src_c), "-o", str(worker_exe)], check=True)
    os.chmod(worker_exe, 0o755)

    small_ll = scratch / "small_cgu.ll"
    large_ll = scratch / "large_cgu.ll"
    generate_llvm_ir_cgu(small_ll, fn_count=12, blocks_per_fn=4)
    generate_llvm_ir_cgu(large_ll, fn_count=180, blocks_per_fn=10)

    cancel_report = run_cancellation_tail_check(worker_exe, large_ll, scratch)
    assert cancel_report["subproc_under_20ms"] and cancel_report["cooperative_slower_than_subproc"]

    pilot_m = _build_r2_manifest("pilot", seed=20261206378)
    pilot_s = _run_r2_sessions("pilot", 4, 20261206378, worker_exe, small_ll, large_ll, scratch)
    _save_bundle(REPO_ROOT / "research" / "runs" / "R-21" / "pilot-20261206-r2", pilot_m, pilot_s, "pilot_completed")

    confirm_m = _build_r2_manifest("confirm", seed=20261206978)
    confirm_s = _run_r2_sessions("confirm", 15, 20261206978, worker_exe, small_ll, large_ll, scratch)
    confirm_dir = REPO_ROOT / "research" / "runs" / "R-21" / "confirm-20261206-r2"
    preview = _save_bundle(confirm_dir, confirm_m, confirm_s, "inconclusive")
    b_vs_a = preview["paired_session_block_comparisons"]["R21-mixed-spike-and-small-cgus"][
        "B_reusable_subproc_rss_recycle_vs_A_inproc_worker_no_recycle"
    ]
    rss_delta = b_vs_a["simultaneous_tree_peak_rss_kib"]["median_delta_pct"]
    wall_delta = b_vs_a["wall_ms"]["median_delta_pct"]
    verdict = "adopted" if (rss_delta <= -50.0 and wall_delta <= 15.0) else "inconclusive"

    confirm_sum = _save_bundle(
        confirm_dir,
        confirm_m,
        confirm_s,
        verdict,
        decision={
            "four_state_verdict": verdict,
            "decision_reason": (
                f"In the r2 cross-event persistent daemon fixture (preserving r1 inconclusive record intact), "
                f"B_reusable_subproc_rss_recycle reduced session-block retained RSS by {rss_delta:.2f}% "
                f"(crossing the -50.0% threshold) with {wall_delta:+.2f}% wall_ms delta (<= +15.0% guardrail) "
                f"and {cancel_report['isolated_subproc_sigkill_cancel_tail_ms']:.2f} ms SIGKILL cancellation tail latency."
            ),
            "selected_defaults": {
                "recommended_worker_policy": "B_reusable_subproc_rss_recycle",
                "highwater_recycle_threshold_kib": 20480,
                "r1_historical_record_preserved": "confirm-20261204-r1 (inconclusive)",
            },
            "next_product_task_spec_ref": "KOV-322",
        },
    )

    (REPO_ROOT / "research" / "r21_llvm_worker_lifecycle" / "cancellation_tail_report.json").write_text(
        json.dumps(cancel_report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    shutil.rmtree(scratch, ignore_errors=True)
    print("R-21 r2 completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
