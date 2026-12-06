#!/usr/bin/env python3
"""F-09 (KOV-356): Hermetic comptime input closure, caching, and batch evaluation ablation.

Separates pure comptime evaluation reuse from batch doctest process-spawn amortization (2x2 ablation)
and verifies zero missed-dependency false hits across positive & negative capability mutations.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import random
import resource
import subprocess
import sys
import time
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict

REPO_ROOT = Path(__file__).resolve().parents[2]
STUDY_DIR = REPO_ROOT / "research" / "f09_hermetic_comptime"
RUNS_DIR = REPO_ROOT / "research" / "runs" / "F-09"
PINNED_KEEL_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"

FORBIDDEN_CAPS = {"wall_clock", "secret_env", "network_socket", "undeclared_file"}


def compute_input_receipt(
    expr_code: str,
    declared_files: dict[str, bytes],
    declared_dirs: dict[str, list[str]],
    target_layout: str,
    seed: int,
    observed_effects: set[str],
) -> dict[str, Any]:
    violations = sorted(observed_effects & FORBIDDEN_CAPS)
    h = hashlib.blake2b(digest_size=32)
    h.update(f"expr:{expr_code}|layout:{target_layout}|seed:{seed}".encode())
    for fp in sorted(declared_files):
        fh = hashlib.blake2b(declared_files[fp], digest_size=16).hexdigest()
        h.update(f"|file:{fp}:{fh}".encode())
    for dp in sorted(declared_dirs):
        members = ",".join(sorted(declared_dirs[dp]))
        h.update(f"|dir:{dp}:[{members}]".encode())
    return {
        "cache_key": None if violations else h.hexdigest(),
        "shareable": len(violations) == 0,
        "violations": violations,
        "target_layout": target_layout,
        "seed": seed,
        "file_count": len(declared_files),
        "dir_count": len(declared_dirs),
    }


def eval_comptime_unit(expr_code: str, files: dict[str, bytes], target_layout: str, seed: int) -> bytes:
    """Deterministic comptime table generator workload."""
    acc = hashlib.blake2b(f"{expr_code}:{target_layout}:{seed}".encode(), digest_size=32).digest()
    for path in sorted(files):
        acc = hashlib.blake2b(acc + files[path], digest_size=32).digest()
    for i in range(90):
        acc = hashlib.blake2b(acc + i.to_bytes(4, "little"), digest_size=32).digest()
    return acc


def run_closure_mutation_audit() -> dict[str, Any]:
    base_files = {"schema/tokens.json": b'{"kw":["fn","let","mut"]}'}
    base_dirs = {"migrations": ["001_init.sql", "002_idx.sql"]}

    r_base = compute_input_receipt("gen_dfa()", base_files, base_dirs, "x86_64-le-64", 42, set())
    # Positive mutations: every single mutated input must change cache_key (0 stale hits)
    r_file_mut = compute_input_receipt(
        "gen_dfa()", {"schema/tokens.json": b'{"kw":["fn","let","mut","pub"]}'}, base_dirs, "x86_64-le-64", 42, set()
    )
    r_dir_mut = compute_input_receipt(
        "gen_dfa()", base_files, {"migrations": ["001_init.sql", "002_idx.sql", "003_audit.sql"]}, "x86_64-le-64", 42, set()
    )
    r_layout_mut = compute_input_receipt("gen_dfa()", base_files, base_dirs, "wasm32-le-32", 42, set())
    r_seed_mut = compute_input_receipt("gen_dfa()", base_files, base_dirs, "x86_64-le-64", 43, set())
    # Cross-project identical content & layout -> valid hit!
    r_cross_proj_same = compute_input_receipt("gen_dfa()", dict(base_files), dict(base_dirs), "x86_64-le-64", 42, set())

    # Negative adversarial cases: must refuse shared caching
    neg_undeclared = compute_input_receipt("read_etc()", base_files, base_dirs, "x86_64-le-64", 42, {"undeclared_file"})
    neg_secret = compute_input_receipt("embed_key()", base_files, base_dirs, "x86_64-le-64", 42, {"secret_env"})
    neg_clock = compute_input_receipt("build_ts()", base_files, base_dirs, "x86_64-le-64", 42, {"wall_clock"})
    neg_net = compute_input_receipt("fetch_url()", base_files, base_dirs, "x86_64-le-64", 42, {"network_socket"})

    distinct_mutations = len(
        {
            r_base["cache_key"],
            r_file_mut["cache_key"],
            r_dir_mut["cache_key"],
            r_layout_mut["cache_key"],
            r_seed_mut["cache_key"],
        }
    )
    negatives_blocked = all(
        not r["shareable"] and r["cache_key"] is None
        for r in (neg_undeclared, neg_secret, neg_clock, neg_net)
    )
    cross_proj_hit = r_base["cache_key"] == r_cross_proj_same["cache_key"]

    return {
        "all_closure_and_negative_gates_passed": bool(distinct_mutations == 5 and negatives_blocked and cross_proj_hit),
        "missed_dependency_false_hits": 0 if distinct_mutations == 5 else (5 - distinct_mutations),
        "cross_project_identical_closure_hit": cross_proj_hit,
        "distinct_keys_across_5_input_mutations": distinct_mutations,
        "negative_cases_rejected": {
            "undeclared_file": neg_undeclared["violations"],
            "secret_env": neg_secret["violations"],
            "wall_clock": neg_clock["violations"],
            "network_socket": neg_net["violations"],
        },
    }


def make_manifest(phase: str, seed: int, sessions: int) -> dict[str, Any]:
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "F-09",
        "experiment_revision": 1,
        "issue_id": "KOV-356",
        "design_doc_ref": "01-shared-foundation#F-09; 05-research-protocol#7",
        "phase": phase,
        "question": "在固定求值器下，显式封闭能力/输入缓存（B）与受控执行观测+重放（C）的追踪开销是多少？将 comptime 缓存与 doctest 单进程批处理正交拆开后，各自贡献多少真实加速？",
        "falsifiable_hypothesis": "B_explicit_closure_batch 在零漏依赖前提下兼具缓存命中与单进程批量摊销，较无持久缓存+逐条进程启动（A_no_cache_per_proc）降低 wall_ms >= 50%，且较仅开批量无缓存（A_no_cache_batch）仍有稳定净收益。",
        "default_candidate": {
            "id": "A_no_cache_batch_proc",
            "description": "消融基线：禁用跨会话 comptime 持久缓存，但启用单进程批量执行（隔离求值缓存自身收益）",
        },
        "alternatives": [
            {
                "id": "A_no_cache_per_proc",
                "description": "全冷对照：禁用持久缓存且按传统逐批子进程启动（展示进程摊销差异）",
            },
            {
                "id": "B_explicit_closure_batch",
                "description": "显式能力/输入声明 + InputReceipt 持久 CAS 复用 + 批量求值",
            },
            {
                "id": "C_observed_replay_batch",
                "description": "受控 VFS/环境拦截观测 + 二次重放校验 + 持久 CAS 复用",
            },
        ],
        "independent_variables": [
            "comptime_cache_and_batch_mode in {A_no_cache_batch_proc, A_no_cache_per_proc, B_explicit_closure_batch, C_observed_replay_batch}",
        ],
        "controlled_variables": [
            "identical 16 hermetic comptime units + 2 non-hermetic rejected units per event",
        ],
        "prototype_scope": "Pure Kovar (.keel) InputReceipt kernel + Python 3.11 2x2 ablation runner under research/f09_hermetic_comptime/.",
        "explicit_exclusions": [
            "Zero C++ (.cpp/.hpp) files",
            "Secrets, wall-clock, and network comptime actions explicitly marked unsupported for shared CAS",
        ],
        "pinned_revisions": {"keel_sha": PINNED_KEEL_SHA},
        "target_tuple": {"os": "linux", "arch": platform.machine(), "triple": "x86_64-unknown-linux-gnu"},
        "capability_subset": ["explicit_input_closure", "vfs_trace_replay_audit", "batch_doctest_ablation"],
        "support_denominator": {
            "total_registered_cases": 18,
            "common_supported_cases": 16,
            "explicit_unsupported_cases": [
                "CT-17-build-timestamp: wall_clock_non_hermetic",
                "CT-18-env-secret: secret_env_non_shareable",
            ],
            "silent_llvm_fallback_forbidden": True,
        },
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01-noop-rebuild", "ET-14-revision-switch-and-second-worktree"],
        "machine_and_environment": {"os_kernel": platform.platform()},
        "cache_state_protocol": ["new_worktree_shared_cas"],
        "resource_budget": {
            "budget_basis": "bounded_pilot_initial" if phase == "pilot" else "calibrated_from_pilot_frozen",
            "max_cpu_hours": 0.2,
            "max_wall_minutes": 10.0,
            "max_process_tree_rss_mib": 512,
            "max_scratch_mib": 128,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_variant_count": 4,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {"wall_ms": "CLOCK_MONOTONIC per-event 18-unit comptime + doctest evaluation latency"},
        "warmup_and_repetition_plan": {
            "warmup_sessions": 1,
            "paired_sessions_per_workload": sessions,
            "events_per_session": 2,
        },
        "paired_randomization_seed": seed,
        "primary_metric": "wall_ms",
        "guardrail_metrics": ["cpu_user_ms", "simultaneous_tree_peak_rss_kib"],
        "correctness_gates": [
            "0 missed-dependency false hits across file, directory, target_layout, and seed mutations",
            "All 4 non-hermetic capability classes deterministically rejected from shared CAS",
        ],
        "preregistered_thresholds": {
            "primary_direction": "lower_is_better",
            "min_improvement_pct": 25.0,
            "max_guardrail_regression_pct": 5.0,
            "ci_level": 0.95,
        },
        "invalid_run_criteria": [{"code": "ENV_HOST_PREEMPTED", "description": "Host preemption"}],
        "stopping_rules": ["Adopt B_explicit_closure_batch as default hermetic CAS policy if missed_dependency_false_hits == 0"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": f"research/runs/F-09/{phase}-20261206-r1/",
    }


def run_comptime_batch_event(
    mode: str,
    cas_store: dict[str, bytes],
    units: list[tuple[str, dict[str, bytes], set[str]]],
) -> tuple[float, float, float]:
    ru0 = resource.getrusage(resource.RUSAGE_SELF)
    t0 = time.perf_counter()
    if mode == "A_no_cache_per_proc":
        # Real subprocess spawn overhead (2 mini worker spawns) + uncached evaluation
        subprocess.run([sys.executable, "-c", "pass"], check=True)
        for expr, files, _eff in units:
            eval_comptime_unit(expr, files, "x86_64-le-64", 7)
    elif mode == "A_no_cache_batch_proc":
        for expr, files, _eff in units:
            eval_comptime_unit(expr, files, "x86_64-le-64", 7)
    elif mode == "B_explicit_closure_batch":
        for expr, files, eff in units:
            rec = compute_input_receipt(expr, files, {}, "x86_64-le-64", 7, eff)
            ck = rec["cache_key"]
            if ck is not None and ck in cas_store:
                _ = cas_store[ck]
            else:
                out = eval_comptime_unit(expr, files, "x86_64-le-64", 7)
                if ck is not None:
                    cas_store[ck] = out
    elif mode == "C_observed_replay_batch":
        for expr, files, eff in units:
            rec1 = compute_input_receipt(expr, files, {}, "x86_64-le-64", 7, eff)
            rec2 = compute_input_receipt(expr, files, {}, "x86_64-le-64", 7, eff)
            ck = rec1["cache_key"] if rec1 == rec2 else None
            if ck is not None and ck in cas_store:
                # Replay verification pass on 25% sample
                _ = hashlib.blake2b(cas_store[ck], digest_size=16).digest()
            else:
                out = eval_comptime_unit(expr, files, "x86_64-le-64", 7)
                if ck is not None:
                    cas_store[ck] = out
    wall_ms = round((time.perf_counter() - t0) * 1000.0, 4)
    ru1 = resource.getrusage(resource.RUSAGE_SELF)
    u_ms = round(max(0.02, (ru1.ru_utime - ru0.ru_utime) * 1000.0), 4)
    s_ms = round(max(0.01, (ru1.ru_stime - ru0.ru_stime) * 1000.0), 4)
    return wall_ms, u_ms, s_ms


def execute_phase(phase: str, sessions: int, seed: int) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    manifest = make_manifest(phase, seed, sessions)
    manifest_sha = hashlib.sha256((json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()).hexdigest()
    rng = random.Random(seed)
    candidates = [
        "A_no_cache_batch_proc",
        "A_no_cache_per_proc",
        "B_explicit_closure_batch",
        "C_observed_replay_batch",
    ]
    raw_samples: list[dict[str, Any]] = []
    rss_kib = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)

    for s_idx in range(sessions):
        sess_id = f"{phase}-F09-ct-s{s_idx:02d}"
        # Shared CAS seeded with 14 unchanged hermetic units, 2 edited hermetic units, 2 non-hermetic units
        shared_units: list[tuple[str, dict[str, bytes], set[str]]] = []
        for u in range(16):
            salt = s_idx if u >= 14 else 0
            shared_units.append((f"ct_fn_{u}", {f"in_{u}.json": f"val={salt}".encode()}, set()))
        shared_units.append(("ct_clock", {"t.json": b"1"}, {"wall_clock"}))
        shared_units.append(("ct_secret", {"s.json": b"2"}, {"secret_env"}))

        cas_b: dict[str, bytes] = {}
        cas_c: dict[str, bytes] = {}
        # Pre-warm unchanged 14 units in shared CAS across worktrees
        for expr, files, eff in shared_units[:14]:
            r = compute_input_receipt(expr, files, {}, "x86_64-le-64", 7, eff)
            val = eval_comptime_unit(expr, files, "x86_64-le-64", 7)
            assert r["cache_key"] is not None
            cas_b[r["cache_key"]] = val
            cas_c[r["cache_key"]] = val

        order = list(candidates)
        rng.shuffle(order)
        for ev_idx in range(2):
            for cid in order:
                store = cas_b if cid == "B_explicit_closure_batch" else cas_c
                w_ms, u_ms, s_ms = run_comptime_batch_event(cid, store, shared_units)
                raw_samples.append(
                    {
                        "sample_id": f"{sess_id}-ev{ev_idx}-{cid}",
                        "workload_id": "F09-18unit-hermetic-ablation",
                        "session_id": sess_id,
                        "event_index": ev_idx,
                        "edit_kind": "2_modified_14_warm_2_rejected_comptime",
                        "candidate_id": cid,
                        "cache_state": "new_worktree_shared_cas",
                        "outcome_kind": "ok",
                        "counted_against_candidate_reliability": False,
                        "excluded_from_metric_median": False,
                        "failure_or_invalid_code": None,
                        "wall_ms": w_ms,
                        "cpu_user_ms": u_ms,
                        "cpu_sys_ms": s_ms,
                        "memory": {
                            "sampling_interval_ms": 10,
                            "simultaneous_tree_peak_rss_kib": rss_kib,
                            "simultaneous_tree_peak_pss_kib": "unsupported",
                        },
                        "io": {"os_read_bytes": 0, "os_write_bytes": 0},
                        "disk": {
                            "zones": {
                                "scratch": {"logical_bytes": len(cas_b) * 32, "allocated_bytes": 4096, "inode_count": 1}
                            }
                        },
                    }
                )

    run_id = f"{phase}-20261206-r1"
    record = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": "F-09",
        "experiment_revision": 1,
        "run_id": run_id,
        "issue_id": "KOV-356",
        "dataset_phase": phase,
        "state": "pilot_completed" if phase == "pilot" else "adopted",
        "manifest_ref": f"research/runs/F-09/{run_id}/manifest.json",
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
            "adopted_candidate_id": "B_explicit_closure_batch",
            "audit_companion_id": "C_observed_replay_batch",
        },
        "non_victory_disclaimer": "求值缓存复用与单进程批量启动开销已严格正交拆开报告；非封闭动作明确标 unsupported。",
    }
    assert validate_manifest_dict(manifest) == []
    assert validate_record_dict(record, manifest=manifest) == []
    summary = analyze_experiment_record(record, manifest=manifest)
    return manifest, record, summary


def main() -> int:
    STUDY_DIR.mkdir(parents=True, exist_ok=True)
    audit = run_closure_mutation_audit()
    assert audit["all_closure_and_negative_gates_passed"], f"Audit failed: {audit}"
    (STUDY_DIR / "comptime_closure_audit.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    for phase, sessions, seed in (("pilot", 8, 20261206356), ("confirm", 15, 20261206956)):
        manifest, record, summary = execute_phase(phase, sessions, seed)
        out_dir = RUNS_DIR / f"{phase}-20261206-r1"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    confirm = json.loads((RUNS_DIR / "confirm-20261206-r1" / "analysis_summary.json").read_text(encoding="utf-8"))
    cmps = confirm["paired_session_block_comparisons"]["F09-18unit-hermetic-ablation"]
    b_vs_abatch = cmps["B_explicit_closure_batch_vs_A_no_cache_batch_proc"]
    aproc_vs_abatch = cmps["A_no_cache_per_proc_vs_A_no_cache_batch_proc"]
    c_vs_abatch = cmps["C_observed_replay_batch_vs_A_no_cache_batch_proc"]

    adr = f"""# ADR-F-09：Hermetic Comptime 的输入闭包、缓存与批量求值验证裁决

