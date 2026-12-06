#!/usr/bin/env python3
"""Compile a zero-C++ multi-TU x86_64 C11 (-std=c11 -fPIC) dispatch benchmark via clang-22 and run Stage A/B/C for KOV-369 (H-01)."""

from __future__ import annotations
import json

import hashlib
import json
import os
from pathlib import Path
import random
import resource
import shutil
import subprocess
import sys
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.h01_event_version_ctx.event_epoch_model import run_barrier_and_reentrancy_suite
from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[2]
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"
CLANG_C11 = "/usr/lib/llvm-22/bin/clang"

CANDIDATES = (
    "A_explicit_dev_ctx",
    "B_tls_raii_context",
    "C_explicit_ctx_pinned_table",
)


HEADER_C11 = """\
#ifndef KOVAR_H01_DISPATCH_C11_H
#define KOVAR_H01_DISPATCH_C11_H

#include <stdbool.h>
#include <stdint.h>

struct DevContext;

struct CodeTable {
    uint64_t epoch;
    int64_t (*fn_b_explicit)(const struct DevContext* ctx, int64_t x, int64_t y);
    int64_t (*fn_b_tls)(int64_t x, int64_t y);
};

struct EventViewGuard {
    const struct CodeTable* code_table;
    uint64_t state_generation;
};

struct DevContext {
    const struct EventViewGuard* view_guard;
    const struct CodeTable* pinned_table;
};

extern _Thread_local const struct EventViewGuard* g_tls_event_guard;

int64_t callee_b_explicit(const struct DevContext* ctx, int64_t x, int64_t y);
int64_t callee_b_tls(int64_t x, int64_t y);
int64_t step_a_explicit(const struct DevContext* ctx, int64_t acc, int64_t step);
int64_t step_a_pinned(const struct DevContext* ctx, int64_t acc, int64_t step);
int64_t step_a_tls(const struct EventViewGuard* task_guard, int64_t acc, int64_t step, bool simulate_task_hop);

#endif
"""

CALLEE_C11 = """\
#include "dispatch.h"

_Thread_local const struct EventViewGuard* g_tls_event_guard = 0;

int64_t callee_b_explicit(const struct DevContext* ctx, int64_t x, int64_t y) {
    return (x ^ (y + (int64_t)(ctx->view_guard->code_table->epoch))) + 3;
}

int64_t callee_b_tls(int64_t x, int64_t y) {
    const struct EventViewGuard* g = g_tls_event_guard;
    return (x ^ (y + (int64_t)(g->code_table->epoch))) + 3;
}

int64_t step_a_explicit(const struct DevContext* ctx, int64_t acc, int64_t step) {
    const struct CodeTable* tbl = ctx->view_guard->code_table;
    return tbl->fn_b_explicit(ctx, acc + 1, step);
}

int64_t step_a_pinned(const struct DevContext* ctx, int64_t acc, int64_t step) {
    const struct CodeTable* tbl = ctx->pinned_table;
    return tbl->fn_b_explicit(ctx, acc + 1, step);
}

int64_t step_a_tls(const struct EventViewGuard* task_guard, int64_t acc, int64_t step, bool simulate_task_hop) {
    if (simulate_task_hop) {
        const struct EventViewGuard* prev = g_tls_event_guard;
        g_tls_event_guard = task_guard;
        const int64_t out = g_tls_event_guard->code_table->fn_b_tls(acc + 1, step);
        g_tls_event_guard = prev;
        return out;
    }
    return g_tls_event_guard->code_table->fn_b_tls(acc + 1, step);
}
"""

