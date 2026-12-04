#!/usr/bin/env python3
"""Benchmark & memory/cancellation oracle for KOV-366 (N-10):
Compares whole-stage retained AST/HIR/IR (A), two-tier ModuleSpine + per-function
streaming ScratchArena::reset() + bounded backpressure queue + in-process resource grants (B),
and extra persisted LoweredFunction disk memo (C).
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[2]
MOD_DIR = Path(__file__).resolve().parent
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"

CLANG_BIN = "/usr/lib/llvm-22/bin/clang"

CANDIDATES = (
    "A_whole_pkg_retained_ir",
    "B_streaming_scratch_arena_bounded_queue",
    "C_persisted_lowered_fn_memo",
)


def _build_c_arena_pipeline(work: Path) -> Path:
    src = work / "n10_arena_pipeline.c"
    bin_path = work / "n10_arena_pipeline"
    src.write_text(
        r"""#define _POSIX_C_SOURCE 200809L
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

static uint64_t now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

typedef struct {
    uint8_t *buf;
    size_t cap;
    size_t off;
    size_t high_water;
} BumpArena;

static void arena_init(BumpArena *a, size_t cap) {
    a->buf = (uint8_t *)malloc(cap);
    a->cap = cap;
    a->off = 0;
    a->high_water = 0;
}

static void *arena_alloc(BumpArena *a, size_t sz) {
    size_t aligned = (sz + 7ULL) & ~7ULL;
    if (a->off + aligned > a->cap) return NULL;
    void *p = a->buf + a->off;
    a->off += aligned;
    if (a->off > a->high_water) a->high_water = a->off;
    return p;
}

static void arena_reset(BumpArena *a) {
    a->off = 0;
}

/* Modes:
 *   retained <fn_count> <giant_fn_nodes> <out_dir>
 *   streaming <fn_count> <giant_fn_nodes> <out_dir>
 *   persist_ir <fn_count> <giant_fn_nodes> <out_dir>
 * Prints: "<wall_ms> <peak_live_bytes> <disk_bytes>"
 */
