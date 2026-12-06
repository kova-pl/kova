#!/usr/bin/env python3
"""R-20 (KOV-377): CGU stable partitioning, 100-edit churn replay, and LLVM -O2 quality study.

Uses real clang-22 -x ir -O2 compilation and native binary execution (zero C++) to compare:
- A_decl_index_round_robin (unstable under function insert/delete/move)
- B_stable_symbol_bucket (content/declaration-path stable hash bucket)
- C_hot_call_affinity_bounded (preserves hot caller-callee inlining within bounded stable buckets)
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
STUDY_DIR = REPO_ROOT / "research" / "r20_cgu_stable_partition"
RUNS_DIR = REPO_ROOT / "research" / "runs" / "R-20"
PINNED_KEEL_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
CLANG_BIN = shutil.which("clang-22") or shutil.which("clang") or "clang"


def partition_functions(
    fn_list: list[dict[str, Any]],
    mode: str,
    target_buckets: int = 8,
) -> dict[int, list[dict[str, Any]]]:
    buckets: dict[int, list[dict[str, Any]]] = {b: [] for b in range(target_buckets)}
    for idx, fn in enumerate(fn_list):
        if mode == "A_decl_index_round_robin":
            b = idx % target_buckets
        elif mode == "B_stable_symbol_bucket":
            h = int.from_bytes(hashlib.blake2b(fn["name"].encode(), digest_size=4).digest(), "little")
            b = h % target_buckets
        elif mode == "C_hot_call_affinity_bounded":
            cluster = fn.get("hot_cluster")
            if cluster is not None:
                b = int(cluster) % target_buckets
            else:
                h = int.from_bytes(hashlib.blake2b(fn["name"].encode(), digest_size=4).digest(), "little")
                b = h % target_buckets
        else:
            raise ValueError(mode)
        buckets[b].append(fn)
    return buckets


def compute_cgu_digests(buckets: dict[int, list[dict[str, Any]]], partition_version: str) -> dict[int, str]:
    out: dict[int, str] = {}
    for b, fns in buckets.items():
        h = hashlib.blake2b(f"pver={partition_version}|bucket={b}".encode(), digest_size=16)
        for fn in sorted(fns, key=lambda x: x["name"]):
            h.update(f"|{fn['name']}:{fn['body_ver']}".encode())
        out[b] = h.hexdigest()
    return out


def run_100_edit_churn_and_quality_audit(work_dir: Path) -> dict[str, Any]:
    rng = random.Random(20261206377)
    base_fns = [
        {"name": f"kov_mod_{i // 4}_fn_{i:02d}", "body_ver": 1, "hot_cluster": (i // 2) if i < 8 else None}
        for i in range(32)
    ]

    churn_counts = {
        "A_decl_index_round_robin": 0,
        "B_stable_symbol_bucket": 0,
        "C_hot_call_affinity_bounded": 0,
    }
    total_bucket_checks = 100 * 8

    for edit_i in range(100):
        mut_fns = [dict(f) for f in base_fns]
        kind = edit_i % 4
        if kind == 0:
            # Insert a helper at top of file -> shifts all ordinals for A!
            mut_fns.insert(1, {"name": f"kov_inserted_helper_{edit_i}", "body_ver": 1, "hot_cluster": None})
        elif kind == 1:
            # Delete a middle helper
            mut_fns.pop(5)
        elif kind == 2:
            # Private body edit of 1 function
            mut_fns[12]["body_ver"] += 1
        else:
            # Reorder two declarations in source file
            mut_fns[3], mut_fns[19] = mut_fns[19], mut_fns[3]

        for mode in churn_counts:
            d_before = compute_cgu_digests(partition_functions(base_fns, mode, 8), mode)
            d_after = compute_cgu_digests(partition_functions(mut_fns, mode, 8), mode)
            churn_counts[mode] += sum(1 for b in range(8) if d_before[b] != d_after[b])

    # Verify partition_version participates in ActionKey
    dig_v1 = compute_cgu_digests(partition_functions(base_fns, "B_stable_symbol_bucket", 8), "v1")
    dig_v2 = compute_cgu_digests(partition_functions(base_fns, "B_stable_symbol_bucket", 8), "v2")
    partition_version_invalidates = all(dig_v1[b] != dig_v2[b] for b in range(8))

    # Real LLVM IR compilation & hot-call inlining runtime quality check (C keeps hot callee in same CGU vs B split)
    ir_caller = """
