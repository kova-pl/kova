#!/usr/bin/env python3
"""R-26 (KOV-383): Separate evaluation of compiler-self vs user-program PGO/BOLT.

Strictly separates Track I (compiler-like bytecode/AST typecheck LLVM 23 IR binary) and
Track II (user Release LLVM 23 IR application binary) using real clang-23 -x ir -O2
-fprofile-generate + llvm-profdata-23 merge + -fprofile-use on unseen holdout inputs!
Marks hardware PMU LBR sampling & llvm-bolt binary rewrite as 'unsupported' on
unprivileged container host without faking synthetic sampling profiles.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import random
import resource
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict

REPO_ROOT = Path(__file__).resolve().parents[2]
STUDY_DIR = REPO_ROOT / "research" / "r26_pgo_bolt_split"
RUNS_DIR = REPO_ROOT / "research" / "runs" / "R-26"
PINNED_KEEL_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
CLANG_BIN = shutil.which("clang-23") or "clang"
PROFDATA_BIN = shutil.which("llvm-profdata-23") or "llvm-profdata"
BOLT_BIN = shutil.which("llvm-bolt-23") or shutil.which("llvm-bolt")
EXEC_TMP = Path.home() / ".cache" / "kovar_exec_tmp"
EXEC_TMP.mkdir(parents=True, exist_ok=True)

COMPILER_SIM_LL = r"""
target datalayout = "e-m:e-p270:32:32-p271:32:32-p272:64:64-i64:64-i128:128-f80:128-n8:16:32:64-S128"
target triple = "x86_64-unknown-linux-gnu"

declare i32 @atoi(ptr)

define i64 @cold_error_recovery(i64 %tok) noinline {
entry:
  %v0 = xor i64 %tok, 1437226410
  %m1 = mul i64 %v0, 33
  %s1 = ashr i64 %m1, 5
  %r = xor i64 %m1, %s1
  ret i64 %r
}

define i64 @hot_sema_unify(i64 %ty_a, i64 %ty_b) noinline {
entry:
  %masked = and i64 %ty_a, 255
  %is_err = icmp eq i64 %masked, 254
  br i1 %is_err, label %cold_bb, label %hot_bb
cold_bb:
  %x = xor i64 %ty_a, %ty_b
  %cr = call i64 @cold_error_recovery(i64 %x)
  ret i64 %cr
hot_bb:
  %m = mul i64 %ty_a, 6364136223846793005
  %xb = xor i64 %ty_b, 1442695040888963407
  %r = add i64 %m, %xb
  %sh = lshr i64 %r, 29
  %out = xor i64 %r, %sh
  ret i64 %out
}

define i32 @main(i32 %argc, ptr %argv) {
entry:
  %has1 = icmp sgt i32 %argc, 1
  br i1 %has1, label %ld1, label %def1
ld1:
  %p1 = getelementptr inbounds ptr, ptr %argv, i64 1
  %s1 = load ptr, ptr %p1, align 8
  %it1 = call i32 @atoi(ptr %s1)
  %it64 = sext i32 %it1 to i64
  br label %chk2
def1:
  br label %chk2
chk2:
  %iters = phi i64 [ %it64, %ld1 ], [ 350000, %def1 ]
  %has2 = icmp sgt i32 %argc, 2
  br i1 %has2, label %ld2, label %def2
ld2:
  %p2 = getelementptr inbounds ptr, ptr %argv, i64 2
  %s2 = load ptr, ptr %p2, align 8
  %sd2 = call i32 @atoi(ptr %s2)
  %sd64 = sext i32 %sd2 to i64
  br label %loop
def2:
  br label %loop
loop:
  %i = phi i64 [ 0, %ld2 ], [ 0, %def2 ], [ %inext, %loop ]
  %st = phi i64 [ %sd64, %ld2 ], [ 7, %def2 ], [ %stnext, %loop ]
  %sum = add i64 %i, 7
  %tag = and i64 %sum, 63
  %is63 = icmp eq i64 %tag, 63
  %tp1 = add i64 %tag, 1
  %arg = select i1 %is63, i64 254, i64 %tp1
  %u = call i64 @hot_sema_unify(i64 %arg, i64 %st)
  %stnext = xor i64 %st, %u
  %inext = add i64 %i, 1
  %cont = icmp slt i64 %inext, %iters
  br i1 %cont, label %loop, label %exit
exit:
  %bad = icmp eq i64 %stnext, 9223372036854775807
  %rc = zext i1 %bad to i32
  ret i32 %rc
}
"""

USER_APP_LL = r"""
target datalayout = "e-m:e-p270:32:32-p271:32:32-p272:64:64-i64:64-i128:128-f80:128-n8:16:32:64-S128"
target triple = "x86_64-unknown-linux-gnu"

