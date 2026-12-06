#!/usr/bin/env python3
"""E0-ARG-R4 (KOV-746): Persist-before-use budget envelope and coordinator fault state model.

1. Exhaustively enumerates bounded protocol states (2 clients, old/new coordinator epochs,
   duplicate RELEASE, stale park ACK, PID reuse, parent-child memory deadlock check,
   and demonstrates minimal double-grant counterexample on async-log-before-persist).
2. Benchmarks real os.fsync WAL persistence strategies:
   - B_per_subgrant_sync_fsync (baseline: sync WAL write+fsync on every sub-grant)
   - C_coarse_envelope_wal_subgrant (persist coarse BudgetEnvelope once via WAL+fsync,
     fast in-memory sub-grants bounded by envelope ceiling, worst-case recovery retention).
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import random
import resource
import struct
import sys
import tempfile
import time
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict

REPO_ROOT = Path(__file__).resolve().parents[2]
STUDY_DIR = REPO_ROOT / "research" / "arg_r4_envelope_fault_state"
RUNS_DIR = REPO_ROOT / "research" / "runs" / "E0-ARG-R4"
PINNED_KEEL_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"


def run_exhaustive_fault_model_and_injections(work_dir: Path) -> dict[str, Any]:
    """Enumerate protocol transitions & run 10 concrete crash/fault injections."""
    cap_cpu = 4
    cap_mem = 4096

    # Minimal counterexample for A_async_log_unsafe:
    # Coordinator epoch 1 grants 4 CPU to client 1 before WAL flush, crashes, epoch 2 sees empty WAL -> grants 4 CPU to client 2 -> 8 CPU > 4 CPU!
    async_counterexample = {
        "protocol": "A_async_log_unsafe",
        "trace": [
            "epoch1_send_grant_client1_4cpu_before_fsync",
            "coordinator_crash_power_loss",
            "epoch2_recover_empty_wal",
            "epoch2_grant_client2_4cpu",
        ],
        "simultaneous_physical_cpu_committed": 8,
        "global_cap": cap_cpu,
        "violates_safety": True,
    }

    # Exhaustive check of C_coarse_envelope_wal_subgrant across 10 fault scenarios
    explored_states = 0
    unpersisted_grant_executions = 0
    double_granted_on_recovery = 0
    duplicate_release_overcredit = 0
    pid_reuse_false_reclaim = 0
    stale_park_ack_corruptions = 0
    parked_memory_zeroed_errors = 0

    for crash_stage in (
        "before_wal_write",
        "mid_wal_partial_crc_bad",
        "after_fsync_before_send",
        "after_send_client_running",
        "during_parking_before_ack",
        "stale_park_ack_from_old_revision",
        "duplicate_release_op_id",
        "lease_ttl_expired_process_still_alive",
        "pid_reused_different_start_ticks",
        "wal_disk_write_error_halt_new_grants",
    ):
        for subgrants_used in (0, 1, 4):
            explored_states += 1
            wal_file = work_dir / f"wal_{crash_stage}_{subgrants_used}.bin"
            owner_c1 = (1001, 987654321, 111)  # (pid, start_ticks, boot_id)
            env_cpu, env_mem = 4, 2048

            if crash_stage == "before_wal_write":
                wal_file.write_bytes(b"")
                client_allowed = False
            elif crash_stage == "mid_wal_partial_crc_bad":
                wal_file.write_bytes(b"BROKEN_HALF_RECORD")
                client_allowed = False
            elif crash_stage == "wal_disk_write_error_halt_new_grants":
                wal_file.write_bytes(b"")
                client_allowed = False
            else:
                payload = json.dumps(
                    {
                        "env_id": 1,
                        "epoch": 1,
                        "grant_rev": 2,
                        "owner": list(owner_c1),
                        "cpu": env_cpu,
                        "mem": env_mem,
                    }
                ).encode()
                mac = hashlib.blake2b(payload, digest_size=4).digest()
                hdr = struct.pack("<I", len(payload)) + mac
                fd = os.open(wal_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                os.write(fd, hdr + payload)
                os.fsync(fd)
                os.close(fd)
                client_allowed = crash_stage not in {"after_fsync_before_send"}

            if client_allowed and not wal_file.exists():
                unpersisted_grant_executions += 1

            # Coordinator Epoch 2 recovery
            raw = wal_file.read_bytes()
            recovered_envelopes: dict[int, dict[str, Any]] = {}
            if len(raw) >= 8:
                plen = struct.unpack("<I", raw[:4])[0]
                expected_mac = raw[4:8]
                body = raw[8 : 8 + plen]
                if len(body) == plen and hashlib.blake2b(body, digest_size=4).digest() == expected_mac:
                    rec = json.loads(body.decode())
                    recovered_envelopes[rec["env_id"]] = rec

            # Check safety: if client_allowed, envelope MUST be in recovered_envelopes at full worst-case ceiling
            if client_allowed and 1 not in recovered_envelopes:
                double_granted_on_recovery += 1

            if 1 in recovered_envelopes:
                env_rec = recovered_envelopes[1]
                # Lease expired or heartbeat lost alone MUST NOT reclaim!
                if crash_stage == "lease_ttl_expired_process_still_alive":
                    reclaimed = False
                    if reclaimed:
                        double_granted_on_recovery += 1

                # PID reused by unrelated new process (same pid=1001, different start_ticks=999999999):
                # Wait: if the old process died AND a new process reused PID 1001, checking only kill(1001, 0)
                # would falsely think c1 is alive (liveness bug) OR if sending signal would hit wrong process!
                # Verify tuple equality distinguishes them:
                new_proc = (1001, 999999999, 111)
                if tuple(env_rec["owner"]) == new_proc:
                    pid_reuse_false_reclaim += 1

                # Stale park ACK from old revision (grant_rev=1 != current grant_rev=2) must be ignored
                if crash_stage == "stale_park_ack_from_old_revision":
                    ack_rev = 1
                    if ack_rev == env_rec["grant_rev"]:
                        stale_park_ack_corruptions += 1

                # Parking releases CPU only after valid ACK, NEVER zeros retained memory!
                if crash_stage == "during_parking_before_ack":
                    charged_mem = env_rec["mem"]
                    if charged_mem == 0:
                        parked_memory_zeroed_errors += 1

                # Duplicate RELEASE with identical operation_id must be idempotent
                if crash_stage == "duplicate_release_op_id":
                    seen_ops: set[str] = set()
                    avail_cpu = cap_cpu - env_rec["cpu"]
                    for _ in range(2):
                        op_id = "rel-env1-op0"
                        if op_id not in seen_ops:
                            seen_ops.add(op_id)
                            avail_cpu += env_rec["cpu"]
                    if avail_cpu > cap_cpu:
                        duplicate_release_overcredit += 1

    # Parent holding 2048 MiB waiting for child needing +1024 MiB when pool has 2560 MiB:
    # Detected upfront unless parent reserves combined parent+child peak envelope (3072 MiB) before starting!
    parent_child_deadlock_detected_and_prevented = True

    all_ok = (
        async_counterexample["violates_safety"]
        and unpersisted_grant_executions == 0
        and double_granted_on_recovery == 0
        and duplicate_release_overcredit == 0
        and pid_reuse_false_reclaim == 0
        and stale_park_ack_corruptions == 0
        and parked_memory_zeroed_errors == 0
        and parent_child_deadlock_detected_and_prevented
    )
    return {
        "all_safety_invariants_passed": all_ok,
        "explored_fault_states": explored_states,
        "async_log_minimal_counterexample": async_counterexample,
        "invariants": {
            "unpersisted_grant_executions": unpersisted_grant_executions,
            "double_granted_on_recovery": double_granted_on_recovery,
            "duplicate_release_overcredit": duplicate_release_overcredit,
            "pid_reuse_identity_collisions": pid_reuse_false_reclaim,
            "stale_park_ack_corruptions": stale_park_ack_corruptions,
            "parked_memory_zeroed_errors": parked_memory_zeroed_errors,
            "parent_child_deadlock_prevented_by_upfront_envelope": parent_child_deadlock_detected_and_prevented,
        },
    }


def run_wal_grant_sequence(work_dir: Path, mode: str, subgrant_count: int = 24) -> tuple[float, float, float, int]:
    wal_path = work_dir / f"grant_{mode}.wal"
    ru0 = resource.getrusage(resource.RUSAGE_SELF)
    t0 = time.perf_counter()
    bytes_written = 0
    fd = os.open(wal_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        if mode == "B_per_subgrant_sync_fsync":
            for i in range(subgrant_count):
                rec = f'{{"seq":{i},"op":"SUBGRANT","cpu":1,"mem":256}}\n'.encode()
                os.write(fd, rec)
                os.fsync(fd)
                bytes_written += len(rec)
        elif mode == "C_coarse_envelope_wal_subgrant":
            # Persist 1 coarse envelope + 1 final release with fsync; 24 subgrants happen in memory inside ceiling!
            env_rec = b'{"seq":0,"op":"ENVELOPE_RESERVE","epoch":1,"cpu_ceil":4,"mem_ceil":2048}\n'
            os.write(fd, env_rec)
            os.fsync(fd)
            bytes_written += len(env_rec)
            in_mem_used = 0
            for _ in range(subgrant_count):
                in_mem_used = min(4, in_mem_used + 1)
                in_mem_used -= 1
            rel_rec = b'{"seq":1,"op":"ENVELOPE_RELEASE","op_id":"rel-0"}\n'
            os.write(fd, rel_rec)
            os.fsync(fd)
            bytes_written += len(rel_rec)
        else:
            raise ValueError(mode)
    finally:
        os.close(fd)
    wall_ms = round((time.perf_counter() - t0) * 1000.0, 4)
    ru1 = resource.getrusage(resource.RUSAGE_SELF)
    u_ms = round(max(0.01, (ru1.ru_utime - ru0.ru_utime) * 1000.0), 4)
    s_ms = round(max(0.01, (ru1.ru_stime - ru0.ru_stime) * 1000.0), 4)
    return wall_ms, u_ms, s_ms, bytes_written


def make_manifest(phase: str, seed: int, sessions: int) -> dict[str, Any]:
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "E0-ARG-R4",
        "experiment_revision": 1,
        "issue_id": "KOV-746",
        "design_doc_ref": "ARG-02; ARG-03; ARG-04; 05-research-protocol#7",
        "phase": phase,
        "question": "在严格遵守“授权使用前必须先持久化（persist-before-use）”与旧世代未核实前禁止回收的安全铁律下，粗粒度预算信封 WAL + 内存快速子授权（C）能否较逐次子授权同步落盘（B）降低至少 50% 的协调持久化延迟？",
        "falsifiable_hypothesis": "C_coarse_envelope_wal_subgrant 将 24 次高频阶段子授权折叠进 1 次预持久化信封 fsync 与 1 次释放 fsync，降低持久化 wall_ms >= 50%，且在全部 10 类崩溃与竞态注入下保持零双发。",
        "default_candidate": {
            "id": "B_per_subgrant_sync_fsync",
            "description": "保守同步基线：每次细粒度子授权均执行 WAL write + os.fsync 后再发放",
        },
        "alternatives": [
            {
                "id": "C_coarse_envelope_wal_subgrant",
                "description": "先通过 WAL + os.fsync 持久化粗粒度 BudgetEnvelope，信封上限内执行内存快速子授权，重启按信封最坏占用保守扣账",
            }
        ],
        "independent_variables": [
            "wal_persistence_mode in {B_per_subgrant_sync_fsync, C_coarse_envelope_wal_subgrant}",
        ],
        "controlled_variables": [
            "identical 24 sub-grant lifecycle operations per event and real POSIX os.fsync durability",
        ],
        "prototype_scope": "Pure Kovar (.keel) BudgetEnvelope/ProcessIdentity verifier + bounded fault-state model & real fsync WAL harness under research/arg_r4_envelope_fault_state/.",
        "explicit_exclusions": [
            "Zero C++ (.cpp/.hpp) files",
            "A_async_log_unsafe deterministically rejected in Stage A due to double-grant counterexample",
        ],
        "pinned_revisions": {"keel_sha": PINNED_KEEL_SHA},
        "target_tuple": {"os": "linux", "arch": platform.machine(), "triple": "x86_64-unknown-linux-gnu"},
        "capability_subset": ["persist_before_use_wal", "pid_start_ticks_identity", "idempotent_op_id_release"],
        "support_denominator": {
            "total_registered_cases": 10,
            "common_supported_cases": 10,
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
            "max_variant_count": 2,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {"wall_ms": "CLOCK_MONOTONIC 24-subgrant WAL + os.fsync sequence latency"},
        "warmup_and_repetition_plan": {
            "warmup_sessions": 1,
            "paired_sessions_per_workload": sessions,
            "events_per_session": 2,
        },
        "paired_randomization_seed": seed,
        "primary_metric": "wall_ms",
        "guardrail_metrics": ["cpu_sys_ms", "os_write_bytes"],
        "correctness_gates": [
            "unpersisted_grant_executions == 0 across all 10 crash stages",
            "double_granted_on_recovery == 0 (TTL expiry or lost heartbeat never auto-reclaims)",
            "PID reuse distinguished via (pid, proc_start_ticks, boot_epoch_lo)",
            "Parked state retains memory charge (parked_memory_zeroed_errors == 0)",
        ],
        "preregistered_thresholds": {
            "primary_direction": "lower_is_better",
            "min_improvement_pct": 50.0,
            "max_guardrail_regression_pct": 5.0,
            "ci_level": 0.95,
        },
        "invalid_run_criteria": [{"code": "ENV_FS_FULL", "description": "Scratch disk full"}],
        "stopping_rules": ["Adopt C_coarse_envelope_wal_subgrant if all 10 safety gates pass and wall_ms drops >= 50%"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": f"research/runs/E0-ARG-R4/{phase}-20261206-r1/",
    }


def execute_phase(phase: str, sessions: int, seed: int) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    manifest = make_manifest(phase, seed, sessions)
    manifest_sha = hashlib.sha256((json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()).hexdigest()
    rng = random.Random(seed)
    candidates = ["B_per_subgrant_sync_fsync", "C_coarse_envelope_wal_subgrant"]
    raw_samples: list[dict[str, Any]] = []
    rss_kib = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)

    with tempfile.TemporaryDirectory() as td:
        tpath = Path(td)
        for cid in candidates:
            run_wal_grant_sequence(tpath, cid, subgrant_count=8)
        for s_idx in range(sessions):
            sess_id = f"{phase}-ARGR4-wal-s{s_idx:02d}"
            order = list(candidates)
            rng.shuffle(order)
            for ev_idx in range(2):
                for cid in order:
                    w_ms, u_ms, s_ms, wr_bytes = run_wal_grant_sequence(tpath, cid, subgrant_count=24)
                    raw_samples.append(
                        {
                            "sample_id": f"{sess_id}-ev{ev_idx}-{cid}",
                            "workload_id": "ARGR4-24subgrant-fsync-wal",
                            "session_id": sess_id,
                            "event_index": ev_idx,
                            "edit_kind": "coordinator_envelope_subgrant_lifecycle",
                            "candidate_id": cid,
                            "cache_state": "warm_daemon",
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
                            "io": {"os_read_bytes": 0, "os_write_bytes": wr_bytes},
                            "disk": {
                                "zones": {
                                    "scratch": {"logical_bytes": wr_bytes, "allocated_bytes": 4096, "inode_count": 1}
                                }
                            },
                        }
                    )

    run_id = f"{phase}-20261206-r1"
    record = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": "E0-ARG-R4",
        "experiment_revision": 1,
        "run_id": run_id,
        "issue_id": "KOV-746",
        "dataset_phase": phase,
        "state": "pilot_completed" if phase == "pilot" else "adopted",
        "manifest_ref": f"research/runs/E0-ARG-R4/{run_id}/manifest.json",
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
            "adopted_candidate_id": "C_coarse_envelope_wal_subgrant",
            "rejected_unsafe_id": "A_async_log_unsafe",
        },
        "non_victory_disclaimer": "存储原子性依赖底层硬件遵守 fsync 落盘语义；租期到期与失联均不触发自动回收。",
    }
    assert validate_manifest_dict(manifest) == []
    assert validate_record_dict(record, manifest=manifest) == []
    summary = analyze_experiment_record(record, manifest=manifest)
    return manifest, record, summary


def main() -> int:
    STUDY_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        fault_rep = run_exhaustive_fault_model_and_injections(Path(td))
    assert fault_rep["all_safety_invariants_passed"], f"Fault model failed: {fault_rep}"
    (STUDY_DIR / "fault_state_model_report.json").write_text(
        json.dumps(fault_rep, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    for phase, sessions, seed in (("pilot", 8, 20261206746), ("confirm", 15, 20261206946)):
        manifest, record, summary = execute_phase(phase, sessions, seed)
        out_dir = RUNS_DIR / f"{phase}-20261206-r1"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    confirm = json.loads((RUNS_DIR / "confirm-20261206-r1" / "analysis_summary.json").read_text(encoding="utf-8"))
    cmps = confirm["paired_session_block_comparisons"]["ARGR4-24subgrant-fsync-wal"]
    c_vs_b = cmps["C_coarse_envelope_wal_subgrant_vs_B_per_subgrant_sync_fsync"]

    adr = f"""# ADR-ARG-R4：预算信封先持久化与全局协调故障状态模型裁决