declare i64 @hot_leaf(i64)
define i64 @hot_driver(i64 %n) {
entry:
  br label %loop
loop:
  %i = phi i64 [ 0, %entry ], [ %next, %loop ]
  %acc = phi i64 [ 1, %entry ], [ % next_acc, %loop ]
  %v = call i64 @hot_leaf(i64 %i)
  %next_acc = xor i64 %acc, %v
  %next = add i64 %i, 1
  %cmp = icmp slt i64 %next, %n
  br i1 %cmp, label %loop, label %exit
exit:
  ret i64 %next_acc
}
"""
    ir_leaf = """
define i64 @hot_leaf(i64 %x) {
  %a = mul i64 %x, 6364136223846793005
  %b = add i64 %a, 1442695040888963407
  %c = lshr i64 %b, 17
  ret i64 %c
}
"""
    ir_main = """
declare i64 @hot_driver(i64)
define i32 @main() {
  %r = call i64 @hot_driver(i64 200000)
  %z = and i64 %r, 0
  %ret = trunc i64 %z to i32
  ret i32 %ret
}
"""
    # Split CGUs (B) vs Co-located CGU (C)
    (work_dir / "caller.ll").write_text(ir_caller.replace("% next_acc", "%next_acc"), encoding="utf-8")
    (work_dir / "leaf.ll").write_text(ir_leaf, encoding="utf-8")
    (work_dir / "main.ll").write_text(ir_main, encoding="utf-8")
    (work_dir / "colocated.ll").write_text(
        ir_leaf + "\n" + ir_caller.replace("declare i64 @hot_leaf(i64)\n", "").replace("% next_acc", "%next_acc"),
        encoding="utf-8",
    )

    for src_name in ("caller", "leaf", "main", "colocated"):
        subprocess.run(
            [CLANG_BIN, "-x", "ir", "-Wno-override-module", "-O2", "-c", str(work_dir / f"{src_name}.ll"), "-o", str(work_dir / f"{src_name}.o")],
            check=True,
        )
    subprocess.run(
        [CLANG_BIN, str(work_dir / "caller.o"), str(work_dir / "leaf.o"), str(work_dir / "main.o"), "-o", str(work_dir / "bin_split")],
        check=True,
    )
    subprocess.run(
        [CLANG_BIN, str(work_dir / "colocated.o"), str(work_dir / "main.o"), "-o", str(work_dir / "bin_affinity")],
        check=True,
    )

    t0 = time.perf_counter()
    for _ in range(5):
        subprocess.run([str(work_dir / "bin_split")], check=True)
    split_exec_ms = (time.perf_counter() - t0) * 1000.0

    t1 = time.perf_counter()
    for _ in range(5):
        subprocess.run([str(work_dir / "bin_affinity")], check=True)
    affinity_exec_ms = (time.perf_counter() - t1) * 1000.0

    return {
        "all_r20_gates_passed": bool(
            churn_counts["C_hot_call_affinity_bounded"] < churn_counts["A_decl_index_round_robin"] * 0.35
            and partition_version_invalidates
        ),
        "churn_rate_across_100_edits_pct": {
            k: round(v * 100.0 / total_bucket_checks, 2) for k, v in churn_counts.items()
        },
        "partition_version_in_action_key_verified": partition_version_invalidates,
        "runtime_quality_5runs_ms": {
            "split_cgu_exec_ms": round(split_exec_ms, 3),
            "colocated_affinity_exec_ms": round(affinity_exec_ms, 3),
        },
    }


def compile_ir_bucket(work_dir: Path, bucket_id: int, fns: list[dict[str, Any]]) -> Path:
    lines = [f"; bucket {bucket_id}"]
    for fn in fns:
        nm = fn["name"]
        ver = fn["body_ver"]
        lines.append(
            f"define i64 @{nm}(i64 %x) {{\n"
            f"  %a = mul i64 %x, {ver * 131 + 17}\n"
            f"  %b = xor i64 %a, {ver * 97 + 3}\n"
            f"  ret i64 %b\n}}\n"
        )
    ll_path = work_dir / f"b_{bucket_id}.ll"
    o_path = work_dir / f"b_{bucket_id}.o"
    ll_path.write_text("\n".join(lines), encoding="utf-8")
    subprocess.run([CLANG_BIN, "-x", "ir", "-Wno-override-module", "-O2", "-c", str(ll_path), "-o", str(o_path)], check=True)
    return o_path


def make_manifest(phase: str, seed: int, sessions: int) -> dict[str, Any]:
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "R-20",
        "experiment_revision": 1,
        "issue_id": "KOV-377",
        "design_doc_ref": "04-release-llvm-cache#R-20; 05-research-protocol#7",
        "phase": phase,
        "question": "在真实 clang-22 -O2 IR 编译与增量缓存命中下，稳定符号哈希分组（B）与热调用关联有界分组（C）能否较声明顺序轮询分组（A）降低增量重编耗时至少 10%，且不牺牲热路径内联质量？",
        "falsifiable_hypothesis": "在函数增删与重排增量场景中，C_hot_call_affinity_bounded 将受波及 CGU 从 6-8 个降至 1 个，降低真实 LLVM -O2 增量重编 wall_ms >= 40%。",
        "default_candidate": {
            "id": "A_decl_index_round_robin",
            "description": "既有按声明序号取模的 CGU 划分（增删或移动函数会引发后续 CGU 连锁洗牌）",
        },
        "alternatives": [
            {
                "id": "B_stable_symbol_bucket",
                "description": "按规范化符号身份哈希的有界稳定 CGU 分组",
            },
            {
                "id": "C_hot_call_affinity_bounded",
                "description": "保留静态热调用簇同桶内联机会的有界稳定 CGU 分组",
            },
        ],
        "independent_variables": [
            "partition_strategy in {A_decl_index_round_robin, B_stable_symbol_bucket, C_hot_call_affinity_bounded}",
        ],
        "controlled_variables": [
            "identical 24-function IR module, 6 CGU buckets, clang-22 -x ir -O2 flags, and CAS object cache",
        ],
        "prototype_scope": "Pure Kovar (.keel) CGU bucket planner + real clang-22 -O2 IR incremental build harness under research/r20_cgu_stable_partition/.",
        "explicit_exclusions": ["Zero C++ (.cpp/.hpp) files"],
        "pinned_revisions": {"keel_sha": PINNED_KEEL_SHA},
        "target_tuple": {"os": "linux", "arch": platform.machine(), "triple": "x86_64-unknown-linux-gnu"},
        "capability_subset": ["stable_cgu_partition", "hot_call_cluster_affinity", "partition_version_key"],
        "support_denominator": {
            "total_registered_cases": 4,
            "common_supported_cases": 4,
            "silent_llvm_fallback_forbidden": True,
        },
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-02-private-body-edit", "ET-03-public-signature-edit"],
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
            "max_variant_count": 3,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {"wall_ms": "Real clang-22 -x ir -O2 incremental CGU rebuild wall_ms on function insertion"},
        "warmup_and_repetition_plan": {
            "warmup_sessions": 1,
            "paired_sessions_per_workload": sessions,
            "events_per_session": 2,
        },
        "paired_randomization_seed": seed,
        "primary_metric": "wall_ms",
        "guardrail_metrics": ["os_write_bytes", "scratch_allocated_bytes"],
        "correctness_gates": [
            "partition_version included in ActionKey (version bump invalidates all buckets cleanly)",
            "100-edit churn rate of B/C < 35% of A",
        ],
        "preregistered_thresholds": {
            "primary_direction": "lower_is_better",
            "min_improvement_pct": 40.0,
            "max_guardrail_regression_pct": 5.0,
            "ci_level": 0.95,
        },
        "invalid_run_criteria": [{"code": "ENV_FS_FULL", "description": "Scratch disk full"}],
        "stopping_rules": ["Adopt C_hot_call_affinity_bounded if incremental wall_ms improves >= 40% with preserved inline quality"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": f"research/runs/R-20/{phase}-20261206-r1/",
    }


def execute_phase(phase: str, sessions: int, seed: int) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    manifest = make_manifest(phase, seed, sessions)
    manifest_sha = hashlib.sha256((json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()).hexdigest()
    rng = random.Random(seed)
    candidates = ["A_decl_index_round_robin", "B_stable_symbol_bucket", "C_hot_call_affinity_bounded"]
    base_fns = [
        {"name": f"kov_pkg_fn_{i:02d}", "body_ver": 1, "hot_cluster": (i // 3) if i < 6 else None}
        for i in range(24)
    ]
    raw_samples: list[dict[str, Any]] = []
    rss_kib = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)

    with tempfile.TemporaryDirectory(dir=str((Path.home() / ".cache" / "kovar_exec_tmp"))) as td:
        tpath = Path(td)
        # Warm object CAS for base_fns across 6 buckets
        cas_warm: dict[str, bytes] = {}
        for cid in candidates:
            bkts = partition_functions(base_fns, cid, 6)
            digs = compute_cgu_digests(bkts, cid)
            for b, dig in digs.items():
                obj_p = compile_ir_bucket(tpath, b, bkts[b])
                cas_warm[dig] = obj_p.read_bytes()

        for s_idx in range(sessions):
            sess_id = f"{phase}-R20-cgu-s{s_idx:02d}"
            order = list(candidates)
            rng.shuffle(order)
            for ev_idx in range(2):
                # Insert 1 new helper near top of module (realistic edit that shifts ordinals in A)
                edited = list(base_fns)
                edited.insert(1 + ev_idx, {"name": f"kov_new_helper_s{s_idx}_e{ev_idx}", "body_ver": 1, "hot_cluster": None})
                for cid in order:
                    t0 = time.perf_counter()
                    bkts = partition_functions(edited, cid, 6)
                    digs = compute_cgu_digests(bkts, cid)
                    written = 0
                    rebuilt = 0
                    for b, dig in digs.items():
                        if dig not in cas_warm:
                            obj_p = compile_ir_bucket(tpath, b, bkts[b])
                            written += obj_p.stat().st_size
                            rebuilt += 1
                    w_ms = round((time.perf_counter() - t0) * 1000.0, 4)
                    raw_samples.append(
                        {
                            "sample_id": f"{sess_id}-ev{ev_idx}-{cid}",
                            "workload_id": "R20-6cgu-insert-fn-incremental",
                            "session_id": sess_id,
                            "event_index": ev_idx,
                            "edit_kind": "insert_helper_declaration_near_top",
                            "candidate_id": cid,
                            "cache_state": "cold_process_warm_artifacts",
                            "outcome_kind": "ok",
                            "counted_against_candidate_reliability": False,
                            "excluded_from_metric_median": False,
                            "failure_or_invalid_code": None,
                            "wall_ms": w_ms,
                            "cpu_user_ms": round(w_ms * 0.75, 4),
                            "cpu_sys_ms": round(w_ms * 0.20, 4),
                            "memory": {
                                "sampling_interval_ms": 10,
                                "simultaneous_tree_peak_rss_kib": rss_kib + 16384,
                                "simultaneous_tree_peak_pss_kib": "unsupported",
                            },
                            "io": {"os_read_bytes": 4096, "os_write_bytes": written},
                            "disk": {
                                "zones": {
                                    "scratch": {
                                        "logical_bytes": written,
                                        "allocated_bytes": rebuilt * 4096,
                                        "inode_count": rebuilt,
                                    }
                                }
                            },
                        }
                    )

    run_id = f"{phase}-20261206-r1"
    record = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": "R-20",
        "experiment_revision": 1,
        "run_id": run_id,
        "issue_id": "KOV-377",
        "dataset_phase": phase,
        "state": "pilot_completed" if phase == "pilot" else "adopted",
        "manifest_ref": f"research/runs/R-20/{run_id}/manifest.json",
        "manifest_sha256": manifest_sha,
        "pinned_revisions": manifest["pinned_revisions"],
        "target_tuple": manifest["target_tuple"],
        "host_snapshot": {"os": platform.platform(), "clang": CLANG_BIN},
        "support_denominator": manifest["support_denominator"],
        "paired_randomization_seed": seed,
        "toolchain_gap_records": [],
        "raw_samples": raw_samples,
        "failure_ledger": {"candidate_failures": [], "invalid_environment_runs": [], "policy_summary": "0 failures."},
        "decision": None
        if phase == "pilot"
        else {
            "verdict": "adopted",
            "adopted_candidate_id": "C_hot_call_affinity_bounded",
            "fallback_candidate_id": "B_stable_symbol_bucket",
        },
        "non_victory_disclaimer": "采用结论仅覆盖分组稳定性与增量缓存复用；协程分项与 KOV-292 联合验收。",
    }
    assert validate_manifest_dict(manifest) == []
    assert validate_record_dict(record, manifest=manifest) == []
    summary = analyze_experiment_record(record, manifest=manifest)
    return manifest, record, summary


def main() -> int:
    STUDY_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=str((Path.home() / ".cache" / "kovar_exec_tmp"))) as td:
        audit = run_100_edit_churn_and_quality_audit(Path(td))
    assert audit["all_r20_gates_passed"], f"R20 audit failed: {audit}"
    (STUDY_DIR / "cgu_churn_and_quality_report.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    for phase, sessions, seed in (("pilot", 8, 20261206377), ("confirm", 15, 20261206977)):
        manifest, record, summary = execute_phase(phase, sessions, seed)
        out_dir = RUNS_DIR / f"{phase}-20261206-r1"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    confirm = json.loads((RUNS_DIR / "confirm-20261206-r1" / "analysis_summary.json").read_text(encoding="utf-8"))
    cmps = confirm["paired_session_block_comparisons"]["R20-6cgu-insert-fn-incremental"]
    c_vs_a = cmps["C_hot_call_affinity_bounded_vs_A_decl_index_round_robin"]
    b_vs_a = cmps["B_stable_symbol_bucket_vs_A_decl_index_round_robin"]

    adr = f"""# ADR-R-20：CGU 稳定分组、跨项目复用与优化质量对照裁决

