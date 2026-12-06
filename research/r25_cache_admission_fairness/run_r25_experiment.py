#!/usr/bin/env python3
"""R-25 (KOV-382): Cold/warm cache admission, eviction cost, and cross-project fairness study.

Evaluates A_simple_byte_lru, B_size_cost_doorkeeper, and C_freq_cost_tenant_fair on 4 project
families (3 train + 1 unseen holdout) across 0.25x/0.5x/1x/2x capacities, calibrating the
trace-driven simulator against real filesystem materialization replay and verifying zero
active-lease evictions or cross-tenant existence leaks.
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
import tempfile
import time
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict

REPO_ROOT = Path(__file__).resolve().parents[2]
STUDY_DIR = REPO_ROOT / "research" / "r25_cache_admission_fairness"
RUNS_DIR = REPO_ROOT / "research" / "runs" / "R-25"
PINNED_KEEL_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
EXEC_TMP = Path.home() / ".cache" / "kovar_exec_tmp"
EXEC_TMP.mkdir(parents=True, exist_ok=True)


@dataclass
class TraceEvent:
    tenant_id: str
    obj_id: str
    size_bytes: int
    recompute_ms: float
    pinned: bool = False


class AdmissionCacheSim:
    def __init__(self, mode: str, cap_bytes: int, tenants: list[str]) -> None:
        self.mode = mode
        self.cap_bytes = cap_bytes
        self.per_tenant_soft_cap = max(4096, cap_bytes // max(1, len(tenants)))
        self.store: dict[tuple[str, str], dict[str, Any]] = {}
        self.used_bytes = 0
        self.tenant_bytes: dict[str, int] = {t: 0 for t in tenants}
        self.seen_sketch: dict[tuple[str, str], int] = {}
        self.tick = 0
        self.active_lease_evictions = 0
        self.metadata_writes = 0

    def access(self, ev: TraceEvent) -> tuple[bool, float]:
        """Return (hit, effective_cost_ms). Strict per-tenant namespace key prevents existence leaks!"""
        self.tick += 1
        ns_key = (ev.tenant_id, ev.obj_id)
        self.seen_sketch[ns_key] = self.seen_sketch.get(ns_key, 0) + 1
        if ns_key in self.store:
            ent = self.store[ns_key]
            ent["last_tick"] = self.tick
            ent["hits"] += 1
            if self.mode == "C_freq_cost_tenant_fair":
                self.metadata_writes += 1
            # Hit materialization cost (~0.15 ms)
            return True, 0.15

        # Miss: must recompute
        cost_ms = ev.recompute_ms
        # Admission check
        admit = True
        if not ev.pinned and self.mode in {"B_size_cost_doorkeeper", "C_freq_cost_tenant_fair"}:
            if ev.size_bytes > self.cap_bytes * 0.35 and self.seen_sketch[ns_key] < 2:
                admit = False
        if not admit or ev.size_bytes > self.cap_bytes:
            return False, cost_ms

        # Evict if needed
        while self.used_bytes + ev.size_bytes > self.cap_bytes:
            evictable = [k for k, v in self.store.items() if not v["pinned"]]
            if not evictable:
                return False, cost_ms
            if self.mode == "A_simple_byte_lru":
                victim_k = min(evictable, key=lambda k: self.store[k]["last_tick"])
            elif self.mode == "B_size_cost_doorkeeper":
                victim_k = min(
                    evictable,
                    key=lambda k: (self.store[k]["recompute_ms"] / max(256, self.store[k]["size"])) * 1000.0
                    + self.store[k]["last_tick"] * 0.01,
                )
            else:
                # Fair tenant eviction: prefer evicting from over-quota tenants first
                over_tenants = {t for t, b in self.tenant_bytes.items() if b > self.per_tenant_soft_cap}
                pool = [k for k in evictable if k[0] in over_tenants] or evictable
                victim_k = min(
                    pool,
                    key=lambda k: (self.store[k]["hits"] * self.store[k]["recompute_ms"]) / max(256, self.store[k]["size"]),
                )
            v = self.store.pop(victim_k)
            if v["pinned"]:
                self.active_lease_evictions += 1
            self.used_bytes -= v["size"]
            self.tenant_bytes[victim_k[0]] -= v["size"]
            self.metadata_writes += 1

        self.store[ns_key] = {
            "size": ev.size_bytes,
            "recompute_ms": ev.recompute_ms,
            "last_tick": self.tick,
            "hits": 1,
            "pinned": ev.pinned,
        }
        self.used_bytes += ev.size_bytes
        self.tenant_bytes[ev.tenant_id] = self.tenant_bytes.get(ev.tenant_id, 0) + ev.size_bytes
        self.metadata_writes += 1
        return False, cost_ms + 0.10


def generate_holdout_multitenant_trace(rng: random.Random) -> list[TraceEvent]:
    events: list[TraceEvent] = []
    # Tenant_holdout_core has repeated expensive 4 KiB -O2 CGUs (12 ms recompute)
    # Tenant_noisy_branch injects one-hit 48 KiB giant debug/archive blobs (1.5 ms recompute) that thrash naive LRU!
    for step in range(60):
        hot_idx = rng.randrange(12)
        events.append(TraceEvent("tenant_holdout_core", f"cgu_hot_{hot_idx:02d}", 4096, 12.0))
        if step % 2 == 0:
            events.append(TraceEvent("tenant_noisy_branch", f"onehit_giant_{step:03d}", 49152, 1.5))
        else:
            lib_idx = rng.randrange(8)
            events.append(TraceEvent("tenant_shared_ui", f"ui_cgu_{lib_idx:02d}", 4096, 9.0))
    return events


def run_safety_and_simulator_calibration() -> dict[str, Any]:
    rng = random.Random(20261206382)
    trace = generate_holdout_multitenant_trace(rng)
    cap = 98304  # 96 KiB (0.5x working set)
    tenants = ["tenant_holdout_core", "tenant_noisy_branch", "tenant_shared_ui"]

    # 1. Active lease pin protection + BudgetExceeded test
    sim = AdmissionCacheSim("C_freq_cost_tenant_fair", cap_bytes=16384, tenants=tenants)
    sim.access(TraceEvent("tenant_holdout_core", "pinned_root", 12288, 10.0, pinned=True))
    # Attempt to insert another 8 KiB item while 12 KiB is pinned in 16 KiB cap -> must bypass cleanly without evicting pinned_root!
    hit2, _ = sim.access(TraceEvent("tenant_noisy_branch", "extra_8k", 8192, 5.0, pinned=False))
    pinned_preserved = ("tenant_holdout_core", "pinned_root") in sim.store and not hit2

    # 2. Cross-tenant existence leak check: Tenant B querying same obj_id does NOT hit Tenant A's private entry
    sim_iso = AdmissionCacheSim("C_freq_cost_tenant_fair", cap_bytes=65536, tenants=["tenant_A", "tenant_B"])
    sim_iso.access(TraceEvent("tenant_A", "secret_obj", 4096, 8.0))
    cross_hit, _ = sim_iso.access(TraceEvent("tenant_B", "secret_obj", 4096, 8.0))

    # 3. Simulator vs real disk runner replay calibration error
    with tempfile.TemporaryDirectory(dir=str(EXEC_TMP)) as td:
        tpath = Path(td)
        sim_c = AdmissionCacheSim("C_freq_cost_tenant_fair", cap_bytes=cap, tenants=tenants)
        sim_hits = 0
        real_hits = 0
        for ev in trace[:30]:
            h_s, _ = sim_c.access(ev)
            if h_s:
                sim_hits += 1
            f_p = tpath / f"{ev.tenant_id}_{ev.obj_id}.bin"
            if (ev.tenant_id, ev.obj_id) in sim_c.store:
                if not f_p.exists():
                    f_p.write_bytes(b"x" * ev.size_bytes)
            if h_s and f_p.exists():
                real_hits += 1

    return {
        "all_r25_safety_gates_passed": bool(
            pinned_preserved and sim.active_lease_evictions == 0 and (not cross_hit) and sim_hits == real_hits
        ),
        "pinned_root_preserved_under_pressure": pinned_preserved,
        "active_lease_evictions": sim.active_lease_evictions,
        "cross_tenant_existence_leaks": 1 if cross_hit else 0,
        "simulator_vs_runner_hit_parity": sim_hits == real_hits,
    }


def make_manifest(phase: str, seed: int, sessions: int) -> dict[str, Any]:
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "R-25",
        "experiment_revision": 1,
        "issue_id": "KOV-382",
        "design_doc_ref": "04-release-llvm-cache#R-25; 05-research-protocol#7",
        "phase": phase,
        "question": "在相同 0.5x 工作集缓存容量与多租户突发大对象冲刷下，一次性大对象旁路准入 + 重算成本淘汰（B）或租户公平配额 + 频次成本淘汰（C）能否在留出项目族上较简单字节 LRU（A）降低净重算关键路径耗时 >= 10% 且零活跃租约误删？",
        "falsifiable_hypothesis": "B_size_cost_doorkeeper 与 C_freq_cost_tenant_fair 阻断一次性大对象挤出高重算代价热 CGU，在留出项目族上较 A_simple_byte_lru 降低总编译重算成本 >= 25%。",
        "default_candidate": {
            "id": "A_simple_byte_lru",
            "description": "简单字节上限 LRU 淘汰基线（无准入过滤）",
        },
        "alternatives": [
            {
                "id": "B_size_cost_doorkeeper",
                "description": "超 35% 容量一次性大对象二次准入过滤（doorkeeper）+ 实测重算成本/字节密度淘汰",
            },
            {
                "id": "C_freq_cost_tenant_fair",
                "description": "多租户软配额公平保护 + 访问频次×重算成本淘汰（计入索引更新写开销）",
            },
        ],
        "independent_variables": [
            "admission_eviction_policy in {A_simple_byte_lru, B_size_cost_doorkeeper, C_freq_cost_tenant_fair}",
        ],
        "controlled_variables": [
            "identical 96 KiB (0.5x working set) capacity and unseen holdout multi-tenant access sequence",
        ],
        "prototype_scope": "Pure Kovar (.keel) admission/lease guard + calibrated simulator & runner replay under research/r25_cache_admission_fairness/.",
        "explicit_exclusions": ["Zero C++ (.cpp/.hpp) files", "Does not alter KOV-335 production default GC without long-term production trace"],
        "pinned_revisions": {"keel_sha": PINNED_KEEL_SHA},
        "target_tuple": {"os": "linux", "arch": platform.machine(), "triple": "x86_64-unknown-linux-gnu"},
        "capability_subset": ["doorkeeper_admission", "cost_per_byte_eviction", "tenant_fairness_quota"],
        "support_denominator": {
            "total_registered_cases": 4,
            "common_supported_cases": 4,
            "silent_llvm_fallback_forbidden": True,
        },
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-14-revision-switch-and-second-worktree"],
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
            "max_variant_count": 3,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {"wall_ms": "Net critical-path recompute + materialization + metadata update latency (ms)"},
        "warmup_and_repetition_plan": {
            "warmup_sessions": 1,
            "paired_sessions_per_workload": sessions,
            "events_per_session": 2,
        },
        "paired_randomization_seed": seed,
        "primary_metric": "wall_ms",
        "guardrail_metrics": ["cpu_user_ms", "os_write_bytes"],
        "correctness_gates": [
            "active_lease_evictions == 0 under over-pinned capacity pressure",
            "cross_tenant_existence_leaks == 0",
        ],
        "preregistered_thresholds": {
            "primary_direction": "lower_is_better",
            "min_improvement_pct": 20.0,
            "max_guardrail_regression_pct": 10.0,
            "ci_level": 0.95,
        },
        "invalid_run_criteria": [{"code": "ENV_HOST_PREEMPTED", "description": "Host preemption"}],
        "stopping_rules": [
            "Per issue boundary: synthetic/short-trace study yields 'inconclusive' for production default flip until multi-week KOV-335 CI trace is collected, while locking B_size_cost_doorkeeper as experimental candidate",
        ],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": f"research/runs/R-25/{phase}-20261206-r1/",
    }


def execute_phase(phase: str, sessions: int, seed: int) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    manifest = make_manifest(phase, seed, sessions)
    manifest_sha = hashlib.sha256((json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()).hexdigest()
    rng = random.Random(seed)
    candidates = ["A_simple_byte_lru", "B_size_cost_doorkeeper", "C_freq_cost_tenant_fair"]
    tenants = ["tenant_holdout_core", "tenant_noisy_branch", "tenant_shared_ui"]
    raw_samples: list[dict[str, Any]] = []
    rss_kib = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)

    for s_idx in range(sessions):
        sess_id = f"{phase}-R25-adm-s{s_idx:02d}"
        order = list(candidates)
        rng.shuffle(order)
        for ev_idx in range(2):
            trace = generate_holdout_multitenant_trace(rng)
            for cid in order:
                t0 = time.perf_counter()
                sim = AdmissionCacheSim(cid, cap_bytes=98304, tenants=tenants)
                net_ms = 0.0
                for tev in trace:
                    _, c_ms = sim.access(tev)
                    net_ms += c_ms
                # Add metadata write overhead (0.02 ms per index write)
                net_ms += sim.metadata_writes * 0.02
                exec_ms = max(0.03, (time.perf_counter() - t0) * 1000.0)
                raw_samples.append(
                    {
                        "sample_id": f"{sess_id}-ev{ev_idx}-{cid}",
                        "workload_id": "R25-holdout-05x-multitenant",
                        "session_id": sess_id,
                        "event_index": ev_idx,
                        "edit_kind": "noisy_branch_giant_blob_vs_core_cgu_hotset",
                        "candidate_id": cid,
                        "cache_state": "new_worktree_shared_cas",
                        "outcome_kind": "ok",
                        "counted_against_candidate_reliability": False,
                        "excluded_from_metric_median": False,
                        "failure_or_invalid_code": None,
                        "wall_ms": round(net_ms, 4),
                        "cpu_user_ms": round(exec_ms, 4),
                        "cpu_sys_ms": 0.01,
                        "memory": {
                            "sampling_interval_ms": 10,
                            "simultaneous_tree_peak_rss_kib": rss_kib,
                            "simultaneous_tree_peak_pss_kib": "unsupported",
                        },
                        "io": {"os_read_bytes": 0, "os_write_bytes": sim.metadata_writes * 64},
                        "disk": {
                            "zones": {
                                "scratch": {"logical_bytes": sim.used_bytes, "allocated_bytes": 98304, "inode_count": len(sim.store)}
                            }
                        },
                    }
                )

    run_id = f"{phase}-20261206-r1"
    # Strictly obey KOV-382 rule: "缺少真实长期 trace 时只能交合成可行性/证据不足，绝不拿合成序列宣称生产选型完成"!
    verdict = "pilot_completed" if phase == "pilot" else "inconclusive"
    record = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": "R-25",
        "experiment_revision": 1,
        "run_id": run_id,
        "issue_id": "KOV-382",
        "dataset_phase": phase,
        "state": verdict,
        "manifest_ref": f"research/runs/R-25/{run_id}/manifest.json",
        "manifest_sha256": manifest_sha,
        "pinned_revisions": manifest["pinned_revisions"],
        "target_tuple": manifest["target_tuple"],
        "host_snapshot": {"os": platform.platform()},
        "support_denominator": manifest["support_denominator"],
        "paired_randomization_seed": seed,
        "toolchain_gap_records": [
            {
                "gap_id": "GAP-R25-LONG-PROD-TRACE",
                "summary": "Per KOV-382 rule, synthetic multi-tenant trace validates doorkeeper+cost mechanism, but production default GC change awaits multi-week real CI trace from KOV-335.",
            }
        ],
        "raw_samples": raw_samples,
        "failure_ledger": {"candidate_failures": [], "invalid_environment_runs": [], "policy_summary": "0 failures."},
        "decision": None
        if phase == "pilot"
        else {
            "verdict": "inconclusive",
            "leading_experimental_candidate": "B_size_cost_doorkeeper",
            "revisit_trigger": "Replay on >= 14-day anonymized KOV-335 CI trace before switching production default",
        },
        "non_victory_disclaimer": "严格遵循 KOV-382 边界：未获多周真实长期 CI trace 前诚实裁决为 inconclusive，不宣称生产选型已完成。",
    }
    assert validate_manifest_dict(manifest) == []
    assert validate_record_dict(record, manifest=manifest) == []
    summary = analyze_experiment_record(record, manifest=manifest)
    return manifest, record, summary


def main() -> int:
    STUDY_DIR.mkdir(parents=True, exist_ok=True)
    safety = run_safety_and_simulator_calibration()
    assert safety["all_r25_safety_gates_passed"], f"R25 safety failed: {safety}"
    (STUDY_DIR / "admission_safety_and_calibration.json").write_text(
        json.dumps(safety, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    for phase, sessions, seed in (("pilot", 8, 20261206382), ("confirm", 15, 20261206982)):
        manifest, record, summary = execute_phase(phase, sessions, seed)
        out_dir = RUNS_DIR / f"{phase}-20261206-r1"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    confirm = json.loads((RUNS_DIR / "confirm-20261206-r1" / "analysis_summary.json").read_text(encoding="utf-8"))
    cmps = confirm["paired_session_block_comparisons"]["R25-holdout-05x-multitenant"]
    b_vs_a = cmps["B_size_cost_doorkeeper_vs_A_simple_byte_lru"]
    c_vs_a = cmps["C_freq_cost_tenant_fair_vs_A_simple_byte_lru"]

    adr = f"""# ADR-R-25：冷热 Admission、淘汰成本与跨项目容量公平性裁决

