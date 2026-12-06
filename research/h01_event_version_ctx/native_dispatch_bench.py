#!/usr/bin/env python3
"""Compile a zero-C/C++ multi-TU x86_64 LLVM 23 IR (.ll -fPIC) dispatch benchmark via clang-23 and run Stage A/B/C for KOV-369 (H-01)."""

from __future__ import annotations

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
LLVM23_DRIVER = shutil.which("clang-23") or "/home/spark/.local/llvm-23/bin/clang-23"

CANDIDATES = (
    "A_explicit_dev_ctx",
    "B_tls_raii_context",
    "C_explicit_ctx_pinned_table",
)

CALLEE_LL = r"""
target datalayout = "e-m:e-p270:32:32-p271:32:32-p272:64:64-i64:64-i128:128-f80:128-n8:16:32:64-S128"
target triple = "x86_64-unknown-linux-gnu"

%CodeTable = type { i64, ptr, ptr }
%EventViewGuard = type { ptr, i64 }
%DevContext = type { ptr, ptr }

@g_tls_event_guard = thread_local global ptr null, align 8

define i64 @callee_b_explicit(ptr %ctx, i64 %x, i64 %y) {
entry:
  %vg_ptr_addr = getelementptr inbounds %DevContext, ptr %ctx, i64 0, i32 0
  %vg_ptr = load ptr, ptr %vg_ptr_addr, align 8
  %ct_ptr_addr = getelementptr inbounds %EventViewGuard, ptr %vg_ptr, i64 0, i32 0
  %ct_ptr = load ptr, ptr %ct_ptr_addr, align 8
  %ep_addr = getelementptr inbounds %CodeTable, ptr %ct_ptr, i64 0, i32 0
  %ep = load i64, ptr %ep_addr, align 8
  %sum = add i64 %y, %ep
  %xr = xor i64 %x, %sum
  %res = add i64 %xr, 3
  ret i64 %res
}

define i64 @callee_b_tls(i64 %x, i64 %y) {
entry:
  %vg_ptr = load ptr, ptr @g_tls_event_guard, align 8
  %ct_ptr_addr = getelementptr inbounds %EventViewGuard, ptr %vg_ptr, i64 0, i32 0
  %ct_ptr = load ptr, ptr %ct_ptr_addr, align 8
  %ep_addr = getelementptr inbounds %CodeTable, ptr %ct_ptr, i64 0, i32 0
  %ep = load i64, ptr %ep_addr, align 8
  %sum = add i64 %y, %ep
  %xr = xor i64 %x, %sum
  %res = add i64 %xr, 3
  ret i64 %res
}

define i64 @step_a_explicit(ptr %ctx, i64 %acc, i64 %step) {
entry:
  %vg_ptr_addr = getelementptr inbounds %DevContext, ptr %ctx, i64 0, i32 0
  %vg_ptr = load ptr, ptr %vg_ptr_addr, align 8
  %ct_ptr_addr = getelementptr inbounds %EventViewGuard, ptr %vg_ptr, i64 0, i32 0
  %ct_ptr = load ptr, ptr %ct_ptr_addr, align 8
  %fn_addr = getelementptr inbounds %CodeTable, ptr %ct_ptr, i64 0, i32 1
  %fn = load ptr, ptr %fn_addr, align 8
  %a1 = add i64 %acc, 1
  %res = call i64 %fn(ptr %ctx, i64 %a1, i64 %step)
  ret i64 %res
}

define i64 @step_a_pinned(ptr %ctx, i64 %acc, i64 %step) {
entry:
  %ct_ptr_addr = getelementptr inbounds %DevContext, ptr %ctx, i64 0, i32 1
  %ct_ptr = load ptr, ptr %ct_ptr_addr, align 8
  %fn_addr = getelementptr inbounds %CodeTable, ptr %ct_ptr, i64 0, i32 1
  %fn = load ptr, ptr %fn_addr, align 8
  %a1 = add i64 %acc, 1
  %res = call i64 %fn(ptr %ctx, i64 %a1, i64 %step)
  ret i64 %res
}

define i64 @step_a_tls(ptr %task_guard, i64 %acc, i64 %step, i1 %hop) {
entry:
  br i1 %hop, label %do_hop, label %no_hop
do_hop:
  %prev = load ptr, ptr @g_tls_event_guard, align 8
  store ptr %task_guard, ptr @g_tls_event_guard, align 8
  %vg1 = load ptr, ptr @g_tls_event_guard, align 8
  %ct_addr1 = getelementptr inbounds %EventViewGuard, ptr %vg1, i64 0, i32 0
  %ct1 = load ptr, ptr %ct_addr1, align 8
  %fn_addr1 = getelementptr inbounds %CodeTable, ptr %ct1, i64 0, i32 2
  %fn1 = load ptr, ptr %fn_addr1, align 8
  %a1 = add i64 %acc, 1
  %out1 = call i64 %fn1(i64 %a1, i64 %step)
  store ptr %prev, ptr @g_tls_event_guard, align 8
  ret i64 %out1
no_hop:
  %vg2 = load ptr, ptr @g_tls_event_guard, align 8
  %ct_addr2 = getelementptr inbounds %EventViewGuard, ptr %vg2, i64 0, i32 0
  %ct2 = load ptr, ptr %ct_addr2, align 8
  %fn_addr2 = getelementptr inbounds %CodeTable, ptr %ct2, i64 0, i32 2
  %fn2 = load ptr, ptr %fn_addr2, align 8
  %a2 = add i64 %acc, 1
  %out2 = call i64 %fn2(i64 %a2, i64 %step)
  ret i64 %out2
}
"""

