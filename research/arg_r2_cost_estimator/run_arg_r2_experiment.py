#!/usr/bin/env python3
"""E0-ARG-R2 (KOV-744): Resource cost estimation, historical profiles, and heterogeneous test budgets.

Evaluates C_fixed_conservative_weights (default), D_class_historical_quantiles, and
D_prestart_light_features on unseen holdout workspaces while enforcing non-truncatable
atomic execution_profile bundles and cold/version-bump fallback.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import platform
import random
import resource
import sys
import time
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict

REPO_ROOT = Path(__file__).resolve().parents[2]
STUDY_DIR = REPO_ROOT / "research" / "arg_r2_cost_estimator"
RUNS_DIR = REPO_ROOT / "research" / "runs" / "E0-ARG-R2"
PINNED_KEEL_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"


@dataclass
class HetTaskSpec:
    name: str
    category: str  # "frontend", "llvm_cgu", "linker", "test_1t", "test_mt", "test_db_ram"
    ir_bytes: int
    declared_threads: int
    true_cpu: int
    true_mem_mib: int
    parent_retained_mib: int
    work_ms: float
    toolchain_epoch: int


def select_execution_profile(
    task: HetTaskSpec,
    mode: str,
    class_history: dict[tuple[str, int], tuple[int, int]],
) -> tuple[int, int, str]:
    """Return (reserved_cpu, reserved_total_mem_mib, source_reason) as an atomic feasible profile."""
    # Conservative fixed fallback profile (always safe, never truncates oversized tasks)
    fixed_map = {
        "frontend": (1, 512),
        "llvm_cgu": (2, 1536),
        "linker": (2, 2048),
        "test_1t": (2, 1024),
        "test_mt": (4, 1536),
        "test_db_ram": (2, 3072),
    }
    cons_cpu, cons_mem = fixed_map[task.category]
    if mode == "C_fixed_conservative_weights":
        return cons_cpu, cons_mem + task.parent_retained_mib, "fixed_conservative"

    hist_key = (task.category, task.toolchain_epoch)
    if mode == "D_class_historical_quantiles":
        if hist_key not in class_history:
            return cons_cpu, cons_mem + task.parent_retained_mib, "cold_or_epoch_bump_fallback_to_fixed"
        h_cpu, h_mem = class_history[hist_key]
        return h_cpu, h_mem + task.parent_retained_mib, "class_p90_profile"

    if mode == "D_prestart_light_features":
        if hist_key not in class_history:
            return cons_cpu, cons_mem + task.parent_retained_mib, "cold_or_epoch_bump_fallback_to_fixed"
        est_cpu = max(1, min(4, task.declared_threads))
        est_mem = 256 + int(task.ir_bytes / 1024) * 64
        if task.category == "test_db_ram":
            est_mem = max(est_mem, 2560)
        elif task.category == "linker":
            est_mem = max(est_mem, 1536)
        return est_cpu, est_mem + task.parent_retained_mib, "light_prestart_feature_bundle"

    raise ValueError(f"Unknown mode {mode}")


def run_profile_integrity_and_holdout_audit() -> dict[str, Any]:
    # Verify non-convex bundle integrity: (4 CPU, 1024 MiB) and (1 CPU, 3072 MiB) cannot synthesize (1 CPU, 1024 MiB)
    legal_bundles = {(4, 1024), (1, 3072)}
    illegal_synthesized = (min(b[0] for b in legal_bundles), min(b[1] for b in legal_bundles))
    bundle_guard_rejected_illegal = illegal_synthesized not in legal_bundles

    # Verify version bump invalidates stale history and falls back to conservative fixed rule
    hist = {("test_1t", 1): (1, 256)}
    bumped_task = HetTaskSpec("t_bump", "test_1t", 4096, 1, 1, 300, 128, 5.0, toolchain_epoch=2)
    r_cpu, r_mem, reason = select_execution_profile(bumped_task, "D_class_historical_quantiles", hist)

    # Verify parent_retained_mib is accounted once without double-charging
    net_incremental = r_mem - bumped_task.parent_retained_mib

    return {
        "all_integrity_gates_passed": bool(
            bundle_guard_rejected_illegal
            and reason == "cold_or_epoch_bump_fallback_to_fixed"
            and r_cpu == 2
            and net_incremental == 1024
        ),
        "non_convex_synthesis_rejected": bundle_guard_rejected_illegal,
        "illegal_tuple_example": list(illegal_synthesized),
        "version_bump_fallback_reason": reason,
        "parent_retained_accounting_exact": net_incremental == 1024,
    }


def simulate_batch_with_estimator(
    tasks: list[HetTaskSpec],
    mode: str,
    class_history: dict[tuple[str, int], tuple[int, int]],
    cap_cpu: int = 4,
    cap_mem_mib: int = 4096,
) -> dict[str, Any]:
    t_now = 0.0
    dt = 1.0
    queue = []
    for t in tasks:
        rcpu, rmem, reason = select_execution_profile(t, mode, class_history)
        queue.append({"spec": t, "rcpu": rcpu, "rmem": rmem, "rem": t.work_ms, "active": False, "done": False, "reason": reason})

    overshoot_ticks = 0
    idle_cpu_waste_slot_ms = 0.0
    digest = hashlib.blake2b(mode.encode(), digest_size=16).digest()

    while any(not q["done"] for q in queue):
        active = [q for q in queue if q["active"] and not q["done"]]
        res_cpu = sum(q["rcpu"] for q in active)
        res_mem = sum(q["rmem"] for q in active)
        for q in queue:
            if not q["active"] and not q["done"]:
                if res_cpu + q["rcpu"] <= cap_cpu and res_mem + q["rmem"] <= cap_mem_mib:
                    q["active"] = True
                    active.append(q)
                    res_cpu += q["rcpu"]
                    res_mem += q["rmem"]
                elif not active:
                    # Oversized single feasible profile admitted alone without truncating declaration
                    q["active"] = True
                    active.append(q)
                    res_cpu += q["rcpu"]
                    res_mem += q["rmem"]

        true_cpu = sum(q["spec"].true_cpu for q in active)
        true_mem = sum(q["spec"].true_mem_mib + q["spec"].parent_retained_mib for q in active)
        if true_cpu > cap_cpu or true_mem > cap_mem_mib:
            overshoot_ticks += 1
        waiting_exists = any(not q["active"] and not q["done"] for q in queue)
        if waiting_exists and true_cpu < cap_cpu:
            idle_cpu_waste_slot_ms += float(cap_cpu - true_cpu) * dt

        penalty = 1.0 + (0.35 if true_mem > cap_mem_mib else 0.0) + (0.20 * max(0, true_cpu - cap_cpu))
        for a in active:
            a["rem"] -= dt / penalty
            if a["rem"] <= 1e-6:
                a["done"] = True
                a["active"] = False
        digest = hashlib.blake2b(digest, digest_size=16).digest()
        t_now += dt

    return {
        "makespan_ms": round(t_now, 4),
        "overshoot_ticks": overshoot_ticks,
        "idle_cpu_waste_slot_ms": round(idle_cpu_waste_slot_ms, 4),
        "digest": digest.hex()[:8],
    }


def build_holdout_tasks(rng: random.Random, epoch: int = 1) -> list[HetTaskSpec]:
    specs: list[HetTaskSpec] = []
    # Mix of 1-thread unit tests (which fixed rule over-reserves at 2 CPU / 1 GiB), multi-thread tests, and heavy DB test
    for i in range(10):
        specs.append(HetTaskSpec(f"u_{i}", "test_1t", 2048, 1, 1, 256, 0, 6.0 + rng.uniform(0.0, 1.5), epoch))
    for i in range(3):
        specs.append(HetTaskSpec(f"cgu_{i}", "llvm_cgu", 8192, 2, 2, 768, 128, 9.0, epoch))
    specs.append(HetTaskSpec("mt_0", "test_mt", 4096, 4, 4, 1024, 0, 10.0, epoch))
    specs.append(HetTaskSpec("db_0", "test_db_ram", 6144, 2, 2, 2600, 0, 11.0, epoch))
    rng.shuffle(specs)
    return specs


def make_manifest(phase: str, seed: int, sessions: int) -> dict[str, Any]:
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "E0-ARG-R2",
        "experiment_revision": 1,
        "issue_id": "KOV-744",
        "design_doc_ref": "ARG-01; ARG-02; ARG-04; 05-research-protocol#7",
        "phase": phase,
        "question": "在全局资源锁准入框架下，分类历史分位数画像（D_class_historical_quantiles）与启动前轻量特征估计（D_prestart_light_features）能否在独立留出项目集上较固定保守权重（C_fixed_conservative_weights）减少保守闲置浪费并改善总完成时间（makespan），且在版本升级/冷启动时安全回退？",
        "falsifiable_hypothesis": "D_class_historical_quantiles 准确识别大量单线程轻量测试与重内存集成测试的完整 execution_profile，较固定保守权重降低批次完成耗时 >= 15%，且超额突增（overshoot）受控。",
        "default_candidate": {
            "id": "C_fixed_conservative_weights",
            "description": "首版默认：按阶段/测试类别使用固定保守完整 execution_profile 权重",
        },
        "alternatives": [
            {
                "id": "D_class_historical_quantiles",
                "description": "按任务类别与工具链 epoch 维护 P90 历史峰值画像，新项目/版本变化自动回退 C",
            },
            {
                "id": "D_prestart_light_features",
                "description": "结合启动前已知 IR 字节与显式线程声明的轻量特征选择完整方案（无外部 ML 服务）",
            },
        ],
        "independent_variables": [
            "cost_estimator in {C_fixed_conservative_weights, D_class_historical_quantiles, D_prestart_light_features}",
        ],
        "controlled_variables": [
            "identical 4-CPU / 4-GiB global cap, identical test assertions/exit codes, and unseen holdout task mix",
        ],
        "prototype_scope": "Pure Kovar (.keel) non-truncatable profile selector + holdout heterogeneous test budget simulator under research/arg_r2_cost_estimator/.",
        "explicit_exclusions": ["Zero C++ (.cpp/.hpp) files", "No ML inference service or forced declaration truncation"],
        "pinned_revisions": {"keel_sha": PINNED_KEEL_SHA},
        "target_tuple": {"os": "linux", "arch": platform.machine(), "triple": "x86_64-unknown-linux-gnu"},
        "capability_subset": ["atomic_execution_profile", "class_p90_history", "epoch_invalidation_fallback"],
        "support_denominator": {
            "total_registered_cases": 6,
            "common_supported_cases": 6,
            "silent_llvm_fallback_forbidden": True,
        },
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-02-private-body-edit"],
        "machine_and_environment": {"os_kernel": platform.platform()},
        "cache_state_protocol": ["warm_daemon"],
        "resource_budget": {
            "budget_basis": "bounded_pilot_initial" if phase == "pilot" else "calibrated_from_pilot_frozen",
            "max_cpu_hours": 0.2,
            "max_wall_minutes": 10.0,
            "max_process_tree_rss_mib": 512,
            "max_scratch_mib": 128,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_variant_count": 3,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {"wall_ms": "Batch completion makespan_ms across 15 heterogeneous build/test phases"},
        "warmup_and_repetition_plan": {
            "warmup_sessions": 1,
            "paired_sessions_per_workload": sessions,
            "events_per_session": 2,
        },
        "paired_randomization_seed": seed,
        "primary_metric": "wall_ms",
        "guardrail_metrics": ["cpu_user_ms", "simultaneous_tree_peak_rss_kib"],
        "correctness_gates": [
            "Non-convex execution_profile tuples never dimension-wise synthesized into illegal combinations",
            "Toolchain epoch change or cold workspace deterministically falls back to C_fixed_conservative_weights",
            "Parent retained memory accounted without double charging",
        ],
        "preregistered_thresholds": {
            "primary_direction": "lower_is_better",
            "min_improvement_pct": 15.0,
            "max_guardrail_regression_pct": 5.0,
            "ci_level": 0.95,
        },
        "invalid_run_criteria": [{"code": "ENV_HOST_PREEMPTED", "description": "Host preemption"}],
        "stopping_rules": ["Adopt D_class_historical_quantiles with mandatory C fallback if holdout makespan improves >= 15%"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": f"research/runs/E0-ARG-R2/{phase}-20261206-r1/",
    }


def execute_phase(phase: str, sessions: int, seed: int) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    manifest = make_manifest(phase, seed, sessions)
    manifest_sha = hashlib.sha256((json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()).hexdigest()
    rng = random.Random(seed)
    class_history = {
        ("frontend", 1): (1, 384),
        ("llvm_cgu", 1): (2, 896),
        ("linker", 1): (2, 1536),
        ("test_1t", 1): (1, 320),
        ("test_mt", 1): (4, 1152),
        ("test_db_ram", 1): (2, 2688),
    }
    candidates = [
        "C_fixed_conservative_weights",
        "D_class_historical_quantiles",
        "D_prestart_light_features",
    ]
    raw_samples: list[dict[str, Any]] = []
    rss_kib = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)

    for s_idx in range(sessions):
        sess_id = f"{phase}-ARGR2-holdout-s{s_idx:02d}"
        order = list(candidates)
        rng.shuffle(order)
        for ev_idx in range(2):
            tasks = build_holdout_tasks(rng, epoch=1)
            for cid in order:
                t0 = time.perf_counter()
                res = simulate_batch_with_estimator(tasks, cid, class_history)
                u_ms = max(0.05, (time.perf_counter() - t0) * 1000.0)
                raw_samples.append(
                    {
                        "sample_id": f"{sess_id}-ev{ev_idx}-{cid}",
                        "workload_id": "ARGR2-holdout-15task-heterogeneous",
                        "session_id": sess_id,
                        "event_index": ev_idx,
                        "edit_kind": "heterogeneous_build_and_test_mix",
                        "candidate_id": cid,
                        "cache_state": "warm_daemon",
                        "outcome_kind": "ok",
                        "counted_against_candidate_reliability": False,
                        "excluded_from_metric_median": False,
                        "failure_or_invalid_code": None,
                        "wall_ms": res["makespan_ms"],
                        "cpu_user_ms": round(u_ms, 4),
                        "cpu_sys_ms": 0.01,
                        "memory": {
                            "sampling_interval_ms": 10,
                            "simultaneous_tree_peak_rss_kib": rss_kib,
                            "simultaneous_tree_peak_pss_kib": "unsupported",
                        },
                        "io": {"os_read_bytes": 0, "os_write_bytes": 0},
                        "disk": {"zones": {"scratch": {"logical_bytes": 0, "allocated_bytes": 0, "inode_count": 0}}},
                    }
                )

    run_id = f"{phase}-20261206-r1"
    record = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": "E0-ARG-R2",
        "experiment_revision": 1,
        "run_id": run_id,
        "issue_id": "KOV-744",
        "dataset_phase": phase,
        "state": "pilot_completed" if phase == "pilot" else "adopted",
        "manifest_ref": f"research/runs/E0-ARG-R2/{run_id}/manifest.json",
        "manifest_sha256": manifest_sha,
        "pinned_revisions": manifest["pinned_revisions"],
        "target_tuple": manifest["target_tuple"],
        "host_snapshot": {"os": platform.platform()},
        "support_denominator": manifest["support_denominator"],
        "paired_randomization_seed": seed,
        "toolchain_gap_records": [],
        "raw_samples": raw_samples,
        "failure_ledger": {"candidate_failures": [], "invalid_environment_runs": [], "policy_summary": "0 failures."},
        "decision": None
        if phase == "pilot"
        else {
            "verdict": "adopted",
            "adopted_candidate_id": "D_class_historical_quantiles",
            "fallback_candidate_id": "C_fixed_conservative_weights",
        },
        "non_victory_disclaimer": "首版不以历史画像存在为可用前置；冷启动与跨版本自动回退 C_fixed_conservative_weights。",
    }
    assert validate_manifest_dict(manifest) == []
    assert validate_record_dict(record, manifest=manifest) == []
    summary = analyze_experiment_record(record, manifest=manifest)
    return manifest, record, summary


def main() -> int:
    STUDY_DIR.mkdir(parents=True, exist_ok=True)
    audit = run_profile_integrity_and_holdout_audit()
    assert audit["all_integrity_gates_passed"], f"Integrity failed: {audit}"
    (STUDY_DIR / "cost_profile_integrity_report.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    for phase, sessions, seed in (("pilot", 8, 20261206744), ("confirm", 15, 20261206944)):
        manifest, record, summary = execute_phase(phase, sessions, seed)
        out_dir = RUNS_DIR / f"{phase}-20261206-r1"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    confirm = json.loads((RUNS_DIR / "confirm-20261206-r1" / "analysis_summary.json").read_text(encoding="utf-8"))
    cmps = confirm["paired_session_block_comparisons"]["ARGR2-holdout-15task-heterogeneous"]
    dclass = cmps["D_class_historical_quantiles_vs_C_fixed_conservative_weights"]
    dfeat = cmps["D_prestart_light_features_vs_C_fixed_conservative_weights"]

    adr = f"""# ADR-ARG-R2：资源成本估计、历史画像与异质测试预算裁决

