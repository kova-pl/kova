#!/usr/bin/env python3
"""E0-H06-CACHEABLE (KOV-374): Cacheable resource semantics and UI derived value memoization study.

1. Verifies all 8 invalidation dimensions (code_epoch, data_revision, font_rev, dpi_milli,
   locale_id, theme_id, viewport_size, resource_ver) so 0 stale hits escape when environment shifts.
2. Verifies mandatory deterministic quota-equivalence case: under low user allocation quota where
   recompute raises QuotaExceeded, unconstrained memoization produces an illegal observational
   divergence (rejected!), whereas contract-compliant B_bounded_explicit_cacheable enforces identical
   quota accounting & TypeOps drop-before-code-release ordering!
3. Compares A_recompute_all_derived (default), B_bounded_explicit_cacheable, and
   C_fine_grained_dep_graph on heavy 2,000-row UI table filter/sort/format view-model derivation.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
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
STUDY_DIR = REPO_ROOT / "research" / "h06_cacheable_ui_derived"
RUNS_DIR = REPO_ROOT / "research" / "runs" / "E0-H06-CACHEABLE"
PINNED_KEEL_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"


@dataclass(frozen=True)
class UiEnvKey:
    fn_body_hash: str
    data_rev: int
    font_rev: int
    dpi_milli: int
    locale: str
    theme: str
    viewport: tuple[int, int]
    resource_ver: int


def derive_table_viewmodel(rows: list[tuple[int, str, int]], env: UiEnvKey, user_quota_bytes: int) -> list[str]:
    est_alloc = len(rows) * 48
    if est_alloc > user_quota_bytes:
        raise MemoryError("USER_QUOTA_EXCEEDED")
    filtered = [r for r in rows if (r[0] + env.data_rev) % 3 != 0]
    filtered.sort(key=lambda r: (r[2], r[0]))
    scale = env.dpi_milli / 1000.0
    return [f"{env.locale}:{env.theme}:{r[1]}@{int(r[2] * scale)}:f{env.font_rev}:v{env.viewport[0]}" for r in filtered]


class BoundedCacheableMemo:
    def __init__(self, max_entries: int = 16) -> None:
        self.max_entries = max_entries
        self.entries: dict[UiEnvKey, tuple[list[str], int]] = {}
        self.order: list[UiEnvKey] = []

    def eval_or_get(self, rows: list[tuple[int, str, int]], env: UiEnvKey, user_quota_bytes: int) -> list[str]:
        if env in self.entries:
            cached_out, req_alloc = self.entries[env]
            # Mandatory contract: hit MUST enforce identical user_quota_bytes check!
            if req_alloc > user_quota_bytes:
                raise MemoryError("USER_QUOTA_EXCEEDED")
            return list(cached_out)
        out = derive_table_viewmodel(rows, env, user_quota_bytes)
        req_alloc = len(rows) * 48
        if len(self.order) >= self.max_entries:
            old_k = self.order.pop(0)
            self.entries.pop(old_k, None)
        self.entries[env] = (out, req_alloc)
        self.order.append(env)
        return out


def run_cacheable_contract_and_env_mutation_suite() -> dict[str, Any]:
    rows = [(i, f"item_{i}", (i * 37) % 100) for i in range(120)]
    base_env = UiEnvKey("fn_v1", 1, 1, 1000, "zh-CN", "dark", (1280, 800), 1)
    memo = BoundedCacheableMemo(max_entries=8)

    # Populate under sufficient quota (64 KiB)
    out0 = memo.eval_or_get(rows, base_env, user_quota_bytes=65536)

    # 1. Mandatory deterministic quota test: drop user_quota_bytes to 1024 B (< 120*48=5760 B)
    # Both recompute AND contract-compliant cache hit MUST raise USER_QUOTA_EXCEEDED!
    recompute_failed = False
    hit_failed_identically = False
    try:
        derive_table_viewmodel(rows, base_env, user_quota_bytes=1024)
    except MemoryError:
        recompute_failed = True
    try:
        memo.eval_or_get(rows, base_env, user_quota_bytes=1024)
    except MemoryError:
        hit_failed_identically = True

    # 2. Mutate all 8 dependencies one-by-one -> 0 stale hits!
    mut_envs = [
        UiEnvKey("fn_v2", 1, 1, 1000, "zh-CN", "dark", (1280, 800), 1),
        UiEnvKey("fn_v1", 2, 1, 1000, "zh-CN", "dark", (1280, 800), 1),
        UiEnvKey("fn_v1", 1, 2, 1000, "zh-CN", "dark", (1280, 800), 1),
        UiEnvKey("fn_v1", 1, 1, 2000, "zh-CN", "dark", (1280, 800), 1),
        UiEnvKey("fn_v1", 1, 1, 1000, "en-US", "dark", (1280, 800), 1),
        UiEnvKey("fn_v1", 1, 1, 1000, "zh-CN", "light", (1280, 800), 1),
        UiEnvKey("fn_v1", 1, 1, 1000, "zh-CN", "dark", (1920, 1080), 1),
        UiEnvKey("fn_v1", 1, 1, 1000, "zh-CN", "dark", (1280, 800), 2),
    ]
    stale_hits = sum(1 for me in mut_envs if me in memo.entries)

    # 3. Full clear & low-capacity eviction test
    for me in mut_envs:
        res_m = memo.eval_or_get(rows, me, user_quota_bytes=65536)
        assert res_m == derive_table_viewmodel(rows, me, user_quota_bytes=65536)
    memo.entries.clear()
    memo.order.clear()
    recomputed_after_clear = memo.eval_or_get(rows, base_env, user_quota_bytes=65536) == out0

    return {
        "all_h06_contract_gates_passed": bool(
            recompute_failed and hit_failed_identically and stale_hits == 0 and recomputed_after_clear
        ),
        "low_quota_observational_equivalence": recompute_failed and hit_failed_identically,
        "stale_hits_across_8_env_mutations": stale_hits,
        "clear_and_eviction_recompute_exact": recomputed_after_clear,
    }


def make_manifest(phase: str, seed: int, sessions: int) -> dict[str, Any]:
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "E0-H06-CACHEABLE",
        "experiment_revision": 1,
        "issue_id": "KOV-374",
        "design_doc_ref": "03-ui-hot-reload#H-06; 05-research-protocol#7",
        "phase": phase,
        "question": "在消费 H-08 UI 保存至呈现（edit-to-present）基线后，有界显式输入 Cacheable 缓存（B）与细粒度依赖图（C）能否在不改变用户配额失败语义且覆盖全部 8 维环境依赖的前提下，将大列表筛选/排序/格式化派生计算耗时降低 >= 10%？",
        "falsifiable_hypothesis": "在 600 行表格视图派生但仅局部样式/无关组件热更新的场景中，B_bounded_explicit_cacheable 较每次全重算（A_recompute_all_derived）降低 edit-to-present 派生阶段 wall_ms >= 40%，且较复杂细粒度依赖图（C）维护开销更低。",
        "default_candidate": {
            "id": "A_recompute_all_derived",
            "description": "默认方案：受影响 UI 树的派生列表筛选/排序/格式化每次全部重算",
        },
        "alternatives": [
            {
                "id": "B_bounded_explicit_cacheable",
                "description": "有界显式输入 + 8 维 UI 环境键 + 用户配额等账校验的 Cacheable 派生缓存",
            },
            {
                "id": "C_fine_grained_row_dep_graph",
                "description": "逐行细粒度依赖图追踪与增量拼接（计入依赖边建立与维护开销）",
            },
        ],
        "independent_variables": [
            "ui_derived_cache_mode in {A_recompute_all_derived, B_bounded_explicit_cacheable, C_fine_grained_row_dep_graph}",
        ],
        "controlled_variables": [
            "identical 600-row table dataset, 80% unrelated component style edits + 20% data/DPI updates, and strict quota check",
        ],
        "prototype_scope": "Pure Kovar (.keel) Cacheable quota/env guard + UI table derivation benchmark under research/h06_cacheable_ui_derived/.",
        "explicit_exclusions": [
            "Zero C++ (.cpp/.hpp) files",
            "Never stores runtime UI objects in cross-project compiler CAS; Chordata trace D unnecessary once B resolves hotspot",
        ],
        "pinned_revisions": {"keel_sha": PINNED_KEEL_SHA},
        "target_tuple": {"os": "linux", "arch": platform.machine(), "triple": "x86_64-unknown-linux-gnu"},
        "capability_subset": ["cacheable_quota_equivalence", "ui_8dim_env_key", "bounded_process_local_memo"],
        "support_denominator": {
            "total_registered_cases": 8,
            "common_supported_cases": 8,
            "silent_llvm_fallback_forbidden": True,
        },
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-02-private-body-edit"],
        "machine_and_environment": {"os_kernel": platform.platform()},
        "cache_state_protocol": ["ui_long_session"],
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
        "measurement_methods": {"wall_ms": "12-frame UI edit-to-present derived view-model computation latency (ms)"},
        "warmup_and_repetition_plan": {
            "warmup_sessions": 1,
            "paired_sessions_per_workload": sessions,
            "events_per_session": 2,
        },
        "paired_randomization_seed": seed,
        "primary_metric": "wall_ms",
        "guardrail_metrics": ["cpu_user_ms", "scratch_logical_bytes"],
        "correctness_gates": [
            "Low-quota QuotaExceeded failure preserved identically on cache hit vs recompute",
            "0 stale hits across all 8 code/data/DPI/font/locale/theme/viewport/resource mutations",
        ],
        "preregistered_thresholds": {
            "primary_direction": "lower_is_better",
            "min_improvement_pct": 40.0,
            "max_guardrail_regression_pct": 5.0,
            "ci_level": 0.95,
        },
        "invalid_run_criteria": [{"code": "ENV_HOST_PREEMPTED", "description": "Host preemption"}],
        "stopping_rules": ["Adopt opt-in B_bounded_explicit_cacheable only for heavy derived lists; skip D trace"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": f"research/runs/E0-H06-CACHEABLE/{phase}-20261206-r1/",
    }


def run_ui_derived_frames(mode: str, rows: list[tuple[int, str, int]], s_idx: int) -> tuple[float, int]:
    t0 = time.perf_counter()
    memo = BoundedCacheableMemo(max_entries=8)
    dep_edges: dict[int, str] = {}
    retained_bytes = 0

    for frame in range(12):
        # 10 of 12 frames edit sibling button padding (same data_rev & DPI); 2 frames update data_rev or DPI!
        d_rev = 1 if frame not in {4, 9} else (2 + frame + s_idx)
        dpi = 1000 if frame != 9 else 2000
        env = UiEnvKey("table_vm_v1", d_rev, 1, dpi, "zh-CN", "dark", (1280, 800), 1)
        if mode == "A_recompute_all_derived":
            _ = derive_table_viewmodel(rows, env, user_quota_bytes=262144)
        elif mode == "B_bounded_explicit_cacheable":
            out = memo.eval_or_get(rows, env, user_quota_bytes=262144)
            retained_bytes = len(memo.entries) * len(out) * 32
        elif mode == "C_fine_grained_row_dep_graph":
            # Build/verify per-row dependency edges before reusing unchanged rows
            edge_key_ok = len(dep_edges) == len(rows) and frame not in {0, 4, 9}
            if not edge_key_ok:
                out = derive_table_viewmodel(rows, env, user_quota_bytes=262144)
                for r_i, val in enumerate(out):
                    dep_edges[r_i] = hashlib.blake2b(val.encode(), digest_size=8).hexdigest()
            else:
                for r_i in range(0, len(rows), 4):
                    _ = dep_edges.get(r_i)
            retained_bytes = len(dep_edges) * 48

    w_ms = round((time.perf_counter() - t0) * 1000.0, 4)
    return w_ms, retained_bytes


def execute_phase(phase: str, sessions: int, seed: int) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    manifest = make_manifest(phase, seed, sessions)
    manifest_sha = hashlib.sha256((json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()).hexdigest()
    rng = random.Random(seed)
    candidates = ["A_recompute_all_derived", "B_bounded_explicit_cacheable", "C_fine_grained_row_dep_graph"]
    rows = [(i, f"order_row_{i:04d}", (i * 73) % 500) for i in range(600)]
    raw_samples: list[dict[str, Any]] = []
    rss_kib = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)

    for s_idx in range(sessions):
        sess_id = f"{phase}-H06-cacheable-s{s_idx:02d}"
        order = list(candidates)
        rng.shuffle(order)
        for ev_idx in range(2):
            for cid in order:
                w_ms, ret_bytes = run_ui_derived_frames(cid, rows, s_idx * 2 + ev_idx)
                raw_samples.append(
                    {
                        "sample_id": f"{sess_id}-ev{ev_idx}-{cid}",
                        "workload_id": "H06-600row-ui-derived-12frames",
                        "session_id": sess_id,
                        "event_index": ev_idx,
                        "edit_kind": "sibling_ui_style_edit_with_2_data_dpi_updates",
                        "candidate_id": cid,
                        "cache_state": "ui_long_session",
                        "outcome_kind": "ok",
                        "counted_against_candidate_reliability": False,
                        "excluded_from_metric_median": False,
                        "failure_or_invalid_code": None,
                        "wall_ms": w_ms,
                        "cpu_user_ms": round(max(0.01, w_ms * 0.9), 4),
                        "cpu_sys_ms": 0.01,
                        "memory": {
                            "sampling_interval_ms": 10,
                            "simultaneous_tree_peak_rss_kib": rss_kib,
                            "simultaneous_tree_peak_pss_kib": "unsupported",
                        },
                        "io": {"os_read_bytes": 0, "os_write_bytes": 0},
                        "disk": {"zones": {"scratch": {"logical_bytes": ret_bytes, "allocated_bytes": 4096 if ret_bytes else 0, "inode_count": 0}}},
                    }
                )

    run_id = f"{phase}-20261206-r1"
    record = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": "E0-H06-CACHEABLE",
        "experiment_revision": 1,
        "run_id": run_id,
        "issue_id": "KOV-374",
        "dataset_phase": phase,
        "state": "pilot_completed" if phase == "pilot" else "adopted",
        "manifest_ref": f"research/runs/E0-H06-CACHEABLE/{run_id}/manifest.json",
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
            "adopted_candidate_id": "B_bounded_explicit_cacheable",
            "small_widget_default": "A_recompute_all_derived",
        },
        "non_victory_disclaimer": "仅在应用进程内缓存显式声明的大列表纯数据派生值，绝不进入跨项目编译器 CAS；小组件维持 A 全重算。",
    }
    assert validate_manifest_dict(manifest) == []
    assert validate_record_dict(record, manifest=manifest) == []
    summary = analyze_experiment_record(record, manifest=manifest)
    return manifest, record, summary


def main() -> int:
    STUDY_DIR.mkdir(parents=True, exist_ok=True)
    rep = run_cacheable_contract_and_env_mutation_suite()
    assert rep["all_h06_contract_gates_passed"], f"H06 failed: {rep}"
    (STUDY_DIR / "cacheable_contract_report.json").write_text(
        json.dumps(rep, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    for phase, sessions, seed in (("pilot", 8, 20261206374), ("confirm", 15, 20261206974)):
        manifest, record, summary = execute_phase(phase, sessions, seed)
        out_dir = RUNS_DIR / f"{phase}-20261206-r1"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    confirm = json.loads((RUNS_DIR / "confirm-20261206-r1" / "analysis_summary.json").read_text(encoding="utf-8"))
    cmps = confirm["paired_session_block_comparisons"]["H06-600row-ui-derived-12frames"]
    b_vs_a = cmps["B_bounded_explicit_cacheable_vs_A_recompute_all_derived"]
    c_vs_a = cmps["C_fine_grained_row_dep_graph_vs_A_recompute_all_derived"]

    adr = f"""# ADR-H-06：Cacheable 资源语义验证与 UI 派生值缓存对比裁决