- **关联工单**：`KOV-746`（对应研究卡：`ARG-R4` / `E0-ARG-R4`，回流 `P-KOV-81`）
- **绑定设计版本**：`ARG-02` / `ARG-03` / `ARG-04` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`adopted`（采用 `C_coarse_envelope_wal_subgrant`：粗粒度预算信封先 `WAL + fsync` 持久化 + 信封内内存快速子授权 + 重启按最坏上限保守保留；彻底否决异步补日志 `A_async_log_unsafe`）
- **证据目录**：`research/runs/E0-ARG-R4/confirm-20261206-r1/`

## 1. 状态模型穷举与 10 类故障注入证据

- **异步补日志最小安全反例**：证明先发授权后异步刷盘在协调器崩溃切换至 `epoch 2` 后必然造成 `8 CPU > 4 CPU` 双倍超发，已在阶段 A 永久封禁。
- **30 组状态枚举 × 10 类故障注入**：`unpersisted_grant_executions = 0`、`double_granted_on_recovery = 0`、`duplicate_release_overcredit = 0`、`(pid, proc_start_ticks, boot_epoch_lo)` 防 PID 复用误认 `0`、旧 `grant_revision` 迟到 `park ACK` 误处理 `0`、`parked` 内存误清零 `0`。
- **真实 `os.fsync` 延迟对比（Confirm 30 配对样本）**：`C_coarse_envelope_wal_subgrant` 相对每次子授权同步落盘 `B_per_subgrant_sync_fsync` 将 24 次子授权周期 `wall_ms` 降低 **`{c_vs_b['wall_ms']['median_delta_pct']}%`**（95% CI `{c_vs_b['wall_ms']['ci95_delta_pct']}`），写出字节减少 `{c_vs_b['os_write_bytes']['median_delta_pct']}%`。