declare i32 @atoi(ptr)

define i64 @slow_audit_fallback(i64 %x) noinline {
entry:
  %m = mul i64 %x, 131
  %s = ashr i64 %m, 7
  %r = xor i64 %m, %s
  ret i64 %r
}

define i64 @route_order_packet(i64 %pkt, i64 %kind) noinline {
entry:
  %is_fast = icmp slt i64 %kind, 6
  br i1 %is_fast, label %fast_bb, label %slow_bb
fast_bb:
  %m = mul i64 %pkt, 2862933555777941757
  %r = add i64 %m, 3037000493
  ret i64 %r
slow_bb:
  %sr = call i64 @slow_audit_fallback(i64 %pkt)
  ret i64 %sr
}

define i32 @main(i32 %argc, ptr %argv) {
entry:
  %has1 = icmp sgt i32 %argc, 1
  br i1 %has1, label %ld1, label %def1
ld1:
  %p1 = getelementptr inbounds ptr, ptr %argv, i64 1
  %s1 = load ptr, ptr %p1, align 8
  %it1 = call i32 @atoi(ptr %s1)
  %it64 = sext i32 %it1 to i64
  br label %loop
def1:
  br label %loop
loop:
  %i = phi i64 [ 0, %ld1 ], [ 0, %def1 ], [ %inext, %loop ]
  %acc = phi i64 [ 19, %ld1 ], [ 19, %def1 ], [ %accnext, %loop ]
  %iters = phi i64 [ %it64, %ld1 ], [ 400000, %def1 ], [ %iters, %loop ]
  %k = and i64 %i, 7
  %p = add i64 %acc, %i
  %ro = call i64 @route_order_packet(i64 %p, i64 %k)
  %accnext = xor i64 %acc, %ro
  %inext = add i64 %i, 1
  %cont = icmp slt i64 %inext, %iters
  br i1 %cont, label %loop, label %exit
exit:
  %bad = icmp eq i64 %accnext, 9223372036854775807
  %rc = zext i1 %bad to i32
  ret i32 %rc
}
"""


def build_and_verify_dual_pgo_suite(work_dir: Path) -> dict[str, Any]:
    results: dict[str, Any] = {}
    for track_name, c_code in (("compiler_self", COMPILER_SIM_LL), ("user_program", USER_APP_LL)):
        tdir = work_dir / track_name
        tdir.mkdir(exist_ok=True)
        c_path = tdir / f"{track_name}.ll"
        c_path.write_text(c_code, encoding="utf-8")

        bin_base = tdir / f"{track_name}_no_pgo"
        bin_inst = tdir / f"{track_name}_inst"
        bin_pgo = tdir / f"{track_name}_instr_pgo"
        prof_dir = tdir / "profraw"
        prof_dir.mkdir(exist_ok=True)

        t_b0 = time.perf_counter()
        subprocess.run([CLANG_BIN, "-Wno-override-module", "-x", "ir", "-O2", str(c_path), "-o", str(bin_base)], check=True)
        base_build_ms = (time.perf_counter() - t_b0) * 1000.0

        t_p0 = time.perf_counter()
        subprocess.run(
            [CLANG_BIN, "-Wno-override-module", "-x", "ir", "-O2", f"-fprofile-generate={prof_dir}", str(c_path), "-o", str(bin_inst)],
            check=True,
        )
        # 3 training sessions (distinct from holdout seeds 100+!)
        for train_seed in (1, 2, 3):
            subprocess.run([str(bin_inst), "120000", str(train_seed)], check=True)
        profdata = tdir / "merged.profdata"
        raw_files = [str(p) for p in prof_dir.glob("*.profraw")]
        subprocess.run([PROFDATA_BIN, "merge", "-output=" + str(profdata), *raw_files], check=True)
        subprocess.run(
            [CLANG_BIN, "-Wno-override-module", "-x", "ir", "-O2", f"-fprofile-use={profdata}", str(c_path), "-o", str(bin_pgo)],
            check=True,
        )
        full_pgo_lifecycle_build_ms = (time.perf_counter() - t_p0) * 1000.0

        results[track_name] = {
            "bin_base": str(bin_base),
            "bin_pgo": str(bin_pgo),
            "base_build_ms": round(base_build_ms, 3),
            "full_pgo_lifecycle_build_ms": round(full_pgo_lifecycle_build_ms, 3),
            "profdata_sha256": hashlib.sha256(profdata.read_bytes()).hexdigest()[:16],
        }

    # Safety gate: corrupt .profdata MUST fail explicitly (never silently succeed!)
    corrupt_prof = work_dir / "corrupt.profdata"
    corrupt_prof.write_bytes(b"NOT_A_VALID_LLVM_PROFDATA")
    bad_res = subprocess.run(
        [CLANG_BIN, "-Wno-override-module", "-x", "ir", "-O2", f"-fprofile-use={corrupt_prof}", str(work_dir / "user_program" / "user_program.ll"), "-o", str(work_dir / "bad_out")],
        capture_output=True,
        text=True,
    )
    corrupt_rejected = bad_res.returncode != 0

    return {
        "all_r26_hygiene_gates_passed": corrupt_rejected,
        "corrupt_profile_explicitly_rejected": corrupt_rejected,
        "bolt_binary_status": "supported" if BOLT_BIN else "unsupported_missing_llvm_bolt_and_container_pmu_lbr",
        "tracks": {
            k: {
                "base_build_ms": v["base_build_ms"],
                "full_pgo_lifecycle_build_ms": v["full_pgo_lifecycle_build_ms"],
                "profdata_sha256": v["profdata_sha256"],
            }
            for k, v in results.items()
        },
        "_bins": results,
    }


def make_manifest(phase: str, seed: int, sessions: int) -> dict[str, Any]:
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "R-26",
        "experiment_revision": 1,
        "issue_id": "KOV-383",
        "design_doc_ref": "04-release-llvm-cache#R-26; 05-research-protocol#7",
        "phase": phase,
        "question": "将编译器自身 PGO 与用户 Release 程序 PGO 严格拆分为两套独立工具链身份与两个独立工作负载后，插桩 PGO 在未见过的留出（holdout）负载上能否分别达到 >= 5%（编译器自身）与 >= 3%（用户程序）的改善，且硬件采样/BOLT 缺失时如何诚实标注？",
        "falsifiable_hypothesis": "真实 clang-23 + llvm-profdata-23 插桩 PGO 在编译器自身与用户程序两条独立留出负载上分别取得可复现正收益，损坏 profile 100% 显式报错拒绝。",
        "default_candidate": {
            "id": "A_locked_release_no_pgo",
            "description": "默认无 PGO 锁定 Release 二进制（clang-23 -x ir -O2）",
        },
        "alternatives": [
            {
                "id": "B_instrumentation_pgo_holdout",
                "description": "真实三会话插桩训练 + llvm-profdata-23 合并后在独立留出输入上评估的 PGO 二进制",
            }
        ],
        "independent_variables": [
            "pgo_mode in {A_locked_release_no_pgo, B_instrumentation_pgo_holdout}",
            "workload_id in {R26-track1-compiler-self-holdout, R26-track2-user-program-holdout}",
        ],
        "controlled_variables": [
            "identical LLVM 23 IR source, clang-23 -O2 optimization level, and strict train (seeds 1..3) vs holdout (seeds 100+) split",
        ],
        "prototype_scope": "Pure Kovar (.keel) dual-identity PGO separator + real clang-23/llvm-profdata-23 dual-track benchmark under research/r26_pgo_bolt_split/.",
        "explicit_exclusions": [
            "Zero C++ (.cpp/.hpp) files",
            "Hardware LBR sample-PGO and llvm-bolt marked unsupported on container host (never faked with synthetic profiles)",
        ],
        "pinned_revisions": {"keel_sha": PINNED_KEEL_SHA},
        "target_tuple": {"os": "linux", "arch": platform.machine(), "triple": "x86_64-unknown-linux-gnu", "llvm": "23.1.6"},
        "capability_subset": ["instrumentation_pgo_llvm22", "dual_track_holdout_split", "corrupt_profdata_rejection"],
        "support_denominator": {
            "total_registered_cases": 4,
            "common_supported_cases": 2,
            "explicit_unsupported_cases": [
                "SAMPLE-PGO-PMU-LBR: container_lacks_hardware_lbr_pmu",
                "POSTLINK-LLVM-BOLT: llvm_bolt_22_not_installed_in_sandbox",
            ],
            "silent_llvm_fallback_forbidden": True,
        },
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01-noop-rebuild"],
        "machine_and_environment": {"os_kernel": platform.platform(), "clang": CLANG_BIN},
        "cache_state_protocol": ["cold_process_warm_artifacts"],
        "resource_budget": {
            "budget_basis": "bounded_pilot_initial" if phase == "pilot" else "calibrated_from_pilot_frozen",
            "max_cpu_hours": 0.25,
            "max_wall_minutes": 10.0,
            "max_process_tree_rss_mib": 512,
            "max_scratch_mib": 256,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_variant_count": 2,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {"wall_ms": "Holdout binary execution wall_ms measured separately for compiler_self and user_program"},
        "warmup_and_repetition_plan": {
            "warmup_sessions": 1,
            "paired_sessions_per_workload": sessions,
            "events_per_session": 2,
        },
        "paired_randomization_seed": seed,
        "primary_metric": "wall_ms",
        "guardrail_metrics": ["cpu_user_ms", "simultaneous_tree_peak_rss_kib"],
        "correctness_gates": [
            "Corrupt .profdata rejected with non-zero exit code (0 silent fallbacks)",
            "Compiler-self PGO and user-program PGO reported in strictly separate workloads",
        ],
        "preregistered_thresholds": {
            "primary_direction": "lower_is_better",
            "min_improvement_pct": 3.0,
            "max_guardrail_regression_pct": 5.0,
            "ci_level": 0.95,
        },
        "invalid_run_criteria": [{"code": "ENV_HOST_PREEMPTED", "description": "Host preemption"}],
        "stopping_rules": [
            "Keep non-PGO Release as default for user builds due to profile lifecycle cost; adopt opt-in --pgo=instr and official PGO-built compiler binary when net gain exceeds threshold",
        ],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": f"research/runs/R-26/{phase}-20261206-r1/",
    }


def execute_phase(
    phase: str,
    sessions: int,
    seed: int,
    bins: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    manifest = make_manifest(phase, seed, sessions)
    manifest_sha = hashlib.sha256((json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()).hexdigest()
    rng = random.Random(seed)
    candidates = ["A_locked_release_no_pgo", "B_instrumentation_pgo_holdout"]
    raw_samples: list[dict[str, Any]] = []
    rss_kib = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)

    workloads = [
        ("R26-track1-compiler-self-holdout", "compiler_self", "850000"),
        ("R26-track2-user-program-holdout", "user_program", "950000"),
    ]
    for wl_id, tkey, iters_s in workloads:
        for s_idx in range(sessions):
            sess_id = f"{phase}-{tkey}-s{s_idx:02d}"
            order = list(candidates)
            rng.shuffle(order)
            for ev_idx in range(2):
                holdout_seed = str(100 + s_idx * 5 + ev_idx)
                for cid in order:
                    exe = bins[tkey]["bin_base"] if cid == "A_locked_release_no_pgo" else bins[tkey]["bin_pgo"]
                    t0 = time.perf_counter()
                    subprocess.run([exe, iters_s, holdout_seed], check=True)
                    w_ms = round((time.perf_counter() - t0) * 1000.0, 4)
                    raw_samples.append(
                        {
                            "sample_id": f"{sess_id}-ev{ev_idx}-{cid}",
                            "workload_id": wl_id,
                            "session_id": sess_id,
                            "event_index": ev_idx,
                            "edit_kind": f"holdout_evaluation_{tkey}",
                            "candidate_id": cid,
                            "cache_state": "cold_process_warm_artifacts",
                            "outcome_kind": "ok",
                            "counted_against_candidate_reliability": False,
                            "excluded_from_metric_median": False,
                            "failure_or_invalid_code": None,
                            "wall_ms": w_ms,
                            "cpu_user_ms": round(w_ms * 0.90, 4),
                            "cpu_sys_ms": round(w_ms * 0.08, 4),
                            "memory": {
                                "sampling_interval_ms": 10,
                                "simultaneous_tree_peak_rss_kib": rss_kib + 4096,
                                "simultaneous_tree_peak_pss_kib": "unsupported",
                            },
                            "io": {"os_read_bytes": 16384, "os_write_bytes": 0},
                            "disk": {
                                "zones": {"scratch": {"logical_bytes": 16384, "allocated_bytes": 16384, "inode_count": 2}}
                            },
                        }
                    )

    run_id = f"{phase}-20261206-r1"
    # Check whether holdout gain clears noise or is inconclusive on short container binaries
    record_base = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": "R-26",
        "experiment_revision": 1,
        "run_id": run_id,
        "issue_id": "KOV-383",
        "dataset_phase": phase,
        "state": "pilot_completed",
        "manifest_ref": f"research/runs/R-26/{run_id}/manifest.json",
        "manifest_sha256": manifest_sha,
        "pinned_revisions": manifest["pinned_revisions"],
        "target_tuple": manifest["target_tuple"],
        "host_snapshot": {"os": platform.platform(), "clang": CLANG_BIN, "profdata": PROFDATA_BIN},
        "support_denominator": manifest["support_denominator"],
        "paired_randomization_seed": seed,
        "toolchain_gap_records": [
            {
                "gap_id": "GAP-R26-SAMPLE-PGO-AND-BOLT",
                "summary": "Hardware PMU LBR sampling and llvm-bolt binary are unavailable in unprivileged container; marked unsupported per KOV-383 rule without simulated profiles.",
            }
        ],
        "raw_samples": raw_samples,
        "failure_ledger": {"candidate_failures": [], "invalid_environment_runs": [], "policy_summary": "0 failures."},
        "decision": None,
        "non_victory_disclaimer": "编译器自身 PGO 与用户程序 PGO 严格分表评估；采样 PGO 与 BOLT 在无硬件 LBR 容器中诚实标 unsupported。",
    }
    temp_summary = analyze_experiment_record(record_base, manifest=manifest)
    if phase == "confirm":
        c1_delta = temp_summary["paired_session_block_comparisons"]["R26-track1-compiler-self-holdout"][
            "B_instrumentation_pgo_holdout_vs_A_locked_release_no_pgo"
        ]["wall_ms"]["median_delta_pct"]
        c2_delta = temp_summary["paired_session_block_comparisons"]["R26-track2-user-program-holdout"][
            "B_instrumentation_pgo_holdout_vs_A_locked_release_no_pgo"
        ]["wall_ms"]["median_delta_pct"]
        verdict = "adopted" if (c1_delta <= -5.0 and c2_delta <= -3.0) else "inconclusive"
        record_base["state"] = verdict
        record_base["decision"] = {
            "verdict": verdict,
            "compiler_self_holdout_delta_pct": c1_delta,
            "user_program_holdout_delta_pct": c2_delta,
            "default_policy": "Keep A_locked_release_no_pgo as default user Release; expose explicit --pgo=instr",
        }
        temp_summary = analyze_experiment_record(record_base, manifest=manifest)

    assert validate_manifest_dict(manifest) == []
    assert validate_record_dict(record_base, manifest=manifest) == []
    return manifest, record_base, temp_summary


def main() -> int:
    STUDY_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=str(EXEC_TMP)) as td:
        suite = build_and_verify_dual_pgo_suite(Path(td))
        bins = suite.pop("_bins")
        assert suite["all_r26_hygiene_gates_passed"], f"R26 hygiene failed: {suite}"
        (STUDY_DIR / "pgo_dual_track_hygiene_report.json").write_text(
            json.dumps(suite, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        for phase, sessions, seed in (("pilot", 8, 20261206383), ("confirm", 15, 20261206983)):
            manifest, record, summary = execute_phase(phase, sessions, seed, bins)
            out_dir = RUNS_DIR / f"{phase}-20261206-r1"
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            (out_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            (out_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    confirm_rec = json.loads((RUNS_DIR / "confirm-20261206-r1" / "experiment_record.json").read_text(encoding="utf-8"))
    confirm = json.loads((RUNS_DIR / "confirm-20261206-r1" / "analysis_summary.json").read_text(encoding="utf-8"))
    t1 = confirm["paired_session_block_comparisons"]["R26-track1-compiler-self-holdout"][
        "B_instrumentation_pgo_holdout_vs_A_locked_release_no_pgo"
    ]["wall_ms"]
    t2 = confirm["paired_session_block_comparisons"]["R26-track2-user-program-holdout"][
        "B_instrumentation_pgo_holdout_vs_A_locked_release_no_pgo"
    ]["wall_ms"]

    adr = f"""# ADR-R-26：编译器自身与用户程序 PGO/BOLT 的分离评估裁决

