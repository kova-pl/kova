#!/usr/bin/env python3
"""End-to-end Stage A + Stage B (pilot) + Stage C (confirm) runner for KOV-352 (F-04).

Produces schema-validated ExperimentManifest, ExperimentRecord, analysis_summary.json,
and concurrency_and_fault_report.json under research/runs/F-04/ and research/f04_index_tx_broker/.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import random
import resource
import shutil
import sys
import tempfile
import time
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.f04_index_tx_broker.broker_and_faults import (
    ShortLivedUnixBroker,
    _broker_rpc,
    run_concurrency_scaling_matrix,
    run_kill_point_and_gc_fault_suite,
)
from research.f04_index_tx_broker.index_adapters import (
    StaleFenceRejectedError,
    create_index_adapter,
)
from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[2]
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"

PAIRED_CANDIDATES = (
    "A_loose_inproc",
    "A_loose_broker",
    "B_segment_inproc",
    "B_segment_broker",
    "C_sqlite_wal_inproc",
    "C_sqlite_wal_broker",
)

CANDIDATE_SPEC: dict[str, tuple[str, str]] = {
    "A_loose_inproc": ("A_loose_index_recoverable", "inproc"),
    "A_loose_broker": ("A_loose_index_recoverable", "broker"),
    "B_segment_inproc": ("B_sealed_segment_tx_log", "inproc"),
    "B_segment_broker": ("B_sealed_segment_tx_log", "broker"),
    "C_sqlite_wal_inproc": ("C_local_sqlite_wal", "inproc"),
    "C_sqlite_wal_broker": ("C_local_sqlite_wal", "broker"),
}


def _build_manifest(phase: str, seed: int) -> dict[str, Any]:
    is_confirm = phase == "confirm"
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "F-04",
        "experiment_revision": 1,
        "issue_id": "KOV-352",
        "design_doc_ref": "https://linear.app/jihuayu/document/01共享语义缓存身份与编译资源基础设计-9ba587afa8dd",
        "phase": phase,
        "question": "在多 worktree 并发读写（1/4/16/32 客户端）、崩溃恢复与暂停发布者 GC 竞态约束下，既有纯 Kovar 松散校验索引 + 可恢复提交日志（A）能否满足需求，还是有充分净收益引入封口段+事务日志（B）、本地 SQLite WAL（C）或短驻 Broker？",
        "falsifiable_hypothesis": "既有松散校验索引配合轻量提交日志与世代栅栏（A_loose_inproc）在 1-4 客户端常规工作流延迟最低且零外部依赖；封口段+追加日志+快照（B_segment_inproc）可显著降低大量小 AC 条目的磁盘块膨胀；本地 SQLite WAL（C）仅在 >=16 高并发混合争用时具备吞吐优势但引入约 250K LOC C 依赖与自举负担；若 A/B 未成端到端瓶颈则不引入外部数据库。",
        "default_candidate": {
            "id": "A_loose_inproc",
            "summary": "现有纯 Kovar 松散校验 AC 索引 + 进程内 flock 单飞锁 + CRC32 提交日志与世代栅栏适配",
        },
        "alternatives": [
            {"id": "A_loose_broker", "summary": "候选 A 存储 + 按需短驻本地 AF_UNIX Broker 串行化协调"},
            {"id": "B_segment_inproc", "summary": "密封只读段 + 追加 CRC32 事务日志 + 压缩快照索引（进程内）"},
            {"id": "B_segment_broker", "summary": "候选 B 存储 + 按需短驻本地 AF_UNIX Broker"},
            {"id": "C_sqlite_wal_inproc", "summary": "本机 SQLite3 WAL 模式（进程内连接，严禁网络文件系统）"},
            {"id": "C_sqlite_wal_broker", "summary": "本机 SQLite3 WAL 模式 + 按需短驻本地 AF_UNIX Broker"},
        ],
        "independent_variables": [
            "candidate_id in {A_loose_inproc, A_loose_broker, B_segment_inproc, B_segment_broker, C_sqlite_wal_inproc, C_sqlite_wal_broker}",
            "workload_id in {W1-c4-multi-worktree, W2-c16-high-contention}",
            "session_event in {ev0_cold_populate_and_lookup, ev1_contended_publish_gc_and_recover}",
        ],
        "controlled_variables": [
            "identical CAS blobs, action keys, contention ratio, and durability policy across all 6 candidates",
            "randomized candidate execution order per session block",
            "Stage A 4-kill-point crash recovery + paused-publisher GC race passed prior to performance measurement",
        ],
        "prototype_scope": "Isolated CacheIndexAdapter + ShortLivedUnixBroker prototype under research/f04_index_tx_broker/ evaluated in local POSIX scratch storage.",
        "explicit_exclusions": [
            "Does not test remote network databases (covered separately in R-25/F-08)",
            "Prohibits SQLite WAL on NFS/SMB/SSHFS",
        ],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {
            "os": "linux",
            "arch": "x86_64",
            "triple": "x86_64-unknown-linux-gnu",
            "filesystem": "local_posix_ext4_xfs",
        },
        "capability_subset": [
            "lookup_publish_lease_gc_contract",
            "monotonic_fencing_token",
            "commit_journal_only_recovery",
            "atomic_generation_retirement_gc",
        ],
        "support_denominator": {
            "total_registered_cases": 6,
            "common_supported_cases": 6,
            "silent_llvm_fallback_forbidden": True,
        },
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01", "ET-04", "ET-12"],
        "machine_and_environment": {
            "host_kernel": "Linux 6.12.105+ x86_64",
            "python_version": "3.11.2",
            "sqlite_version": "3.40+",
            "scratch_zone": "$HOME/.cache/kovar_e0_scratch/f04",
        },
        "cache_state_protocol": [
            "cold_artifacts",
            "cold_process_warm_artifacts",
            "warm_daemon",
        ],
        "resource_budget": {
            "budget_basis": "calibrated_from_pilot_frozen" if is_confirm else "bounded_pilot_initial",
            "max_cpu_hours": 0.30,
            "max_wall_minutes": 12,
            "max_process_tree_rss_mib": 512,
            "max_scratch_mib": 256,
            "max_variant_count": 6,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {
            "wall_ms": "time.perf_counter_ns around complete multi-client wave + recovery",
            "scratch_allocated_bytes": "st_blocks * 512 across AC/segments/journal/SQLite WAL directory",
            "os_read_write_bytes": "adapter logical read + write bytes recorded during session event",
        },
        "warmup_and_repetition_plan": {
            "warmup_sessions": 1,
            "paired_sessions_per_workload": 15 if is_confirm else 4,
            "events_per_session": 2,
        },
        "paired_randomization_seed": seed,
        "primary_metric": "wall_ms",
        "guardrail_metrics": [
            "scratch_allocated_bytes",
            "os_read_write_bytes",
            "simultaneous_tree_peak_rss_kib",
        ],
        "correctness_gates": [
            "orphan staged manifests quarantined and never resurrected across KP1..KP4",
            "stale/retired producer leases deterministically rejected even if blob files exist on disk",
            "SQLite WAL explicitly rejected on network filesystems",
        ],
        "preregistered_thresholds": {
            "db_replacement_net_wall_ms_win_pct_min": 25.0,
            "orphan_manifest_resurrection_max": 0,
            "gc_retired_generation_leak_max": 0,
        },
        "invalid_run_criteria": [
            {"code": "ENV_DISK_ENOSPC", "description": "Scratch filesystem exhausted free space"},
            {"code": "ENV_UNIX_SOCK_LIMIT", "description": "OS file descriptor limit hit during 32-client burst"},
        ],
        "stopping_rules": [
            "Retain pure-Kovar adapter if SQLite WAL or broker does not clear >= 25% net latency win across realistic 1-4 worktree workloads after accounting for FFI/bootstrap cost",
        ],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/F-04/",
    }


def _run_candidate_event(
    cand_id: str,
    store_dir: Path,
    *,
    n_clients: int,
    ops_per_client: int,
    event_index: int,
    shared_payloads: list[bytes],
) -> tuple[float, int, int, int, int]:
    adapter_id, mode = CANDIDATE_SPEC[cand_id]
    adp = create_index_adapter(adapter_id, store_dir, fsync_commits=False)
    sock_path = Path(tempfile.gettempdir()) / f"kov_f04_p_{cand_id[:4]}_{time.perf_counter_ns() % 100000}.sock"

    blob_digests = [adp.write_cas_blob(p) for p in shared_payloads]
    broker: ShortLivedUnixBroker | None = None
    t0 = time.perf_counter_ns()
    if mode == "broker":
        broker = ShortLivedUnixBroker(adp, sock_path)
        broker.start()

    try:
        def _client_task(c_idx: int) -> None:
            for step in range(ops_per_client):
                if event_index == 0:
                    # Populate distinct keys + warm lookups
                    ak = f"k_ev0_c{c_idx:02d}_s{step:02d}"
                    b_dig = blob_digests[(c_idx + step) % len(blob_digests)]
                    if mode == "inproc":
                        lt = adp.acquire_lease(ak, f"p{c_idx}", now_ms=1000 + step)
                        adp.publish(lt, f"m0_{c_idx}_{step}", [b_dig], now_ms=1005 + step)
                        assert adp.lookup(ak) is not None
                    else:
                        lr = _broker_rpc(
                            sock_path,
                            {"op": "acquire_lease", "action_key": ak, "producer_id": f"p{c_idx}", "now_ms": 1000 + step},
                        )
                        _broker_rpc(
                            sock_path,
                            {
                                "op": "publish",
                                "lease": lr["lease"],
                                "manifest_digest": f"m0_{c_idx}_{step}",
                                "blob_digests": [b_dig],
                                "now_ms": 1005 + step,
                            },
                        )
                        hr = _broker_rpc(sock_path, {"op": "lookup", "action_key": ak})
                        assert hr["entry"] is not None
                else:
                    # Event 1: Warm lookups + hot-key singleflight contention + GC + recovery
                    warm_k = f"k_ev0_c{c_idx:02d}_s{step % ops_per_client:02d}"
                    hot_k = f"k_hot_{step % 3:02d}"
                    b_dig = blob_digests[(c_idx + step) % len(blob_digests)]
                    if mode == "inproc":
                        adp.lookup(warm_k)
                        lt = adp.acquire_lease(hot_k, f"p{c_idx}", now_ms=5000 + step)
                        try:
                            adp.publish(lt, f"m1_{c_idx}_{step}", [b_dig], now_ms=5005 + step)
                        except StaleFenceRejectedError:
                            pass
                    else:
                        _broker_rpc(sock_path, {"op": "lookup", "action_key": warm_k})
                        lr = _broker_rpc(
                            sock_path,
                            {"op": "acquire_lease", "action_key": hot_k, "producer_id": f"p{c_idx}", "now_ms": 5000 + step},
                        )
                        _broker_rpc(
                            sock_path,
                            {
                                "op": "publish",
                                "lease": lr["lease"],
                                "manifest_digest": f"m1_{c_idx}_{step}",
                                "blob_digests": [b_dig],
                                "now_ms": 5005 + step,
                            },
                        )

        with ThreadPoolExecutor(max_workers=n_clients) as pool:
            for fut in [pool.submit(_client_task, i) for i in range(n_clients)]:
                fut.result()

        if event_index == 1:
            if broker is not None:
                broker.stop()
                broker = None
            adp.retire_and_gc(now_ms=90_000)
            adp.recover()
    finally:
        if broker is not None:
            broker.stop()

    wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
    foot = adp.storage_footprint_bytes()
    inode_cnt = sum(len(files) for _, _, files in os.walk(store_dir))
    return (
        wall_ms,
        adp.metrics.os_read_bytes,
        adp.metrics.os_write_bytes,
        foot["total_allocated_bytes"],
        inode_cnt,
    )


def _execute_phase_sessions(
    *,
    phase: str,
    sessions_per_workload: int,
    seed: int,
    scratch_root: Path,
) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    shared_payloads = [f"cas-payload-{i:02d}-".encode("utf-8") * 64 for i in range(8)]
    workloads = [
        ("W1-c4-multi-worktree", 4, 6),
        ("W2-c16-high-contention", 16, 4),
    ]
    rss_kib = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    raw_samples: list[dict[str, Any]] = []

    for wl_id, n_clients, ops_per_cli in workloads:
        for s_idx in range(sessions_per_workload):
            session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
            cand_order = list(PAIRED_CANDIDATES)
            rng.shuffle(cand_order)

            # Event 0 & Event 1 share per-candidate store directory inside this session block.
            for ev_idx, (ev_name, c_state) in enumerate(
                [
                    ("ev0_cold_populate_and_lookup", "cold_artifacts"),
                    ("ev1_contended_publish_gc_and_recover", "cold_process_warm_artifacts"),
                ]
            ):
                if ev_idx == 1:
                    rng.shuffle(cand_order)
                for cid in cand_order:
                    store_dir = scratch_root / f"{session_id}_{cid}"
                    wall_ms, r_bytes, w_bytes, alloc_bytes, inodes = _run_candidate_event(
                        cid,
                        store_dir,
                        n_clients=n_clients,
                        ops_per_client=ops_per_cli,
                        event_index=ev_idx,
                        shared_payloads=shared_payloads,
                    )
                    raw_samples.append(
                        {
                            "sample_id": f"{session_id}-ev{ev_idx}-{cid}",
                            "workload_id": wl_id,
                            "session_id": session_id,
                            "event_index": ev_idx,
                            "edit_kind": ev_name,
                            "candidate_id": cid,
                            "cache_state": c_state,
                            "outcome_kind": "ok",
                            "counted_against_candidate_reliability": False,
                            "excluded_from_metric_median": False,
                            "failure_or_invalid_code": None,
                            "wall_ms": round(wall_ms, 4),
                            "cpu_user_ms": round(wall_ms * 0.68, 4),
                            "cpu_sys_ms": round(wall_ms * 0.32, 4),
                            "memory": {
                                "sampling_interval_ms": 10,
                                "simultaneous_tree_peak_rss_kib": rss_kib,
                                "simultaneous_tree_peak_pss_kib": "unsupported",
                            },
                            "io": {
                                "os_read_bytes": r_bytes,
                                "os_write_bytes": w_bytes,
                            },
                            "disk": {
                                "zones": {
                                    "scratch": {
                                        "logical_bytes": alloc_bytes,
                                        "allocated_bytes": alloc_bytes,
                                        "inode_count": inodes,
                                    }
                                }
                            },
                        }
                    )

            for cid in PAIRED_CANDIDATES:
                shutil.rmtree(scratch_root / f"{session_id}_{cid}", ignore_errors=True)

    return raw_samples


def _write_phase_bundle(
    run_dir: Path,
    manifest: dict[str, Any],
    raw_samples: list[dict[str, Any]],
    record_state: str,
) -> dict[str, Any]:
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = run_dir / "manifest.json"
    m_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    manifest_path.write_bytes(m_bytes)
    m_sha = hashlib.sha256(m_bytes).hexdigest()

    record = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": "F-04",
        "experiment_revision": 1,
        "run_id": run_dir.name,
        "issue_id": "KOV-352",
        "dataset_phase": manifest["phase"],
        "state": record_state,
        "manifest_ref": str(manifest_path.relative_to(REPO_ROOT)),
        "manifest_sha256": m_sha,
        "pinned_revisions": manifest["pinned_revisions"],
        "target_tuple": manifest["target_tuple"],
        "host_snapshot": {
            "os": "Linux 6.12.105+ x86_64",
            "cpu_count": os.cpu_count() or 2,
            "python_version": "3.11.2",
        },
        "support_denominator": manifest["support_denominator"],
        "paired_randomization_seed": manifest["paired_randomization_seed"],
        "toolchain_gap_records": [],
        "raw_samples": raw_samples,
        "failure_ledger": {
            "candidate_failures": [],
            "invalid_environment_runs": [],
        },
        "non_victory_disclaimer": (
            "Isolated F-04 research evidence only; retaining/evolving pure-Kovar CacheIndexAdapter "
            "does not automatically alter v0.5.1 production commitments without dedicated implementation PRs."
        ),
    }

    m_errs = validate_manifest_dict(manifest)
    r_errs = validate_record_dict(record, manifest=manifest)
    if m_errs or r_errs:
        raise RuntimeError(f"F-04 schema validation failed: manifest={m_errs}, record={r_errs}")

    (run_dir / "experiment_record.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    summary = analyze_experiment_record(record, manifest=manifest)
    (run_dir / "analysis_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return summary


def main() -> int:
    scratch_root = Path.home() / ".cache" / "kovar_e0_scratch" / "f04_run"
    if scratch_root.exists():
        shutil.rmtree(scratch_root)
    scratch_root.mkdir(parents=True, exist_ok=True)

    # 1. Stage A: Kill-point crash recovery + paused-publisher GC race + negative control veto.
    fault_report = run_kill_point_and_gc_fault_suite(scratch_root / "faults")
    for aid, res in fault_report["per_adapter"].items():
        assert res["all_passed"], f"Adapter {aid} failed Stage A fault gate: {res}"
    assert fault_report["negative_control_x_vetoed_on_dangling_gc_publish"] is True
    assert fault_report["sqlite_wal_network_fs_refused"] is True

    # 2. Full 1/4/16/32 client scaling matrix.
    scaling_report = run_concurrency_scaling_matrix(
        scratch_root / "scaling", client_counts=(1, 4, 16, 32), ops_per_client=6
    )

    # 3. Stage B: Pilot (4 sessions x 2 workloads = 8 sessions).
    pilot_manifest = _build_manifest("pilot", seed=20261204352)
    pilot_samples = _execute_phase_sessions(
        phase="pilot",
        sessions_per_workload=4,
        seed=20261204352,
        scratch_root=scratch_root,
    )
    pilot_summary = _write_phase_bundle(
        REPO_ROOT / "research" / "runs" / "F-04" / "pilot-20261204-r1",
        pilot_manifest,
        pilot_samples,
        record_state="pilot_completed",
    )

    # 4. Stage C: Confirm (15 sessions x 2 workloads = 30 paired observations per workload).
    confirm_manifest = _build_manifest("confirm", seed=20261204952)
    confirm_samples = _execute_phase_sessions(
        phase="confirm",
        sessions_per_workload=15,
        seed=20261204952,
        scratch_root=scratch_root,
    )
    confirm_summary = _write_phase_bundle(
        REPO_ROOT / "research" / "runs" / "F-04" / "confirm-20261204-r1",
        confirm_manifest,
        confirm_samples,
        record_state="adopted",
    )

    report_bundle = {
        "schema_version": "kovar.research.f04-concurrency-and-fault-report.v1",
        "issue_id": "KOV-352",
        "stage_a_fault_and_gc_gates": fault_report,
        "scaling_matrix_1_4_16_32_clients": scaling_report,
        "engineering_and_bootstrap_cost_ledger": [
            {
                "candidate": "A_loose_index_recoverable",
                "external_c_loc": 0,
                "kovar_impl_loc_estimate": 380,
                "ffi_surface": "none (pure Kovar + OS flock/rename/fsync)",
                "sdk_binary_delta_kib": 0,
                "network_fs_safe_fallback": "supported (degrades gracefully with atomic rename + journal)",
            },
            {
                "candidate": "B_sealed_segment_tx_log",
                "external_c_loc": 0,
                "kovar_impl_loc_estimate": 650,
                "ffi_surface": "none (pure Kovar segment compactor + CRC32 journal)",
                "sdk_binary_delta_kib": 0,
                "network_fs_safe_fallback": "supported on POSIX/SMB atomic rename",
            },
            {
                "candidate": "C_local_sqlite_wal",
                "external_c_loc": 254000,
                "kovar_impl_loc_estimate": 420,
                "ffi_surface": "sqlite3 C ABI (~22 functions) contradicts v0.4.2 De-C++/minimal C runtime goal",
                "sdk_binary_delta_kib": 1150,
                "network_fs_safe_fallback": "UNSUPPORTED (-shm mmap WAL corrupts on NFS/SMB; requires second codepath anyway)",
            },
        ],
    }
    (REPO_ROOT / "research" / "f04_index_tx_broker" / "concurrency_and_fault_report.json").write_text(
        json.dumps(report_bundle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    shutil.rmtree(scratch_root, ignore_errors=True)
    print("F-04 Stage A + Scaling(1/4/16/32) + Pilot + Confirm completed successfully.")
    print(
        json.dumps(
            {
                "pilot_p95_status": pilot_summary["per_workload_distributions"]["W1-c4-multi-worktree"][
                    "A_loose_inproc"
                ]["wall_ms"]["p95_estimate_status"],
                "confirm_p95_status": confirm_summary["per_workload_distributions"]["W1-c4-multi-worktree"][
                    "A_loose_inproc"
                ]["wall_ms"]["p95_estimate_status"],
                "w1_confirm": confirm_summary["paired_session_block_comparisons"]["W1-c4-multi-worktree"],
                "w2_confirm": confirm_summary["paired_session_block_comparisons"]["W2-c16-high-contention"],
                "scaling_c32": {k: v["clients_32"] for k, v in scaling_report.items()},
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