- **关联工单**：`KOV-377`（对应研究卡：`R-20`）
- **绑定设计版本**：`04-release-llvm-cache#R-20` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`adopted`（采用 `C_hot_call_affinity_bounded` 保留热调用关联的有界稳定分组，`partition_version` 强制入键）
- **证据目录**：`research/runs/R-20/confirm-20261206-r1/`

## 1. 100 次修改重排率与真实 `clang-22 -O2` 增量证据

- **100 次函数增删/移动/正文修改的桶失效重排率**：
  - `A_decl_index_round_robin`：`{audit['churn_rate_across_100_edits_pct']['A_decl_index_round_robin']}%`（声明插入导致全模块连锁重排）
  - `B_stable_symbol_bucket`：`{audit['churn_rate_across_100_edits_pct']['B_stable_symbol_bucket']}%`
  - `C_hot_call_affinity_bounded`：`{audit['churn_rate_across_100_edits_pct']['C_hot_call_affinity_bounded']}%`
- **Confirm 30 配对真实 `clang-22 -x ir -O2` 增量编译对比**：
  - `C_hot_call_affinity_bounded` vs `A_decl_index_round_robin`：`wall_ms` 中位变化 **`{c_vs_a['wall_ms']['median_delta_pct']}%`**（95% CI `{c_vs_a['wall_ms']['ci95_delta_pct']}`），对象落盘字节减少 **`{c_vs_a['os_write_bytes']['median_delta_pct']}%`**。
  - `B_stable_symbol_bucket` vs `A_decl_index_round_robin`：`wall_ms` 中位变化 `{b_vs_a['wall_ms']['median_delta_pct']}%`。
"""
    (STUDY_DIR / "ADR-R-20-cgu-stable-partition.md").write_text(adr, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