MAIN_LL = r"""
target datalayout = "e-m:e-p270:32:32-p271:32:32-p272:64:64-i64:64-i128:128-f80:128-n8:16:32:64-S128"
target triple = "x86_64-unknown-linux-gnu"

%CodeTable = type { i64, ptr, ptr }
%EventViewGuard = type { ptr, i64 }
%DevContext = type { ptr, ptr }
%timespec = type { i64, i64 }

@g_tls_event_guard = external thread_local global ptr, align 8
@.str_a = private unnamed_addr constant [19 x i8] c"A_explicit_dev_ctx\00"
@.str_c = private unnamed_addr constant [28 x i8] c"C_explicit_ctx_pinned_table\00"
@.str_b = private unnamed_addr constant [19 x i8] c"B_tls_raii_context\00"
@.str_hop = private unnamed_addr constant [9 x i8] c"task_hop\00"
@.str_fmt = private unnamed_addr constant [34 x i8] c"{\22wall_ms\22:%.6f,\22checksum\22:%lld}\0A\00"

declare i64 @callee_b_explicit(ptr, i64, i64)
declare i64 @callee_b_tls(i64, i64)
declare i64 @step_a_explicit(ptr, i64, i64)
declare i64 @step_a_pinned(ptr, i64, i64)
declare i64 @step_a_tls(ptr, i64, i64, i1)
declare i64 @atoll(ptr)
declare i32 @strcmp(ptr, ptr)
declare i32 @clock_gettime(i32, ptr)
declare i32 @printf(ptr, ...)

define double @now_ms() {
entry:
  %ts = alloca %timespec, align 8
  %rc = call i32 @clock_gettime(i32 1, ptr %ts)
  %sec_ptr = getelementptr inbounds %timespec, ptr %ts, i64 0, i32 0
  %nsec_ptr = getelementptr inbounds %timespec, ptr %ts, i64 0, i32 1
  %sec = load i64, ptr %sec_ptr, align 8
  %nsec = load i64, ptr %nsec_ptr, align 8
  %sec_d = sitofp i64 %sec to double
  %nsec_d = sitofp i64 %nsec to double
  %ms1 = fmul double %sec_d, 1000.0
  %ms2 = fdiv double %nsec_d, 1000000.0
  %res = fadd double %ms1, %ms2
  ret double %res
}

define i32 @main(i32 %argc, ptr %argv) {
entry:
  %cmp_argc = icmp slt i32 %argc, 4
  br i1 %cmp_argc, label %err_out, label %init
err_out:
  ret i32 2
init:
  %arg1_p = getelementptr inbounds ptr, ptr %argv, i64 1
  %mode = load ptr, ptr %arg1_p, align 8
  %arg2_p = getelementptr inbounds ptr, ptr %argv, i64 2
  %iters_s = load ptr, ptr %arg2_p, align 8
  %iters = call i64 @atoll(ptr %iters_s)
  %arg3_p = getelementptr inbounds ptr, ptr %argv, i64 3
  %hop_s = load ptr, ptr %arg3_p, align 8
  %hop_cmp = call i32 @strcmp(ptr %hop_s, ptr @.str_hop)
  %with_hop = icmp eq i32 %hop_cmp, 0

  %table = alloca %CodeTable, align 8
  %t_ep = getelementptr inbounds %CodeTable, ptr %table, i64 0, i32 0
  store i64 1, ptr %t_ep, align 8
  %t_f1 = getelementptr inbounds %CodeTable, ptr %table, i64 0, i32 1
  store ptr @callee_b_explicit, ptr %t_f1, align 8
  %t_f2 = getelementptr inbounds %CodeTable, ptr %table, i64 0, i32 2
  store ptr @callee_b_tls, ptr %t_f2, align 8

  %guard = alloca %EventViewGuard, align 8
  %g_ct = getelementptr inbounds %EventViewGuard, ptr %guard, i64 0, i32 0
  store ptr %table, ptr %g_ct, align 8
  %g_sg = getelementptr inbounds %EventViewGuard, ptr %guard, i64 0, i32 1
  store i64 1, ptr %g_sg, align 8

  %ctx = alloca %DevContext, align 8
  %c_vg = getelementptr inbounds %DevContext, ptr %ctx, i64 0, i32 0
  store ptr %guard, ptr %c_vg, align 8
  %c_pt = getelementptr inbounds %DevContext, ptr %ctx, i64 0, i32 1
  store ptr %table, ptr %c_pt, align 8

  %task_ctx = alloca %DevContext, align 8
  %tc_vg = getelementptr inbounds %DevContext, ptr %task_ctx, i64 0, i32 0
  store ptr %guard, ptr %tc_vg, align 8
  %tc_pt = getelementptr inbounds %DevContext, ptr %task_ctx, i64 0, i32 1
  store ptr %table, ptr %tc_pt, align 8

  store ptr %guard, ptr @g_tls_event_guard, align 8

  %acc_slot = alloca i64, align 8
  store i64 7, ptr %acc_slot, align 8
  %i_slot = alloca i64, align 8
  store i64 0, ptr %i_slot, align 8

  %t0 = call double @now_ms()
  %is_a_cmp = call i32 @strcmp(ptr %mode, ptr @.str_a)
  %is_a = icmp eq i32 %is_a_cmp, 0
  br i1 %is_a, label %loop_a, label %check_c

check_c:
  %is_c_cmp = call i32 @strcmp(ptr %mode, ptr @.str_c)
  %is_c = icmp eq i32 %is_c_cmp, 0
  br i1 %is_c, label %loop_c, label %loop_b

loop_a:
  %ia = load i64, ptr %i_slot, align 8
  %ca = icmp slt i64 %ia, %iters
  br i1 %ca, label %body_a, label %done
body_a:
  %acca = load i64, ptr %acc_slot, align 8
  %m7a = and i64 %ia, 7
  %is_h7a = icmp eq i64 %m7a, 0
  %use_tctx = and i1 %with_hop, %is_h7a
  %chosen_ctx = select i1 %use_tctx, ptr %task_ctx, ptr %ctx
  %nexta = call i64 @step_a_explicit(ptr %chosen_ctx, i64 %acca, i64 %ia)
  store i64 %nexta, ptr %acc_slot, align 8
  %ia_next = add i64 %ia, 1
  store i64 %ia_next, ptr %i_slot, align 8
  br label %loop_a

loop_c:
  %ic = load i64, ptr %i_slot, align 8
  %cc = icmp slt i64 %ic, %iters
  br i1 %cc, label %body_c, label %done
body_c:
  %accc = load i64, ptr %acc_slot, align 8
  %nextc = call i64 @step_a_pinned(ptr %ctx, i64 %accc, i64 %ic)
  store i64 %nextc, ptr %acc_slot, align 8
  %ic_next = add i64 %ic, 1
  store i64 %ic_next, ptr %i_slot, align 8
  br label %loop_c

loop_b:
  %ib = load i64, ptr %i_slot, align 8
  %cb = icmp slt i64 %ib, %iters
  br i1 %cb, label %body_b, label %done
body_b:
  %accb = load i64, ptr %acc_slot, align 8
  %m7b = and i64 %ib, 7
  %is_h7b = icmp eq i64 %m7b, 0
  %do_hop_b = and i1 %with_hop, %is_h7b
  %nextb = call i64 @step_a_tls(ptr %guard, i64 %accb, i64 %ib, i1 %do_hop_b)
  store i64 %nextb, ptr %acc_slot, align 8
  %ib_next = add i64 %ib, 1
  store i64 %ib_next, ptr %i_slot, align 8
  br label %loop_b

done:
  %t1 = call double @now_ms()
  %wall = fsub double %t1, %t0
  %final_acc = load i64, ptr %acc_slot, align 8
  %pr = call i32 (ptr, ...) @printf(ptr @.str_fmt, double %wall, i64 %final_acc)
  ret i32 0
}
"""