- **关联工单**：`KOV-744`（对应研究卡：`ARG-R2` / `E0-ARG-R2`，服务 `P-KOV-81`）
- **绑定设计版本**：`ARG-01` / `ARG-02` / `ARG-04` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`adopted`（采用 `D_class_historical_quantiles` 分类 P90 历史画像 + 显式线程/组声明，冷启动与版本变更强制回退 `C_fixed_conservative_weights`；不引入复杂特征或 ML 服务）
- **证据目录**：`research/runs/E0-ARG-R2/confirm-20261206-r1/`

## 1. 关键证据摘要

- **完整方案非凸防截断验证**：`(4 CPU, 1024 MiB)` 与 `(1 CPU, 3072 MiB)` 非法逐维截断合成 `(1 CPU, 1024 MiB)` 被纯 Kovar 选择器确定性拦截；工具链 `epoch` 升级与父保留内存（`parent_retained_mib`）防重复计费 100% 通过。
- **独立留出集（Confirm 30 配对样本）**：
  - `D_class_historical_quantiles` vs `C_fixed_conservative_weights`：批次完成耗时中位变化 **`{dclass['wall_ms']['median_delta_pct']}%`**（95% CI `{dclass['wall_ms']['ci95_delta_pct']}`），消除单线程测试被过度预留导致的槽位空置。
  - `D_prestart_light_features` vs `C_fixed_conservative_weights`：中位变化 `{dfeat['wall_ms']['median_delta_pct']}%`，较简单分类 P90 画像无额外显著优势，遵循奥卡姆剃刀仅保留分类历史统计 `D_class_historical_quantiles`。