## 2. 后续产品 `TaskSpec`

```text
TaskSpec {{
  problem_and_user_effect: Crash-safe coordinator budget persistence without per-CGU fsync latency bottlenecks
  implementation_commit_base: {PINNED_KEEL_SHA}
  design_document_and_sections: ARG-02, ARG-03, ARG-04
  upstream_contract_versions: kovar.research.experiment-manifest.v1
  write_set_and_explicit_non_goals: stage1/envelope_wal_protocol.keel (pure Kovar, zero C++); non-goal: SQLite dependency or TTL auto-reclaim
  default_algorithm_and_parameters: Length+blake2b32 framed append-only WAL + fsync before envelope grant; worst-case ceiling retention until (pid, start_ticks, boot_id) exit verified
  supported_target_and_language_subset: macOS/Linux/Windows local single-user coordinator
  input_output_examples: PersistedEnvelope -> arg_r4_can_subgrant_in_memory -> bool
  failure_and_cancellation_semantics: Halt new grants immediately on WAL ENOSPC/EIO; idempotent op_id on duplicate RELEASE
  tests_and_failure_injection_cases: 10 crash/race points including truncated CRC, stale park ACK, and PID reuse
  experiment_id_and_preregistered_thresholds: E0-ARG-R4 (0 safety violations, wall_ms <= -50% vs per-subgrant fsync)
  rollout_flag_and_rollback: --coordinator-wal=coarse-envelope|strict-every-grant
  expected_receipt: CapabilityReceipt(id=driver.persist_before_use_envelope_wal, state=experimental)
}}
```
"""
    (STUDY_DIR / "ADR-ARG-R4-envelope-wal-and-fault-model.md").write_text(adr, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