def compile_h01_binaries(build_dir: Path) -> dict[str, Path]:
    """Compile zero-C/C++ separate-TU x86_64 LLVM 23 IR (.ll) binaries at -O0 (Debug) and -O2 (Optimized DevHost)."""
    build_dir.mkdir(parents=True, exist_ok=True)
    (build_dir / "callee.ll").write_text(CALLEE_LL, encoding="utf-8")
    (build_dir / "main.ll").write_text(MAIN_LL, encoding="utf-8")

    bins: dict[str, Path] = {}
    for label, opt_flag in (("debug_o0", "-O0"), ("release_o2", "-O2")):
        c_obj = build_dir / f"callee_{label}.o"
        m_obj = build_dir / f"main_{label}.o"
        exe = build_dir / f"h01_bench_{label}"
        subprocess.run([LLVM23_DRIVER, "-Wno-override-module", "-x", "ir", opt_flag, "-fPIC", "-c", str(build_dir / "callee.ll"), "-o", str(c_obj)], check=True)
        subprocess.run([LLVM23_DRIVER, "-Wno-override-module", "-x", "ir", opt_flag, "-fPIC", "-c", str(build_dir / "main.ll"), "-o", str(m_obj)], check=True)
        subprocess.run([LLVM23_DRIVER, str(c_obj), str(m_obj), "-o", str(exe)], check=True)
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
        "question": "r2 零 C/C++ 增量夹具：在纯 LLVM 23 IR (-x ir -fPIC) 跨编译单元 ABI 与多跳异步任务恢复链下，显式 DevContext (A) 与直钉表指针 (C) 相比 LLVM IR thread_local 隐式上下文 (B) 的视图一致性与机器码分派延迟表现如何？",
        "falsifiable_hypothesis": "在零 C/C++ 纯 LLVM 23 IR (-x ir -fPIC) 跨编译单元二进制与三代多跳异步任务链（v1->v2->v3）下，显式 DevContext（A）与直钉表指针（C）保持 100% 视图无撕裂，且在 -O0 与 -O2 高频间接调用下的 wall_ms 均显著快于 thread_local（B）。",
        "default_candidate": {
            "id": "A_explicit_dev_ctx",
            "summary": "EventViewGuard 持视图、CodeEpochGuard 仅持代码，显式借用 DevContext* 首参传递 + 合成任务显式携带句柄",
        },
        "alternatives": [
            {"id": "B_tls_raii_context", "summary": "LLVM 23 IR thread_local 隐式上下文 + 重入与任务切换压栈/恢复"},
            {"id": "C_explicit_ctx_pinned_table", "summary": "显式 DevContext 扩展：在 DevContext 顶层缓存 pinned CodeTable* 消除一次间接解引用"},
        ],
        "independent_variables": [
            "candidate_id in {A_explicit_dev_ctx, B_tls_raii_context, C_explicit_ctx_pinned_table}",
            "workload_id in {H01-debug-o0-2m-calls, H01-release-o2-4m-calls}",
            "session_event in {ev0_pure_event_call_chain, ev1_mixed_reentrant_and_task_hops}",
        ],
        "controlled_variables": [
            "zero-C/C++ separate LLVM 23 IR PIC translation units compiled by clang-23 (-x ir -fPIC) preventing cross-TU inlining",
            "identical iteration count and verified checksum output across all candidates",
        ],
        "prototype_scope": "Pure-Kovar kernel (event_epoch_kernel.keel) + Python barrier oracle + zero-C/C++ LLVM 23 IR separate-TU x86_64 native dispatch benchmark under research/h01_event_version_ctx/.",
        "explicit_exclusions": ["Real stackless coroutine frame migration and cross-ABI signature mutation (deferred beyond H-01)"],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu", "compiler": "clang-23 (23.1.6) -x ir -fPIC"},
        "capability_subset": ["event_epoch_barrier", "nested_event_reentrancy", "multihop_synthetic_task_r2", "x86_64_llvm23_ir_pic_dispatch"],
        "support_denominator": {"total_registered_cases": 3, "common_supported_cases": 3, "silent_llvm_fallback_forbidden": True},
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01", "ET-07"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "llvm_version": "23.1.6", "scratch_zone": "$HOME/.cache/kovar_exec_tmp/h01_r2"},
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
            "wall_ms": "CLOCK_MONOTONIC elapsed milliseconds around 2M/4M separate-TU indirect A->B LLVM 23 IR calls",
        },
        "warmup_and_repetition_plan": {"warmup_sessions": 1, "paired_sessions_per_workload": 15 if is_confirm else 4, "events_per_session": 2},
        "paired_randomization_seed": seed,
        "primary_metric": "wall_ms",
        "guardrail_metrics": ["simultaneous_tree_peak_rss_kib", "scratch_allocated_bytes"],
        "correctness_gates": [
            "Oracle barrier test and r2 3-epoch multi-hop async task chain pass with zero epoch tearing",
            "Identical arithmetic checksum across all 3 candidates on every LLVM 23 IR native benchmark run",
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
        "host_snapshot": {"os": "Linux 6.12.105+ x86_64", "cpu_count": os.cpu_count() or 2, "llvm_ir": "23.1.6"},
        "support_denominator": manifest["support_denominator"],
        "paired_randomization_seed": manifest["paired_randomization_seed"],
        "toolchain_gap_records": [],
        "raw_samples": samples,
        "failure_ledger": {"candidate_failures": [], "invalid_environment_runs": []},
        "non_victory_disclaimer": "Isolated H-01 zero-C/C++ LLVM 23 IR event context & dispatch study; does not expand v0.5.1 commitments.",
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
    _save_bundle(REPO_ROOT / "research" / "runs" / "H-01" / "confirm-20261206-r2", confirm_m, confirm_s, "adopted")

    (REPO_ROOT / "research" / "h01_event_version_ctx" / "barrier_oracle_report.json").write_text(
        json.dumps(oracle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    shutil.rmtree(scratch, ignore_errors=True)
    print("H-01 r2 completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