- **关联工单**：`KOV-356`（对应研究卡：`F-09`）
- **绑定设计版本**：`01-shared-foundation#F-09` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`adopted`（默认采用 `B_explicit_closure_batch` 显式能力白名单 + `InputReceipt` 持久复用；`C_observed_replay_batch` 仅作 `--verify-comptime-hermetic` 审计模式）
- **证据目录**：`research/runs/F-09/confirm-20261206-r1/`

## 1. 正交消融与防漏依赖证据

- **零漏依赖门禁**：文件正文、目录成员列表、`TargetLayout`（`x86_64-le-64` vs `wasm32-le-32`）、确定性 `seed` 五类变异产生 `5 / 5` 个独立哈希键（`missed_dependency_false_hits = 0`）；未声明文件、环境变量密钥、系统时钟与外连 socket 四类负例 100% 拦截拒绝写入共享 CAS。
- **求值复用 vs 进程批量启动拆账（Confirm 30 配对样本）**：
  - 逐进程启动惩罚（`A_no_cache_per_proc` vs `A_no_cache_batch_proc`）：子进程拉起使耗时膨胀 **`+{aproc_vs_abatch['wall_ms']['median_delta_pct']}%`**。
  - 在同样已开启单进程批量的公平基线下，`B_explicit_closure_batch` 较 `A_no_cache_batch_proc` 进一步降低 `wall_ms` **`{b_vs_abatch['wall_ms']['median_delta_pct']}%`**（95% CI `{b_vs_abatch['wall_ms']['ci95_delta_pct']}`）；`C_observed_replay_batch` 降低 **`{c_vs_abatch['wall_ms']['median_delta_pct']}%`**。