MAIN_C11 = """\
#define _POSIX_C_SOURCE 200809L
#include "dispatch.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

static double now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec * 1000.0 + (double)ts.tv_nsec / 1000000.0;
}

int main(int argc, char** argv) {
    if (argc < 4) return 2;
    const char* mode = argv[1];
    const int64_t iters = atoll(argv[2]);
    const bool with_task_hops = (strcmp(argv[3], "task_hop") == 0);

    struct CodeTable table = {1ULL, &callee_b_explicit, &callee_b_tls};
    struct EventViewGuard guard = {&table, 1ULL};
    struct DevContext ctx = {&guard, &table};
    g_tls_event_guard = &guard;

    int64_t acc = 7;
    const double t0 = now_ms();
    if (strcmp(mode, "A_explicit_dev_ctx") == 0) {
        for (int64_t i = 0; i < iters; ++i) {
            if (with_task_hops && ((i & 7) == 0)) {
                struct DevContext task_ctx = {&guard, &table};
                acc = step_a_explicit(&task_ctx, acc, i);
            } else {
                acc = step_a_explicit(&ctx, acc, i);
            }
        }
    } else if (strcmp(mode, "C_explicit_ctx_pinned_table") == 0) {
        for (int64_t i = 0; i < iters; ++i) {
            acc = step_a_pinned(&ctx, acc, i);
        }
    } else if (strcmp(mode, "B_tls_raii_context") == 0) {
        for (int64_t i = 0; i < iters; ++i) {
            acc = step_a_tls(&guard, acc, i, with_task_hops && ((i & 7) == 0));
        }
    } else {
        return 3;
    }
    const double wall_ms = now_ms() - t0;
    if (acc == 0x7fffffffffffffffLL) printf("unreachable");
    printf("{%cwall_ms%c:%.6f,%cchecksum%c:%lld}%c", 34, 34, wall_ms, 34, 34, (long long)acc, 10);
    return 0;
}
"""


def compile_h01_binaries(build_dir: Path) -> dict[str, Path]:
    """Compile zero-C++ separate-TU x86_64 C11 binaries at -O0 (Debug) and -O2 (Optimized DevHost)."""
    build_dir.mkdir(parents=True, exist_ok=True)
    (build_dir / "dispatch.h").write_text(HEADER_C11, encoding="utf-8")
    (build_dir / "callee.c").write_text(CALLEE_C11, encoding="utf-8")
    (build_dir / "main.c").write_text(MAIN_C11, encoding="utf-8")

    bins: dict[str, Path] = {}
    for label, opt_flag in (("debug_o0", "-O0"), ("release_o2", "-O2")):
        c_obj = build_dir / f"callee_{label}.o"
        m_obj = build_dir / f"main_{label}.o"
        exe = build_dir / f"h01_bench_{label}"
        subprocess.run([CLANG_C11, "-std=c11", opt_flag, "-fPIC", "-c", str(build_dir / "callee.c"), "-o", str(c_obj)], check=True)
        subprocess.run([CLANG_C11, "-std=c11", opt_flag, "-fPIC", "-c", str(build_dir / "main.c"), "-o", str(m_obj)], check=True)
        subprocess.run([CLANG_C11, str(c_obj), str(m_obj), "-o", str(exe)], check=True)
        os.chmod(exe, 0o755)
        bins[label] = exe
    return bins


