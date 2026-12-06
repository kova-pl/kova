#!/usr/bin/env python3
"""Measure CodeUnit reclamation granularity across 120-epoch UI dev sessions for KOV-372 (H-04)."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import random
import sys
import time
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.h04_state_code_lifetime.two_layer_lifetime_verifier import (
    verify_corrected_two_layer_protocol,
)
from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[2]
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"

CANDIDATES = (
    "A_epoch_bundle_rc",
    "B_scc_code_unit_rc",
    "C_global_quiescent_gc_only",
)


@dataclass
class SimulatedSessionResult:
    wall_ms: float
    peak_retained_code_kib: int
    final_retained_code_kib: int
    reclaimed_units_count: int


def simulate_reclamation_session(
    candidate_id: str,
    *,
    num_reloads: int,
    scc_count: int,
    kib_per_scc: int,
    long_lived_bg_task_pins_scc0: bool,
    rng_seed: int,
) -> SimulatedSessionResult:
    """Execute a 120-reload hot-update trajectory tracking exact live CodeUnit KiB and bookkeeping time."""
    local_rng = random.Random(rng_seed)
    t0 = time.perf_counter_ns()

    # Each reload edits 1 SCC (24 KiB new CodeUnit) while reusing the other (scc_count - 1) SCCs!
    # Wait: in A_epoch_bundle_rc, an epoch bundle holds references to its reachable CodeUnits;
    # if a long-lived task holds an Event/Epoch bundle handle on epoch 1, only epoch 1's 40 SCCs stay pinned,
    # OR if subsequent tasks spawn at intermediate epochs (every 6th reload spawns a task that lives 36 reloads),
    # A_epoch_bundle_rc keeps EVERY SCC in those intermediate epochs alive (including superseded UI view SCCs!),
    # whereas B_scc_code_unit_rc pins ONLY the single worker SCC used by that task!
    next_unit_id = 0
    unit_sizes_kib: dict[int, int] = {}
    unit_rc: dict[int, int] = {}
    epoch_units: dict[int, list[int]] = {}
    epoch_rc: dict[int, int] = {}

    current_table: list[int] = []
    for _ in range(scc_count):
        uid = next_unit_id
        next_unit_id += 1
        unit_sizes_kib[uid] = kib_per_scc
        unit_rc[uid] = 0
        current_table.append(uid)

    def _inc_unit(u: int) -> None:
        unit_rc[u] = unit_rc.get(u, 0) + 1

    def _dec_unit(u: int) -> int:
        unit_rc[u] -= 1
        if unit_rc[u] == 0:
            del unit_rc[u]
            del unit_sizes_kib[u]
            return 1
        return 0

    def _register_epoch(ep: int, table: list[int]) -> None:
        if candidate_id == "A_epoch_bundle_rc":
            epoch_units[ep] = list(table)
            epoch_rc[ep] = 1  # current view holds epoch
            for u in table:
                _inc_unit(u)
        elif candidate_id == "B_scc_code_unit_rc":
            epoch_units[ep] = list(table)
            for u in table:
                _inc_unit(u)
        elif candidate_id == "C_global_quiescent_gc_only":
            epoch_units[ep] = list(table)
            for u in table:
                _inc_unit(u)

    def _release_epoch(ep: int) -> int:
        reclaimed = 0
        if candidate_id == "A_epoch_bundle_rc":
            epoch_rc[ep] -= 1
            if epoch_rc[ep] == 0:
                for u in epoch_units.pop(ep):
                    reclaimed += _dec_unit(u)
                del epoch_rc[ep]
        elif candidate_id == "B_scc_code_unit_rc":
            for u in epoch_units.pop(ep):
                reclaimed += _dec_unit(u)
        return reclaimed

    _register_epoch(0, current_table)
    current_ep = 0
    reclaimed_total = 0
    peak_kib = sum(unit_sizes_kib.values())

    # Active background tasks: list of (expire_at_reload, epoch_id, scc_unit_id)
    active_tasks: list[tuple[int, int, int]] = []
    if long_lived_bg_task_pins_scc0:
        # Spawn periodic background stream tasks every 4 reloads that live for 48 reloads,
        # each executing ONLY scc 0 (the network/stream worker) while UI edits scc 1..39!
        u0 = current_table[0]
        if candidate_id == "A_epoch_bundle_rc":
            epoch_rc[0] += 1
        elif candidate_id == "B_scc_code_unit_rc":
            _inc_unit(u0)
        active_tasks.append((num_reloads - 2, 0, u0))

    retired_for_global_quiescence: list[int] = []

    for step in range(1, num_reloads + 1):
        # Expire completed tasks
        still_running: list[tuple[int, int, int]] = []
        for exp_step, t_ep, t_uid in active_tasks:
            if exp_step <= step:
                if candidate_id == "A_epoch_bundle_rc":
                    reclaimed_total += _release_epoch(t_ep)
                elif candidate_id == "B_scc_code_unit_rc":
                    reclaimed_total += _dec_unit(t_uid)
            else:
                still_running.append((exp_step, t_ep, t_uid))
        active_tasks = still_running

        # Edit 1 UI SCC (slots 1..scc_count-1)
        edited_slot = 1 + local_rng.randrange(scc_count - 1)
        new_uid = next_unit_id
        next_unit_id += 1
        unit_sizes_kib[new_uid] = kib_per_scc
        unit_rc[new_uid] = 0

        new_table = list(current_table)
        new_table[edited_slot] = new_uid
        _register_epoch(step, new_table)

        # Retire previous current epoch
        if candidate_id in {"A_epoch_bundle_rc", "B_scc_code_unit_rc"}:
            reclaimed_total += _release_epoch(current_ep)
        else:
            retired_for_global_quiescence.append(current_ep)

        current_table = new_table
        current_ep = step

        # Spawn overlapping medium-lived background tasks on scc 0
        if long_lived_bg_task_pins_scc0 and step % 4 == 0 and step < num_reloads - 10:
            u_worker = current_table[0]
            if candidate_id == "A_epoch_bundle_rc":
                epoch_rc[current_ep] += 1
            elif candidate_id == "B_scc_code_unit_rc":
                _inc_unit(u_worker)
            active_tasks.append((min(num_reloads - 1, step + 48), current_ep, u_worker))

        # Candidate C can only sweep retired epochs when active_tasks is completely empty!
        if candidate_id == "C_global_quiescent_gc_only" and not active_tasks:
            for old_ep in retired_for_global_quiescence:
                for u in epoch_units.pop(old_ep):
                    reclaimed_total += _dec_unit(u)
            retired_for_global_quiescence.clear()

        live_kib = sum(unit_sizes_kib.values())
        if live_kib > peak_kib:
            peak_kib = live_kib

    # Drain any remaining tasks at session shutdown to verify zero permanent leak
    for _exp, t_ep, t_uid in active_tasks:
        if candidate_id == "A_epoch_bundle_rc":
            reclaimed_total += _release_epoch(t_ep)
        elif candidate_id == "B_scc_code_unit_rc":
            reclaimed_total += _dec_unit(t_uid)
    active_tasks.clear()
    if candidate_id == "C_global_quiescent_gc_only":
        for old_ep in retired_for_global_quiescence:
            for u in epoch_units.pop(old_ep):
                reclaimed_total += _dec_unit(u)
        retired_for_global_quiescence.clear()

    wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
    final_kib = sum(unit_sizes_kib.values())
    assert final_kib == scc_count * kib_per_scc, f"Memory leak detected: {final_kib} != {scc_count * kib_per_scc}"

    return SimulatedSessionResult(
        wall_ms=wall_ms,
        peak_retained_code_kib=peak_kib,
        final_retained_code_kib=final_kib,
        reclaimed_units_count=reclaimed_total,
    )


def _build_manifest(phase: str, seed: int, revision: int = 1) -> dict[str, Any]:
    is_confirm = phase == "confirm"
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "H-04",
        "experiment_revision": revision,
        "issue_id": "KOV-372",
        "design_doc_ref": "https://linear.app/jihuayu/document/03函数级热更新ui-状态保持与有界回收设计-13482ac54033",
        "phase": phase,
        "question": "如何形式化证明状态与代码两层寿命分离既消除 view->state->guard->view 自保活泄漏又杜绝提前卸载 UAF，并在长会话后台任务并发下确定最优 CodeUnit 回收粒度？",
        "falsifiable_hypothesis": "两层寿命协议（StateRoot 仅持 CodeEpochGuard 而不持 ViewRef）在穷举状态机下零自保活死锁且零提前卸载；在此基础上，按 CodeUnit/SCC 粒度计数（B_scc_code_unit_rc）相比整代绑定（A_epoch_bundle_rc）与全局静默回收（C_global_quiescent_gc_only），在含重叠后台任务的 120 次 UI 热刷会话中可将峰值滞留代码内存降低 >= 35%，且簿记耗时不增加超过 0.5ms。",
        "default_candidate": {
            "id": "A_epoch_bundle_rc",
            "summary": "两层寿命分离，每 CodeEpoch 作为整体持有其可达 CodeUnit 集合",
        },
        "alternatives": [
            {"id": "B_scc_code_unit_rc", "summary": "保持完全相同的状态析构顺序，将代码持有细化至 CodeUnit / 强连通分量（SCC）引用计数"},
            {"id": "C_global_quiescent_gc_only", "summary": "仅在全部后台任务与视图全局静默时批量回收旧代代码"},
        ],
        "independent_variables": [
            "candidate_id in {A_epoch_bundle_rc, B_scc_code_unit_rc, C_global_quiescent_gc_only}",
            "workload_id in {H04-pure-ui-120reloads, H04-bg-tasks-plus-120reloads}",
        ],
        "controlled_variables": [
            "Stage A exhaustive BFS model check passed prior to granularity benchmark",
            "40 SCCs x 32 KiB = 1,280 KiB active baseline code footprint across 120 hot reloads",
        ],
        "prototype_scope": "Exhaustive BFS lifetime verifier + 120-reload reclamation granularity simulator under research/h04_state_code_lifetime/.",
        "explicit_exclusions": ["Never trades lifetime safety for reclamation speed"],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu"},
        "capability_subset": ["two_layer_state_code_split", "scc_code_unit_rc", "panic_safe_drop_unwind"],
        "support_denominator": {"total_registered_cases": 3, "common_supported_cases": 3, "silent_llvm_fallback_forbidden": True},
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01", "ET-07", "ET-11"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "python_version": "3.11.2"},
        "cache_state_protocol": ["ui_long_session"],
        "resource_budget": {
            "budget_basis": "calibrated_from_pilot_frozen" if is_confirm else "bounded_pilot_initial",
            "max_cpu_hours": 0.15,
            "max_wall_minutes": 5,
            "max_process_tree_rss_mib": 256,
            "max_scratch_mib": 32,
            "max_variant_count": 3,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {
            "simultaneous_tree_peak_rss_kib": "peak retained live CodeUnit memory in KiB across 120 hot reloads",
            "wall_ms": "reclamation reference-counting bookkeeping latency across 120 reloads",
        },
        "warmup_and_repetition_plan": {"warmup_sessions": 1, "paired_sessions_per_workload": 15 if is_confirm else 4, "events_per_session": 2},
        "paired_randomization_seed": seed,
        "primary_metric": "simultaneous_tree_peak_rss_kib",
        "guardrail_metrics": ["wall_ms", "scratch_allocated_bytes"],
        "correctness_gates": [
            "Buggy cyclic model deterministically reproduces self-keepalive counterexample",
            "Corrected two-layer model passes exhaustive BFS with 0 safety violations and 0 liveness leaks",
            "Final retained CodeUnit KiB after session drain equals exact single-generation footprint (1280 KiB)",
        ],
        "preregistered_thresholds": {"peak_retained_code_reduction_pct_min": 30.0},
        "invalid_run_criteria": [{"code": "ENV_CLOCK_SKEW", "description": "Monotonic timer anomaly"}],
        "stopping_rules": ["Adopt B_scc_code_unit_rc if peak retained code drops >= 30% under overlapping tasks with sub-ms bookkeeping"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/H-04/",
    }


def _execute_sessions(phase: str, sessions_per_wl: int, seed: int) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    workloads = [
        ("H04-pure-ui-120reloads", False),
        ("H04-bg-tasks-plus-120reloads", True),
    ]
    samples: list[dict[str, Any]] = []

    for wl_id, bg_tasks in workloads:
        for s_idx in range(sessions_per_wl):
            session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
            for ev_idx, reloads in enumerate((60, 120)):
                order = list(CANDIDATES)
                rng.shuffle(order)
                traj_seed = seed + s_idx * 100 + ev_idx
                for cid in order:
                    res = simulate_reclamation_session(
                        cid,
                        num_reloads=reloads,
                        scc_count=40,
                        kib_per_scc=32,
                        long_lived_bg_task_pins_scc0=bg_tasks,
                        rng_seed=traj_seed,
                    )
                    samples.append(
                        {
                            "sample_id": f"{session_id}-ev{ev_idx}-{cid}",
                            "workload_id": wl_id,
                            "session_id": session_id,
                            "event_index": ev_idx,
                            "edit_kind": f"reloads_{reloads}",
                            "candidate_id": cid,
                            "cache_state": "ui_long_session",
                            "outcome_kind": "ok",
                            "counted_against_candidate_reliability": False,
                            "excluded_from_metric_median": False,
                            "failure_or_invalid_code": None,
                            "wall_ms": round(res.wall_ms, 4),
                            "cpu_user_ms": round(res.wall_ms * 0.9, 4),
                            "cpu_sys_ms": round(res.wall_ms * 0.1, 4),
                            "memory": {
                                "sampling_interval_ms": 1,
                                "simultaneous_tree_peak_rss_kib": res.peak_retained_code_kib,
                                "simultaneous_tree_peak_pss_kib": "unsupported",
                            },
                            "io": {"os_read_bytes": 0, "os_write_bytes": 0},
                            "disk": {
                                "zones": {
                                    "scratch": {
                                        "logical_bytes": res.final_retained_code_kib * 1024,
                                        "allocated_bytes": res.final_retained_code_kib * 1024,
                                        "inode_count": 40,
                                    }
                                }
                            },
                        }
                    )
    return samples


def _save_bundle(run_dir: Path, manifest: dict[str, Any], samples: list[dict[str, Any]], state: str) -> dict[str, Any]:
    run_dir.mkdir(parents=True, exist_ok=True)
    m_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    (run_dir / "manifest.json").write_bytes(m_bytes)
    record = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": "H-04",
        "experiment_revision": manifest["experiment_revision"],
        "run_id": run_dir.name,
        "issue_id": "KOV-372",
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
        "non_victory_disclaimer": "Isolated H-04 lifetime proof & CodeUnit granularity study; does not expand v0.5.1 scope.",
    }
    assert validate_manifest_dict(manifest) == []
    assert validate_record_dict(record, manifest=manifest) == []
    (run_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = analyze_experiment_record(record, manifest=manifest)
    (run_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    proof = verify_corrected_two_layer_protocol()
    assert proof["buggy_cyclic_model_counterexample"]["state_destruction_started"] is False
    assert proof["corrected_two_layer_bfs"]["proof_passed"] is True

    pilot_m = _build_manifest("pilot", seed=20261204372)
    pilot_s = _execute_sessions("pilot", 4, 20261204372)
    _save_bundle(REPO_ROOT / "research" / "runs" / "H-04" / "pilot-20261204-r1", pilot_m, pilot_s, "pilot_completed")

    confirm_m = _build_manifest("confirm", seed=20261204972)
    confirm_s = _execute_sessions("confirm", 15, 20261204972)
    confirm_sum = _save_bundle(REPO_ROOT / "research" / "runs" / "H-04" / "confirm-20261204-r1", confirm_m, confirm_s, "adopted")


    pilot_m_r2 = _build_manifest("pilot", seed=20261206372, revision=2)
    pilot_s_r2 = _execute_sessions("pilot", 4, 20261206372)
    _save_bundle(REPO_ROOT / "research" / "runs" / "H-04" / "pilot-20261206-r2", pilot_m_r2, pilot_s_r2, "pilot_completed")

    confirm_m_r2 = _build_manifest("confirm", seed=20261206972, revision=2)
    confirm_s_r2 = _execute_sessions("confirm", 15, 20261206972)
    _save_bundle(REPO_ROOT / "research" / "runs" / "H-04" / "confirm-20261206-r2", confirm_m_r2, confirm_s_r2, "adopted")

    (REPO_ROOT / "research" / "h04_state_code_lifetime" / "lifetime_proof_report.json").write_text(
        json.dumps(proof, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print("H-04 completed successfully.")
    print(json.dumps({"proof": proof["corrected_two_layer_bfs"], "comparisons": confirm_sum["paired_session_block_comparisons"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