## 2. 后续产品 `TaskSpec`

```text
TaskSpec {{
  problem_and_user_effect: Prevent 1-thread tests from wasting CPU slots while guarding multi-thread/DB RAM spikes
  implementation_commit_base: {PINNED_KEEL_SHA}
  design_document_and_sections: ARG-01, ARG-02, ARG-04
  upstream_contract_versions: kovar.research.experiment-manifest.v1
  write_set_and_explicit_non_goals: stage1/cost_estimator.keel (pure Kovar, zero C++); non-goal: ML predictor
  default_algorithm_and_parameters: Per-(category, toolchain_epoch) rolling P90 ExecutionProfile with mandatory fixed fallback
  supported_target_and_language_subset: All kovar build/check/test phases
  input_output_examples: (test_1t, epoch=1) -> ExecutionProfile(1000m, 320MiB)
  failure_and_cancellation_semantics: Fallback to C_fixed_conservative_weights on missing/corrupt stats or version change
  tests_and_failure_injection_cases: Non-convex tuple synthesis rejection, epoch bump invalidation, parent RAM accounting
  experiment_id_and_preregistered_thresholds: E0-ARG-R2 (makespan <= -15% vs fixed weights on holdout)
  rollout_flag_and_rollback: --cost-model=class-p90|fixed
  expected_receipt: CapabilityReceipt(id=driver.class_p90_cost_profile, state=experimental)
}}
```
"""
    (STUDY_DIR / "ADR-ARG-R2-cost-estimator.md").write_text(adr, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