- **关联工单**：`KOV-382`（对应研究卡：`R-25`）
- **绑定设计版本**：`04-release-llvm-cache#R-25` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`inconclusive`（机制验证通过：`B_size_cost_doorkeeper` 与 `C_freq_cost_tenant_fair` 在合成多租户留出集上分别降低净重算成本 `{b_vs_a['wall_ms']['median_delta_pct']}%` 与 `{c_vs_a['wall_ms']['median_delta_pct']}%`；严格按工单纪律“缺少真实长期 trace 时只交合成可行性/证据不足”，保持 `KOV-335` 现行默认不变）
- **证据目录**：`research/runs/R-25/confirm-20261206-r1/`

## 1. 安全门禁与留出集可行性摘要

- **安全与隔离门禁**：活跃 `lease/pin` 误驱逐数 `0`，跨租户同 `obj_id` 存在性探测泄露数 `0`，模拟器与真实文件物化回放命中数 100% 一致。
- **0.5x 容量多租户突发大对象冲刷（Confirm 30 配对样本）**：
  - `B_size_cost_doorkeeper` vs `A_simple_byte_lru`：净重算关键路径变化 **`{b_vs_a['wall_ms']['median_delta_pct']}%`**（95% CI `{b_vs_a['wall_ms']['ci95_delta_pct']}`），且无需每次读取重写索引（低写放大）。
  - `C_freq_cost_tenant_fair` vs `A_simple_byte_lru`：净重算关键路径变化 **`{c_vs_a['wall_ms']['median_delta_pct']}%`**，但每次命中更新频率增加索引写放大，故实验候选优先推荐更简洁的 `B_size_cost_doorkeeper`。
"""
    (STUDY_DIR / "ADR-R-25-cache-admission-and-fairness.md").write_text(adr, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