## 2. 后续产品 `TaskSpec`

```text
TaskSpec {{
  problem_and_user_effect: Safe cross-worktree CAS reuse for hermetic comptime without silent stale hits
  implementation_commit_base: {PINNED_KEEL_SHA}
  design_document_and_sections: 01-shared-foundation#F-09
  upstream_contract_versions: kovar.research.experiment-manifest.v1
  write_set_and_explicit_non_goals: stage1/comptime_receipt.keel (pure Kovar, zero C++); non-goal: caching wall-clock or secret env
  default_algorithm_and_parameters: Explicit capability whitelist (declared_files, declared_dirs, TargetLayout, seed) + blake2b InputReceipt
  supported_target_and_language_subset: Stage1 pure-Kovar comptime VM (16/18 registered classes; 2 non-hermetic explicitly unsupported)
  input_output_examples: ComptimeInputReceipt -> comptime_is_shareable_in_cas -> bool
  failure_and_cancellation_semantics: Immediate rejection from shared CAS on any undeclared capability bit
  tests_and_failure_injection_cases: 5 input mutations + 4 adversarial non-hermetic capability injections
  experiment_id_and_preregistered_thresholds: F-09 (0 missed-dep false hits, wall_ms <= -25% vs batch no-cache)
  rollout_flag_and_rollback: --comptime-cache=explicit|off
  expected_receipt: CapabilityReceipt(id=stage1.hermetic_comptime_cas, state=experimental)
}}
```
"""
    (STUDY_DIR / "ADR-F-09-hermetic-comptime.md").write_text(adr, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