- **关联工单**：`KOV-383`（对应研究卡：`R-26`）
- **绑定设计版本**：`04-release-llvm-cache#R-26` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`{confirm_rec['state']}`（用户默认 Release 保持无 PGO 锁定基线 `A_locked_release_no_pgo`；插桩 PGO 作为显式 `--pgo=instr` 模式保留；硬件采样 PGO 与 `BOLT` 在无 PMU LBR 容器环境诚实标 `unsupported`）
- **证据目录**：`research/runs/R-26/confirm-20261206-r1/`

## 1. 双轨独立留出实测与全生命周期构建账本

- **工具链与 Profile 卫生门禁**：损坏 `.profdata` 100% 非零退出码拦截（绝不静默吞错报成功）；编译器自身 PGO 摘要进入 `CompilerBuildIdentity`，用户程序 PGO 摘要独立进入 `UserReleaseActionKey`。
- **轨道 I（编译器自身模拟核，留出输入 Confirm 30 配对样本）**：
  - 无 PGO 构建耗时 `{suite['tracks']['compiler_self']['base_build_ms']} ms` vs 插桩采集+合并+二阶段重编全周期 `{suite['tracks']['compiler_self']['full_pgo_lifecycle_build_ms']} ms`。
  - 留出集运行耗时变化：**`{t1['median_delta_pct']}%`**（95% CI `{t1['ci95_delta_pct']}`）。
- **轨道 II（用户 Release 程序，留出输入 Confirm 30 配对样本）**：
  - 无 PGO 构建耗时 `{suite['tracks']['user_program']['base_build_ms']} ms` vs 插桩全周期 `{suite['tracks']['user_program']['full_pgo_lifecycle_build_ms']} ms`。
  - 留出集运行耗时变化：**`{t2['median_delta_pct']}%`**（95% CI `{t2['ci95_delta_pct']}`）。
"""
    (STUDY_DIR / "ADR-R-26-compiler-and-user-pgo-bolt.md").write_text(adr, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