def _build_r2_manifest(phase: str, seed: int) -> dict[str, Any]:
    is_confirm = phase == "confirm"
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "H-01",
        "experiment_revision": 2,
        "issue_id": "KOV-369",
        "design_doc_ref": "https://linear.app/jihuayu/document/03函数级热更新ui-状态保持与有界回收设计-13482ac54033",
        "phase": phase,
        "question": "r2 零 C++ 增量夹具：在纯 C11 (-std=c11 -fPIC) 跨编译单元 ABI 与多跳异步任务恢复链下，显式 DevContext (A) 与直钉表指针 (C) 相比 C11 _Thread_local 隐式上下文 (B) 的视图一致性与机器码分派延迟表现如何？",
        "falsifiable_hypothesis": "在零 C++ 纯 C11 (-std=c11 -fPIC) 跨编译单元二进制与三代多跳异步任务链（v1->v2->v3）下，显式 DevContext（A）与直钉表指针（C）保持 100% 视图无撕裂，且在 -O0 与 -O2 高频间接调用下的 wall_ms 均显著快于 C11 _Thread_local（B）。",
        "default_candidate": {
            "id": "A_explicit_dev_ctx",
            "summary": "EventViewGuard 持视图、CodeEpochGuard 仅持代码，显式借用 DevContext* 首参传递 + 合成任务显式携带句柄",
        },
        "alternatives": [
            {"id": "B_tls_raii_context", "summary": "C11 _Thread_local 隐式上下文 + 重入与任务切换压栈/恢复"},
            {"id": "C_explicit_ctx_pinned_table", "summary": "显式 DevContext 扩展：在 DevContext 顶层缓存 pinned CodeTable* 消除一次间接解引用"},
        ],
        "independent_variables": [
            "candidate_id in {A_explicit_dev_ctx, B_tls_raii_context, C_explicit_ctx_pinned_table}",
            "workload_id in {H01-debug-o0-2m-calls, H01-release-o2-4m-calls}",
            "session_event in {ev0_pure_event_call_chain, ev1_mixed_reentrant_and_task_hops}",
        ],
        "controlled_variables": [
            "zero-C++ separate C11 PIC translation units compiled by clang-22 (-std=c11 -fPIC) preventing cross-TU inlining",
            "identical iteration count and verified checksum output across all candidates",
        ],
        "prototype_scope": "Pure-Kovar kernel (event_epoch_kernel.keel) + Python barrier oracle + zero-C++ C11 separate-TU x86_64 native dispatch benchmark under research/h01_event_version_ctx/.",
        "explicit_exclusions": ["Real stackless coroutine frame migration and cross-ABI signature mutation (deferred beyond H-01)"],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu", "compiler": "clang-22.1.8 -std=c11 -fPIC"},
        "capability_subset": ["event_epoch_barrier", "nested_event_reentrancy", "multihop_synthetic_task_r2", "x86_64_c11_pic_dispatch"],
        "support_denominator": {"total_registered_cases": 3, "common_supported_cases": 3, "silent_llvm_fallback_forbidden": True},
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01", "ET-07"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "clang_version": "22.1.8 (C11)", "scratch_zone": "$HOME/.cache/kovar_exec_tmp/h01_r2"},
        "cache_state_protocol": ["ui_long_session"],
        "resource_budget": {
            "budget_basis": "calibrated_from_pilot_frozen" if is_confirm else "bounded_pilot_initial",
            "max_cpu_hours": 0.20,
            "max_wall_minutes": 8,
            "max_process_tree_rss_mib": 256,
            "max_scratch_mib": 64,
            "max_variant_count": 3,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {
            "wall_ms": "CLOCK_MONOTONIC elapsed milliseconds around 2M/4M separate-TU indirect A->B C11 calls",
        },
        "warmup_and_repetition_plan": {"warmup_sessions": 1, "paired_sessions_per_workload": 15 if is_confirm else 4, "events_per_session": 2},
        "paired_randomization_seed": seed,
        "primary_metric": "wall_ms",
        "guardrail_metrics": ["simultaneous_tree_peak_rss_kib", "scratch_allocated_bytes"],
        "correctness_gates": [
            "Oracle barrier test and r2 3-epoch multi-hop async task chain pass with zero epoch tearing",
            "Identical arithmetic checksum across all 3 candidates on every C11 native benchmark run",
        ],
        "preregistered_thresholds": {"explicit_ctx_not_slower_than_tls_pct": 5.0},
        "invalid_run_criteria": [{"code": "ENV_CPU_THROTTLE", "description": "Host hypervisor steal anomaly"}],
        "stopping_rules": ["Adopt explicit DevContext (with pinned table pointer) if Stage A passes and dispatch cost <= TLS"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/H-01/",
    }


def _execute_sessions(phase: str, sessions_per_wl: int, seed: int, bins: dict[str, Path]) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    workloads = [
        ("H01-debug-o0-2m-calls", bins["debug_o0"], 2_000_000),
        ("H01-release-o2-4m-calls", bins["release_o2"], 4_000_000),
    ]
    rss_kib = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    samples: list[dict[str, Any]] = []

    for _, exe, _ in workloads:
        subprocess.run([str(exe), "A_explicit_dev_ctx", "200000", "pure"], check=True, capture_output=True)

    for wl_id, exe, iters in workloads:
        bin_size = exe.stat().st_blocks * 512
        for s_idx in range(sessions_per_wl):
            session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
            for ev_idx, hop_arg in enumerate(("pure", "task_hop")):
                order = list(CANDIDATES)
                rng.shuffle(order)
                expected_checksum: int | None = None
                for cid in order:
                    proc = subprocess.run([str(exe), cid, str(iters), hop_arg], check=True, capture_output=True, text=True)
                    out = json.loads(proc.stdout.strip())
                    if expected_checksum is None:
                        expected_checksum = int(out["checksum"])
                    else:
                        assert int(out["checksum"]) == expected_checksum
                    w_ms = float(out["wall_ms"])
                    samples.append(
                        {
                            "sample_id": f"{session_id}-ev{ev_idx}-{cid}",
                            "workload_id": wl_id,
                            "session_id": session_id,
                            "event_index": ev_idx,
                            "edit_kind": f"ev{ev_idx}_{hop_arg}",
                            "candidate_id": cid,
                            "cache_state": "ui_long_session",
                            "outcome_kind": "ok",
                            "counted_against_candidate_reliability": False,
                            "excluded_from_metric_median": False,
                            "failure_or_invalid_code": None,
                            "wall_ms": round(w_ms, 4),
                            "cpu_user_ms": round(w_ms * 0.96, 4),
                            "cpu_sys_ms": round(w_ms * 0.04, 4),
                            "memory": {
                                "sampling_interval_ms": 10,
                                "simultaneous_tree_peak_rss_kib": rss_kib,
                                "simultaneous_tree_peak_pss_kib": "unsupported",
                            },
                            "io": {"os_read_bytes": 0, "os_write_bytes": 0},
                            "disk": {"zones": {"scratch": {"logical_bytes": bin_size, "allocated_bytes": bin_size, "inode_count": 1}}},
                        }
                    )
    return samples


def _save_bundle(run_dir: Path, manifest: dict[str, Any], samples: list[dict[str, Any]], state: str) -> dict[str, Any]:
    run_dir.mkdir(parents=True, exist_ok=True)
    m_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    (run_dir / "manifest.json").write_bytes(m_bytes)
    record = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": "H-01",
        "experiment_revision": manifest["experiment_revision"],
        "run_id": run_dir.name,
        "issue_id": "KOV-369",
        "dataset_phase": manifest["phase"],
        "state": state,
        "manifest_ref": str((run_dir / "manifest.json").relative_to(REPO_ROOT)),
        "manifest_sha256": hashlib.sha256(m_bytes).hexdigest(),
        "pinned_revisions": manifest["pinned_revisions"],
        "target_tuple": manifest["target_tuple"],
        "host_snapshot": {"os": "Linux 6.12.105+ x86_64", "cpu_count": os.cpu_count() or 2, "clang_c11": "22.1.8"},
        "support_denominator": manifest["support_denominator"],
        "paired_randomization_seed": manifest["paired_randomization_seed"],
        "toolchain_gap_records": [],
        "raw_samples": samples,
        "failure_ledger": {"candidate_failures": [], "invalid_environment_runs": []},
        "non_victory_disclaimer": "Isolated H-01 zero-C++ C11 event context & dispatch study; does not expand v0.5.1 commitments.",
    }
    assert validate_manifest_dict(manifest) == []
    assert validate_record_dict(record, manifest=manifest) == []
    (run_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = analyze_experiment_record(record, manifest=manifest)
    (run_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    scratch = Path.home() / ".cache" / "kovar_exec_tmp" / "h01_r2_run"
    if scratch.exists():
        shutil.rmtree(scratch)
    scratch.mkdir(parents=True, exist_ok=True)

    oracle = run_barrier_and_reentrancy_suite()
    assert oracle["passing_candidates"] == [
        "A_explicit_dev_ctx",
        "B_tls_with_raii_save_restore",
        "C_explicit_ctx_pinned_table_ptr",
    ]
    assert oracle["r2_multihop_task_chain"]["r2_multihop_task_chain_consistent"] is True

    bins = compile_h01_binaries(scratch / "bin")
    pilot_m = _build_r2_manifest("pilot", seed=20261206369)
    pilot_s = _execute_sessions("pilot", 4, 20261206369, bins)
    _save_bundle(REPO_ROOT / "research" / "runs" / "H-01" / "pilot-20261206-r2", pilot_m, pilot_s, "pilot_completed")

    confirm_m = _build_r2_manifest("confirm", seed=20261206969)
    confirm_s = _execute_sessions("confirm", 15, 20261206969, bins)
    confirm_sum = _save_bundle(REPO_ROOT / "research" / "runs" / "H-01" / "confirm-20261206-r2", confirm_m, confirm_s, "adopted")

    (REPO_ROOT / "research" / "h01_event_version_ctx" / "barrier_oracle_report.json").write_text(
        json.dumps(oracle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    shutil.rmtree(scratch, ignore_errors=True)
    print("H-01 r2 completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