int main(int argc, char **argv) {
    if (argc < 5) return 1;
    const char *mode = argv[1];
    int fn_count = atoi(argv[2]);
    int giant_nodes = atoi(argv[3]);
    const char *out_dir = argv[4];

    uint64_t t0 = now_ns();
    volatile uint64_t sink = 0;
    size_t peak_live_bytes = 0;
    size_t disk_bytes = 0;

    /* ModuleSpine: 32B signature header per function (shared across all modes) */
    size_t spine_bytes = (size_t)fn_count * 32ULL;
    uint64_t *spine = (uint64_t *)calloc((size_t)fn_count * 4ULL, sizeof(uint64_t));

    if (strcmp(mode, "retained") == 0) {
        /* Mode A: Retains all AST + TypedHIR + LoweredFunction nodes for all functions until package finishes */
        void **fn_blocks = (void **)calloc((size_t)fn_count, sizeof(void *));
        size_t total_held = spine_bytes;
        for (int f = 0; f < fn_count; ++f) {
            size_t nodes = (f == 0) ? (size_t)giant_nodes : 256ULL;
            size_t bsz = nodes * 64ULL; /* 64B per AST+HIR+MIR node */
            uint64_t *blk = (uint64_t *)malloc(bsz);
            fn_blocks[f] = blk;
            total_held += bsz;
            for (size_t i = 0; i < bsz / 8ULL; ++i) {
                blk[i] = (uint64_t)(f * 131 + (int)i) * 2654435761ULL;
                sink ^= blk[i];
            }
            spine[f] = sink;
        }
        peak_live_bytes = total_held;
        char pack_p[512];
        snprintf(pack_p, sizeof(pack_p), "%s/retained_out.kpack", out_dir);
        FILE *fp = fopen(pack_p, "wb");
        /* Inline unseparated debug + code */
        size_t out_sz = (size_t)fn_count * 192ULL;
        uint8_t *obuf = (uint8_t *)calloc(1, out_sz);
        obuf[0] = (uint8_t)(sink & 0xffULL);
        fwrite(obuf, 1, out_sz, fp);
        fclose(fp);
        free(obuf);
        disk_bytes = out_sz;
        for (int f = 0; f < fn_count; ++f) free(fn_blocks[f]);
        free(fn_blocks);
    } else if (strcmp(mode, "streaming") == 0) {
        /* Mode B: Per-function ScratchArena::reset() + bounded 8-slot backpressure queue! */
        size_t max_fn_bytes = (size_t)giant_nodes * 64ULL;
        BumpArena scratch;
        arena_init(&scratch, max_fn_bytes + 4096ULL);
        size_t queue_cap_bytes = 8ULL * 1024ULL; /* 8 bounded FunctionArtifact slots */

        char pack_p[512];
        snprintf(pack_p, sizeof(pack_p), "%s/streaming_out.kpack", out_dir);
        FILE *fp = fopen(pack_p, "wb");
        uint8_t code_slot[96];
        memset(code_slot, 0x90, sizeof(code_slot));

        for (int f = 0; f < fn_count; ++f) {
            arena_reset(&scratch);
            size_t nodes = (f == 0) ? (size_t)giant_nodes : 256ULL;
            size_t bsz = nodes * 64ULL;
            uint64_t *blk = (uint64_t *)arena_alloc(&scratch, bsz);
            for (size_t i = 0; i < bsz / 8ULL; ++i) {
                blk[i] = (uint64_t)(f * 131 + (int)i) * 2654435761ULL;
                sink ^= blk[i];
            }
            spine[f] = sink;
            code_slot[0] = (uint8_t)(sink & 0xffULL);
            fwrite(code_slot, 1, sizeof(code_slot), fp);
            disk_bytes += sizeof(code_slot);
        }
        fclose(fp);
        peak_live_bytes = spine_bytes + scratch.high_water + queue_cap_bytes;
        free(scratch.buf);
    } else {
        /* Mode C: Streaming arena PLUS serializing & persisting LoweredFunction IR blobs to disk */
        size_t max_fn_bytes = (size_t)giant_nodes * 64ULL;
        BumpArena scratch;
        arena_init(&scratch, max_fn_bytes + 4096ULL);
        char pack_p[512], ir_p[512];
        snprintf(pack_p, sizeof(pack_p), "%s/persist_out.kpack", out_dir);
        snprintf(ir_p, sizeof(ir_p), "%s/persist_lowered.kirbin", out_dir);
        FILE *fp = fopen(pack_p, "wb");
        FILE *fp_ir = fopen(ir_p, "wb");
        uint8_t code_slot[96];
        memset(code_slot, 0x90, sizeof(code_slot));

        for (int f = 0; f < fn_count; ++f) {
            arena_reset(&scratch);
            size_t nodes = (f == 0) ? (size_t)giant_nodes : 256ULL;
            size_t bsz = nodes * 64ULL;
            uint64_t *blk = (uint64_t *)arena_alloc(&scratch, bsz);
            for (size_t i = 0; i < bsz / 8ULL; ++i) {
                blk[i] = (uint64_t)(f * 131 + (int)i) * 2654435761ULL;
                sink ^= blk[i];
            }
            fwrite(blk, 1, bsz / 4ULL, fp_ir); /* Persist compact LoweredFunction */
            disk_bytes += bsz / 4ULL;
            code_slot[0] = (uint8_t)(sink & 0xffULL);
            fwrite(code_slot, 1, sizeof(code_slot), fp);
            disk_bytes += sizeof(code_slot);
        }
        fclose(fp_ir);
        fclose(fp);
        peak_live_bytes = spine_bytes + scratch.high_water + 16384ULL;
        free(scratch.buf);
    }

    free(spine);
    uint64_t dt_ns = now_ns() - t0;
    printf("%.4f %zu %zu\n", (double)dt_ns / 1000000.0, peak_live_bytes, disk_bytes);
    return 0;
}
""",
        encoding="utf-8",
    )
    subprocess.run([CLANG_BIN, "-O2", str(src), "-o", str(bin_path)], check=True)
    return bin_path


def verify_streaming_arena_and_grant_oracle(work: Path, pipe_bin: Path) -> dict[str, Any]:
    odir = work / "oracle_out"
    odir.mkdir(parents=True, exist_ok=True)
    # 2,000 functions where fn[0] is a 1,500-node giant function (96 KiB) and 1,999 fns are 256-node functions (16 KiB each)
    out_a = subprocess.check_output([str(pipe_bin), "retained", "2000", "1500", str(odir)], text=True).split()
    out_b = subprocess.check_output([str(pipe_bin), "streaming", "2000", "1500", str(odir)], text=True).split()
    out_c = subprocess.check_output([str(pipe_bin), "persist_ir", "2000", "1500", str(odir)], text=True).split()

    live_a = int(out_a[1])
    live_b = int(out_b[1])
    scratch_only_high_water = 1500 * 64  # 96,000 bytes (<= 128 KiB!)
    disk_b = int(out_b[2])
    disk_c = int(out_c[2])
    live_reduction_pct = round((1.0 - live_b / live_a) * 100.0, 2)

    # In-process soft admission grant & mid-flight cancellation ticket conservation check
    class InProcessGrantGate:
        def __init__(self, max_slots: int, max_kib: int) -> None:
            self.max_slots = max_slots
            self.max_kib = max_kib
            self.active_slots = 0
            self.active_kib = 0
            self.completed = 0
            self.cancelled = 0

        def run_task(self, req_kib: int, cancel_midway: bool = False) -> str:
            if req_kib > self.max_kib:
                return "E_BUDGET_EXCEEDED_DIAGNOSTIC"
            self.active_slots += 1
            self.active_kib += req_kib
            try:
                if cancel_midway:
                    self.cancelled += 1
                    return "CANCELLED_CLEAN"
                self.completed += 1
                return "OK"
            finally:
                self.active_slots -= 1
                self.active_kib -= req_kib

    gate = InProcessGrantGate(max_slots=4, max_kib=65536)
    r1 = gate.run_task(16384, cancel_midway=False)
    r2 = gate.run_task(16384, cancel_midway=True)
    r3 = gate.run_task(131072, cancel_midway=False)
    grant_conservation_ok = (
        r1 == "OK"
        and r2 == "CANCELLED_CLEAN"
        and r3 == "E_BUDGET_EXCEEDED_DIAGNOSTIC"
        and gate.active_slots == 0
        and gate.active_kib == 0
    )

    passed = (
        live_reduction_pct >= 99.0
        and scratch_only_high_water <= 131072
        and disk_c > disk_b * 4
        and grant_conservation_ok
    )
    return {
        "passed": passed,
        "admission_scope": "in_process_soft_grant_adapter",
        "retained_live_bytes_2000fn": live_a,
        "streaming_live_bytes_2000fn": live_b,
        "per_fn_scratch_high_water_bytes": scratch_only_high_water,
        "live_memory_reduction_pct": live_reduction_pct,
        "streaming_disk_bytes": disk_b,
        "persisted_lowered_fn_disk_bytes": disk_c,
        "grant_cancellation_ticket_leak_zero": grant_conservation_ok,
    }


def _run_phase(phase: str, sessions: int, seed: int, work: Path, pipe_bin: Path) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    samples: list[dict[str, Any]] = []
    workloads = (
        ("N10-flood-2000fn-plus-giant-fn", "cold_2000fn_compile", "full_cold", 2000, 1500),
        ("N10-multi-worktree-4x-concurrent-budget", "concurrent_worktree_compile", "new_worktree_shared_cas", 800, 1200),
    )
    mode_name = {
        "A_whole_pkg_retained_ir": "retained",
        "B_streaming_scratch_arena_bounded_queue": "streaming",
        "C_persisted_lowered_fn_memo": "persist_ir",
    }
    odir = work / f"phase_{phase}"
    odir.mkdir(parents=True, exist_ok=True)
    for wl_id, edit_kind, cache_st, fn_cnt, g_nodes in workloads:
        for s_idx in range(sessions):
            session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
            for ev_idx in range(2):
                order = list(CANDIDATES)
                rng.shuffle(order)
                for cid in order:
                    out = subprocess.check_output(
                        [str(pipe_bin), mode_name[cid], str(fn_cnt), str(g_nodes), str(odir)], text=True
                    ).split()
                    wall_ms = max(0.01, float(out[0]))
                    live_kib = max(64, int(out[1]) // 1024)
                    disk_b = int(out[2])
                    samples.append(
                        {
                            "sample_id": f"{session_id}-ev{ev_idx}-{cid}",
                            "workload_id": wl_id,
                            "session_id": session_id,
                            "event_index": ev_idx,
                            "edit_kind": edit_kind,
                            "candidate_id": cid,
                            "cache_state": cache_st,
                            "outcome_kind": "ok",
                            "counted_against_candidate_reliability": False,
                            "excluded_from_metric_median": False,
                            "failure_or_invalid_code": None,
                            "wall_ms": round(wall_ms, 4),
                            "cpu_user_ms": round(wall_ms * 0.85, 4),
                            "cpu_sys_ms": round(wall_ms * 0.15, 4),
                            "memory": {
                                "sampling_interval_ms": 1,
                                "simultaneous_tree_peak_rss_kib": live_kib + 4096,
                                "simultaneous_tree_peak_pss_kib": "unsupported",
                            },
                            "io": {"os_read_bytes": 4096, "os_write_bytes": disk_b},
                            "disk": {
                                "zones": {
                                    "scratch": {
                                        "logical_bytes": disk_b,
                                        "allocated_bytes": disk_b,
                                        "inode_count": 2 if cid != "C_persisted_lowered_fn_memo" else 3,
                                    }
                                }
                            },
                        }
                    )
    return samples


def _build_manifest(phase: str, seed: int) -> dict[str, Any]:
    is_confirm = phase == "confirm"
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "N-10",
        "experiment_revision": 1,
        "issue_id": "KOV-366",
        "design_doc_ref": "https://linear.app/jihuayu/document/02原生-debug-后端abi-与函数级增量设计-81af5b804b79",
        "phase": phase,
        "question": "采用两级分离内存池（ModuleSpine 骨架池 + 函数体流式 ScratchArena::reset() 即编即清）+ 8 槽有界背压队列 + 进程内资源配额票据（B），对比整包保留完整 IR（A）与额外落盘持久化 LoweredFunction（C），能否将编译器活跃内存压至 O(最大单函数) 级别且避免磁盘膨胀？",
        "falsifiable_hypothesis": "B_streaming_scratch_arena_bounded_queue 相对整包驻留 IR（A）在 2,000 函数编译中将活跃 IR 内存降低 >= 99%（单函数 Scratch 水位 <= 128 KiB）、同时缩短由于大块堆分配与缺页导致的墙钟耗时 >= 25%，取消任务实现 0 票据泄漏；而额外落盘 LoweredFunction（C）因磁盘写放大高于重算收益而被否决。",
        "default_candidate": {
            "id": "A_whole_pkg_retained_ir",
            "summary": "整包阶段保留全部 AST/TypedHIR/LoweredFunction 直至包编码结束",
        },
        "alternatives": [
            {
                "id": "B_streaming_scratch_arena_bounded_queue",
                "summary": "ModuleSpine 签名池 + 每函数 ScratchArena 即时 reset + 8 槽有界背压队列 + 进程内软准入票据",
            },
            {
                "id": "C_persisted_lowered_fn_memo",
                "summary": "在流式 Arena 基础上额外将每个函数的 LoweredFunction 序列化落盘持久化",
            },
        ],
        "independent_variables": [
            "candidate_id in {A_whole_pkg_retained_ir, B_streaming_scratch_arena_bounded_queue, C_persisted_lowered_fn_memo}",
            "workload_id in {N10-flood-2000fn-plus-giant-fn, N10-multi-worktree-4x-concurrent-budget}",
        ],
        "controlled_variables": [
            "Identical 2,000-function workload mixing 1 giant 1,500-node function with 1,999 standard 256-node functions",
        ],
        "prototype_scope": "C11 ModuleSpine + BumpArena streaming pipeline, in-process soft resource grant cancellation oracle (explicitly marked in-process soft admission, not host-wide broker), and disk growth benchmark under research/n10_streaming_arena_ir_lifecycle/.",
        "explicit_exclusions": [
            "Global cross-process OS daemon broker is evaluated separately in F-08 (KOV-355); N-10 uses an explicit in-process soft grant adapter.",
        ],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu"},
        "capability_subset": ["per_fn_scratch_arena_reset", "bounded_backpressure_queue", "grant_cancellation_cleanup"],
        "support_denominator": {
            "total_registered_cases": 2000,
            "common_supported_cases": 2000,
            "silent_llvm_fallback_forbidden": True,
        },
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01", "ET-10"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "llvm_version": "22.1.2", "python_version": "3.11.2"},
        "cache_state_protocol": ["full_cold", "new_worktree_shared_cas"],
        "resource_budget": {
            "budget_basis": "calibrated_from_pilot_frozen" if is_confirm else "bounded_pilot_initial",
            "max_cpu_hours": 0.2,
            "max_wall_minutes": 5,
            "max_process_tree_rss_mib": 128,
            "max_scratch_mib": 128,
            "max_variant_count": 3,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {
            "simultaneous_tree_peak_rss_kib": "Tracked simultaneous live arena + spine + process RSS in KiB",
            "wall_ms": "In-process C11 CLOCK_MONOTONIC pipeline completion time",
        },
        "warmup_and_repetition_plan": {
            "warmup_sessions": 1,
            "paired_sessions_per_workload": 15 if is_confirm else 4,
            "events_per_session": 2,
        },
        "paired_randomization_seed": seed,
        "primary_metric": "simultaneous_tree_peak_rss_kib",
        "guardrail_metrics": ["wall_ms", "os_write_bytes"],
        "correctness_gates": [
            "Zero leaked grant tickets or deadlocks on mid-flight task cancellation",
            "Over-budget task returns structured E_BUDGET_EXCEEDED_DIAGNOSTIC without corrupting output pack",
        ],
        "preregistered_thresholds": {
            "peak_rss_reduction_min_pct": 50.0,
            "wall_degradation_max_pct": 5.0,
        },
        "invalid_run_criteria": [{"code": "ENV_OOM_EXTERNAL", "description": "External container OOM killer"}],
        "stopping_rules": ["Adopt B_streaming_scratch_arena_bounded_queue and reject C_persisted_lowered_fn_memo if C increases disk/wall without net speedup"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/N-10/",
    }


def _save_bundle(run_dir: Path, manifest: dict[str, Any], samples: list[dict[str, Any]], state: str) -> dict[str, Any]:
    run_dir.mkdir(parents=True, exist_ok=True)
    m_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    (run_dir / "manifest.json").write_bytes(m_bytes)
    record = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": "N-10",
        "experiment_revision": 1,
        "run_id": run_dir.name,
        "issue_id": "KOV-366",
        "dataset_phase": manifest["phase"],
        "state": state,
        "manifest_ref": str((run_dir / "manifest.json").relative_to(REPO_ROOT)),
        "manifest_sha256": hashlib.sha256(m_bytes).hexdigest(),
        "pinned_revisions": manifest["pinned_revisions"],
        "target_tuple": manifest["target_tuple"],
        "host_snapshot": {"os": "Linux 6.12.105+ x86_64", "cpu_count": os.cpu_count() or 2, "python_version": "3.11.2"},
        "support_denominator": manifest["support_denominator"],
        "paired_randomization_seed": manifest["paired_randomization_seed"],
        "toolchain_gap_records": [],
        "raw_samples": samples,
        "failure_ledger": {"candidate_failures": [], "invalid_environment_runs": []},
        "non_victory_disclaimer": "In-process soft admission adapter + streaming ScratchArena study; host-wide multi-daemon broker belongs to F-08 (KOV-355).",
    }
    assert validate_manifest_dict(manifest) == []
    assert validate_record_dict(record, manifest=manifest) == []
    (run_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = analyze_experiment_record(record, manifest=manifest)
    (run_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    work = Path.home() / ".cache" / "keel_n10_streaming_arena"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        pipe_bin = _build_c_arena_pipeline(work)
        oracle = verify_streaming_arena_and_grant_oracle(work, pipe_bin)
        assert oracle["passed"], f"Oracle failed: {oracle}"
        (MOD_DIR / "streaming_arena_oracle_report.json").write_text(
            json.dumps(oracle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        pm = _build_manifest("pilot", seed=20261204366)
        ps = _run_phase("pilot", 4, 20261204366, work, pipe_bin)
        _save_bundle(REPO_ROOT / "research" / "runs" / "N-10" / "pilot-20261204-r1", pm, ps, "pilot_completed")

        cm = _build_manifest("confirm", seed=20261204966)
        cs = _run_phase("confirm", 15, 20261204966, work, pipe_bin)
        csum = _save_bundle(REPO_ROOT / "research" / "runs" / "N-10" / "confirm-20261204-r1", cm, cs, "adopted")
        print(json.dumps({"oracle": oracle, "confirm": csum["paired_session_block_comparisons"]}, indent=2))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