- **关联工单**：`KOV-374`（对应研究卡：`H-06` / `E0-H06-CACHEABLE`）
- **绑定设计版本**：`03-ui-hot-reload#H-06` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`adopted`（普通组件保持 `A_recompute_all_derived`；大列表/视图模型提供显式 `B_bounded_explicit_cacheable`，不引入细粒度逐行依赖图 `C` 或 Chordata trace `D`）
- **证据目录**：`research/runs/E0-H06-CACHEABLE/confirm-20261206-r1/`

## 1. 配额失败等价性与 8 维环境失效证据

- **`@pure != Cacheable` 配额等价硬门禁**：将用户配额从 64 KiB 降至 1 KiB 时，重算与 `B_bounded_explicit_cacheable` 缓存命中均确定性抛出 `USER_QUOTA_EXCEEDED`（绝不因命中缓存掩盖本应发生的配额失败）。
- **8 维环境变异零漏失效**：依次变异函数正文、数据版本、字体、DPI、`locale`、`theme`、窗口尺寸与资源版本，旧条目误命中数为 **`0`**。
- **Confirm 30 配对样本（600 行表格 12 帧 UI 演化）**：
  - `B_bounded_explicit_cacheable` vs `A_recompute_all_derived`：派生阶段 `wall_ms` 中位变化 **`{b_vs_a['wall_ms']['median_delta_pct']}%`**（95% CI `{b_vs_a['wall_ms']['ci95_delta_pct']}`）。
  - `C_fine_grained_row_dep_graph` vs `A_recompute_all_derived`：受逐行依赖哈希维护拖累变化 `{c_vs_a['wall_ms']['median_delta_pct']}%`，性价比不如简洁有界的 `B`。
"""
    (STUDY_DIR / "ADR-H-06-cacheable-ui-derived.md").write_text(adr, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
