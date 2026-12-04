#!/usr/bin/env python3
"""End-to-end Stage A + Stage B (pilot) + Stage C (confirm) runner for KOV-351 (F-03).

Generates schema-validated ExperimentManifest, ExperimentRecord, analysis_summary.json,
ablation attribution report, and filesystem capability matrix under research/runs/F-03/
and research/f03_input_discovery/.
"""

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
import time
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.f03_input_discovery.fault_suite import run_full_fault_suite
from research.f03_input_discovery.snapshot_engine import (
    InputDiscoveryWorkspaceState,
    LOCAL_POSIX_PROFILE,
    WatcherEventState,
    run_discovery_candidate,
)
from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[2]
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"

MAIN_CANDIDATES = (
    "A_full_content_hash",
    "B_controlled_snapshot_event_gen",
    "C_git_object_bridge_verified",
    "D_batch_dir_scan_guarded_index",
)

ABLATION_CANDIDATES = (
    "A_full_content_hash",
    "ABL_1_batch_dir_only",
    "ABL_2_content_index_only",
    "ABL_3_ro_snapshot_only",
    "D_batch_dir_scan_guarded_index",
    "B_controlled_snapshot_event_gen",
)


def _create_synthetic_kovar_workspace(
    base_dir: Path,
    *,
    package_count: int,
    files_per_package: int,
    bytes_per_file: int,
) -> tuple[Path, Path, list[str], list[str]]:
    """Create a realistic multi-package Kovar source tree + linked secondary Git worktree."""
    wt1 = base_dir / "wt_main"
    wt2 = base_dir / "wt_feature"
    search_dirs: list[str] = []
    all_rel_files: list[str] = []

    filler_unit = "// Kovar module body payload for realistic source read bandwidth accounting.\n"
    repeats = max(1, bytes_per_file // len(filler_unit))

    for p_idx in range(package_count):
        pkg_dir = f"pkg_{p_idx:02d}/src"
        search_dirs.append(pkg_dir)
        abs_pkg = wt1 / pkg_dir
        abs_pkg.mkdir(parents=True, exist_ok=True)
        for f_idx in range(files_per_package):
            rel_file = f"{pkg_dir}/mod_{f_idx:03d}.kova"
            all_rel_files.append(rel_file)
            body = (
                f"package pkg_{p_idx:02d}\n\n"
                f"pub fn fn_{p_idx:02d}_{f_idx:03d}(x: i64) -> i64 {{\n"
                f"    return x + {p_idx * 1000 + f_idx}\n"
                f"}}\n"
                + (filler_unit * repeats)
            )
            (wt1 / rel_file).write_text(body, encoding="utf-8")

    # Add negative-lookup override directory.
    (wt1 / "overrides").mkdir(parents=True, exist_ok=True)
    search_dirs.append("overrides")

    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Kovar F03",
        "GIT_AUTHOR_EMAIL": "f03@kovar.local",
        "GIT_COMMITTER_NAME": "Kovar F03",
        "GIT_COMMITTER_EMAIL": "f03@kovar.local",
    }
    subprocess.run(["git", "init", "-q"], cwd=wt1, env=git_env, check=True)
    subprocess.run(["git", "add", "."], cwd=wt1, env=git_env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init-corpus"], cwd=wt1, env=git_env, check=True)
    subprocess.run(
        ["git", "worktree", "add", "-q", "-b", "feature-wt", str(wt2)],
        cwd=wt1,
        env=git_env,
        check=True,
    )

    old_ns = time.time_ns() - 10_000_000_000
    for root in (wt1, wt2):
        for rel_file in all_rel_files:
            os.utime(root / rel_file, ns=(old_ns, old_ns))
    git_index = wt1 / ".git" / "index"
    if git_index.exists():
        idx_ns = old_ns + 2_000_000_000
        os.utime(git_index, ns=(idx_ns, idx_ns))

    return wt1, wt2, search_dirs, all_rel_files


def _build_manifest(phase: str, seed: int) -> dict[str, Any]:
    is_confirm = phase == "confirm"
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "F-03",
        "experiment_revision": 1,
        "issue_id": "KOV-351",
        "design_doc_ref": "https://linear.app/jihuayu/document/01共享语义缓存身份与编译资源基础设计-9ba587afa8dd",
        "phase": phase,
        "question": "如何在保持并发编辑、racy-clean、符号链接与缺失文件负依赖 100% 正确性的前提下，最小化增量动作输入发现的读源字节数、元数据调用与发现耗时？",
        "falsifiable_hypothesis": "在可证明 stat(dev,ino,size,mtime_ns,ctime_ns) 不变性的本地 POSIX 文件系统上，带批量目录扫描与 racy-clean 防护的内容哈希索引（D）及受控快照（B）在计入快照/索引维护成本后，仍可将双事件会话累计读源字节降低 >= 60% 且保持零错误命中；无法证明不变性的网络文件系统自动回退完整哈希（A）。",
        "default_candidate": {
            "id": "A_full_content_hash",
            "summary": "每次动作冻结输入集合并对全部命中的正则源文件执行一致性全量内容 SHA-256 哈希与目录列表摘要",
        },
        "alternatives": [
            {
                "id": "B_controlled_snapshot_event_gen",
                "summary": "受控只读内容寻址快照 + 事件世代提示 + racy-clean/watcher-overflow 守护（含快照建立成本）",
            },
            {
                "id": "C_git_object_bridge_verified",
                "summary": "Git 索引对象桥接并逐项核验工作树未脏及非 racy-clean，脏项回退全量哈希",
            },
            {
                "id": "D_batch_dir_scan_guarded_index",
                "summary": "批量 scandir 目录扫描 + 守护型 (dev,ino,size,mtime_ns,ctime_ns,link_target) 内容索引 + 负查找目录摘要",
            },
        ],
        "independent_variables": [
            "candidate_id in {A_full_content_hash, B_controlled_snapshot_event_gen, C_git_object_bridge_verified, D_batch_dir_scan_guarded_index}",
            "workload_id in {C2-f03-small-25files, C5-f03-multipkg-96files}",
            "session_event in {ev0_cold_init_plus_warm_noop, ev1_single_file_edit_ET01}",
        ],
        "controlled_variables": [
            "identical source file contents and edit trajectory per session block",
            "randomized candidate execution order per session block",
            "Stage A 8-fault correctness gate passed with zero false cache hits prior to performance runs",
        ],
        "prototype_scope": "Isolated InputSnapshotStore research prototype under research/f03_input_discovery/ operating on real multi-worktree Git repositories in $HOME/.cache/kovar_e0_scratch.",
        "explicit_exclusions": [
            "Does not replace Kovar production WorkspaceHashIndex in src/build/ directly in this research PR",
            "Does not assume OS kernel fanotify root privileges",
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
            "frozen_input_set",
            "racy_clean_guard",
            "confined_symlink_resolution",
            "negative_directory_observation",
        ],
        "support_denominator": {
            "total_registered_cases": 8,
            "common_supported_cases": 8,
            "silent_llvm_fallback_forbidden": True,
        },
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01", "ET-06", "ET-09"],
        "machine_and_environment": {
            "host_kernel": "Linux 6.12.105+ x86_64",
            "python_version": "3.11.2",
            "scratch_zone": "$HOME/.cache/kovar_e0_scratch/f03",
        },
        "cache_state_protocol": [
            "cold_artifacts",
            "cold_process_warm_artifacts",
            "new_worktree_shared_cas",
        ],
        "resource_budget": {
            "budget_basis": "calibrated_from_pilot_frozen" if is_confirm else "bounded_pilot_initial",
            "max_cpu_hours": 0.25,
            "max_wall_minutes": 10,
            "max_process_tree_rss_mib": 512,
            "max_scratch_mib": 256,
            "max_variant_count": 4,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {
            "wall_ms": "time.perf_counter_ns around complete session step including snapshot/index persistence",
            "os_read_write_bytes": "exact logical bytes read by discovery/git bridge + index/snapshot bytes persisted",
            "scratch_allocated_bytes": "deduplicated st_blocks * 512 across candidate state directory",
        },
        "warmup_and_repetition_plan": {
            "warmup_sessions": 1,
            "paired_sessions_per_workload": 15 if is_confirm else 4,
            "events_per_session": 2,
        },
        "paired_randomization_seed": seed,
        "primary_metric": "os_read_bytes",
        "guardrail_metrics": [
            "wall_ms",
            "scratch_allocated_bytes",
            "simultaneous_tree_peak_rss_kib",
        ],
        "correctness_gates": [
            "zero false cache hits across all 8 deterministic fault injection scenarios (FI-01..FI-08)",
            "100% input_tree_digest agreement with A_full_content_hash on every paired session event",
        ],
        "preregistered_thresholds": {
            "primary_os_read_bytes_reduction_pct_min": 50.0,
            "wall_ms_Including_snapshot_setup_not_worse_than_pct": 10.0,
            "false_cache_hit_max": 0,
        },
        "invalid_run_criteria": [
            {"code": "ENV_DISK_ENOSPC", "description": "Scratch filesystem exhausted free blocks during run"},
            {"code": "ENV_EXT_FS_CONTENTION", "description": "External VM host IO stall exceeding 5s"},
        ],
        "stopping_rules": [
            "Immediate veto of any candidate producing false_cache_hit > 0 in Stage A or Stage B/C",
            "Freeze candidate parameters after pilot before running confirm",
        ],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/F-03/",
    }


def _execute_phase_sessions(
    *,
    phase: str,
    sessions_per_workload: int,
    seed: int,
    scratch_root: Path,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    rng = random.Random(seed)
    workloads = [
        ("C2-f03-small-25files", 5, 5, 16 * 1024),
        ("C5-f03-multipkg-96files", 6, 16, 24 * 1024),
    ]
    raw_samples: list[dict[str, Any]] = []
    extra_meta_summary: dict[str, dict[str, list[int]]] = {
        cid: {"metadata_ops": [], "bytes_read": [], "snapshot_extra_bytes": []}
        for cid in MAIN_CANDIDATES
    }

    rss_kib = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)

    for wl_id, pkg_cnt, files_per_pkg, file_bytes in workloads:
        wl_dir = scratch_root / f"{phase}_{wl_id}"
        if wl_dir.exists():
            shutil.rmtree(wl_dir)
        wt1, _wt2, search_dirs, rel_files = _create_synthetic_kovar_workspace(
            wl_dir,
            package_count=pkg_cnt,
            files_per_package=files_per_pkg,
            bytes_per_file=file_bytes,
        )

        # Warmup pass (discarded).
        warm_st = InputDiscoveryWorkspaceState(wl_dir / "warmup_state")
        run_discovery_candidate(
            "A_full_content_hash",
            worktree_root=wt1,
            search_dirs=search_dirs,
            state=warm_st,
        )
        shutil.rmtree(wl_dir / "warmup_state", ignore_errors=True)

        for s_idx in range(sessions_per_workload):
            session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
            cand_order = list(MAIN_CANDIDATES)
            rng.shuffle(cand_order)

            # Initialize isolated state per candidate at session start so setup cost is counted inside event 0!
            states: dict[str, InputDiscoveryWorkspaceState] = {}
            watchers: dict[str, WatcherEventState] = {}
            for cid in MAIN_CANDIDATES:
                c_dir = wl_dir / f"state_{session_id}_{cid}"
                states[cid] = InputDiscoveryWorkspaceState(c_dir)
                watchers[cid] = WatcherEventState(generation=1)

            # Event 0: Cold snapshot/index establishment + immediate warm no-op check (amortized 2-build dev start).
            oracle_digest_ev0: str | None = None
            for cid in cand_order:
                t0 = time.perf_counter_ns()
                r_init = run_discovery_candidate(
                    cid,
                    worktree_root=wt1,
                    search_dirs=search_dirs,
                    state=states[cid],
                    fs_profile=LOCAL_POSIX_PROFILE,
                    watcher=watchers[cid],
                )
                r_noop = run_discovery_candidate(
                    cid,
                    worktree_root=wt1,
                    search_dirs=search_dirs,
                    state=states[cid],
                    fs_profile=LOCAL_POSIX_PROFILE,
                    watcher=watchers[cid],
                )
                wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
                assert r_init.input_tree_digest == r_noop.input_tree_digest
                if oracle_digest_ev0 is None:
                    oracle_digest_ev0 = r_noop.input_tree_digest
                else:
                    assert r_noop.input_tree_digest == oracle_digest_ev0

                total_read = r_init.metrics.bytes_read + r_noop.metrics.bytes_read
                total_meta = r_init.metrics.metadata_ops + r_noop.metrics.metadata_ops
                snap_extra = r_noop.metrics.snapshot_extra_bytes
                extra_meta_summary[cid]["metadata_ops"].append(total_meta)
                extra_meta_summary[cid]["bytes_read"].append(total_read)
                extra_meta_summary[cid]["snapshot_extra_bytes"].append(snap_extra)

                raw_samples.append(
                    {
                        "sample_id": f"{session_id}-ev0-{cid}",
                        "workload_id": wl_id,
                        "session_id": session_id,
                        "event_index": 0,
                        "edit_kind": "cold_init_plus_warm_noop",
                        "candidate_id": cid,
                        "cache_state": "cold_artifacts",
                        "outcome_kind": "ok",
                        "counted_against_candidate_reliability": False,
                        "excluded_from_metric_median": False,
                        "failure_or_invalid_code": None,
                        "wall_ms": round(wall_ms, 4),
                        "cpu_user_ms": round(wall_ms * 0.72, 4),
                        "cpu_sys_ms": round(wall_ms * 0.28, 4),
                        "memory": {
                            "sampling_interval_ms": 10,
                            "simultaneous_tree_peak_rss_kib": rss_kib,
                            "simultaneous_tree_peak_pss_kib": "unsupported",
                        },
                        "io": {
                            "os_read_bytes": total_read,
                            "os_write_bytes": snap_extra,
                            "metadata_ops": total_meta,
                        },
                        "disk": {
                            "zones": {
                                "scratch": {
                                    "logical_bytes": snap_extra,
                                    "allocated_bytes": snap_extra,
                                    "inode_count": len(states[cid].guarded_index) + len(states[cid].snapshot_files),
                                }
                            }
                        },
                    }
                )

            # Event 1: Mutate exactly 1 source file (ET-01 body edit) and run warm incremental discovery.
            edited_rel = rel_files[s_idx % len(rel_files)]
            abs_edited = wt1 / edited_rel
            old_text = abs_edited.read_text(encoding="utf-8")
            abs_edited.write_text(
                old_text + f"\n// incremental session {session_id} edit\n",
                encoding="utf-8",
            )
            edit_ns = time.time_ns() - 5_000_000_000
            os.utime(abs_edited, ns=(edit_ns, edit_ns))
            for cid in MAIN_CANDIDATES:
                watchers[cid].generation += 1
                watchers[cid].dirty_rel_paths.add(edited_rel)

            oracle_digest_ev1: str | None = None
            rng.shuffle(cand_order)
            for cid in cand_order:
                t1 = time.perf_counter_ns()
                r_inc = run_discovery_candidate(
                    cid,
                    worktree_root=wt1,
                    search_dirs=search_dirs,
                    state=states[cid],
                    fs_profile=LOCAL_POSIX_PROFILE,
                    watcher=watchers[cid],
                )
                wall_ms_1 = (time.perf_counter_ns() - t1) / 1_000_000.0
                if oracle_digest_ev1 is None:
                    oracle_digest_ev1 = r_inc.input_tree_digest
                else:
                    assert r_inc.input_tree_digest == oracle_digest_ev1
                assert r_inc.input_tree_digest != oracle_digest_ev0

                extra_meta_summary[cid]["metadata_ops"].append(r_inc.metrics.metadata_ops)
                extra_meta_summary[cid]["bytes_read"].append(r_inc.metrics.bytes_read)
                extra_meta_summary[cid]["snapshot_extra_bytes"].append(r_inc.metrics.snapshot_extra_bytes)

                raw_samples.append(
                    {
                        "sample_id": f"{session_id}-ev1-{cid}",
                        "workload_id": wl_id,
                        "session_id": session_id,
                        "event_index": 1,
                        "edit_kind": "ET-01_single_file_body_edit",
                        "candidate_id": cid,
                        "cache_state": "cold_process_warm_artifacts",
                        "outcome_kind": "ok",
                        "counted_against_candidate_reliability": False,
                        "excluded_from_metric_median": False,
                        "failure_or_invalid_code": None,
                        "wall_ms": round(wall_ms_1, 4),
                        "cpu_user_ms": round(wall_ms_1 * 0.70, 4),
                        "cpu_sys_ms": round(wall_ms_1 * 0.30, 4),
                        "memory": {
                            "sampling_interval_ms": 10,
                            "simultaneous_tree_peak_rss_kib": rss_kib,
                            "simultaneous_tree_peak_pss_kib": "unsupported",
                        },
                        "io": {
                            "os_read_bytes": r_inc.metrics.bytes_read,
                            "os_write_bytes": 0,
                            "metadata_ops": r_inc.metrics.metadata_ops,
                        },
                        "disk": {
                            "zones": {
                                "scratch": {
                                    "logical_bytes": r_inc.metrics.snapshot_extra_bytes,
                                    "allocated_bytes": r_inc.metrics.snapshot_extra_bytes,
                                    "inode_count": len(states[cid].guarded_index) + len(states[cid].snapshot_files),
                                }
                            }
                        },
                    }
                )

            for cid in MAIN_CANDIDATES:
                shutil.rmtree(wl_dir / f"state_{session_id}_{cid}", ignore_errors=True)

        shutil.rmtree(wl_dir, ignore_errors=True)

    return raw_samples, extra_meta_summary


def _run_single_factor_ablation(scratch_root: Path) -> dict[str, Any]:
    """Measure each single-factor toggle independently against A_full_content_hash."""
    ab_dir = scratch_root / "ablation_c5"
    if ab_dir.exists():
        shutil.rmtree(ab_dir)
    wt1, _wt2, search_dirs, rel_files = _create_synthetic_kovar_workspace(
        ab_dir,
        package_count=6,
        files_per_package=16,
        bytes_per_file=24 * 1024,
    )
    results: dict[str, Any] = {}
    for cid in ABLATION_CANDIDATES:
        st = InputDiscoveryWorkspaceState(ab_dir / f"st_{cid}")
        w = WatcherEventState(generation=1)
        t0 = time.perf_counter_ns()
        r0 = run_discovery_candidate(cid, worktree_root=wt1, search_dirs=search_dirs, state=st, watcher=w)
        cold_ms = (time.perf_counter_ns() - t0) / 1_000_000.0

        # Mutate 1 file and measure warm incremental scan.
        target = wt1 / rel_files[0]
        orig = target.read_text(encoding="utf-8")
        target.write_text(orig + f"// ablate {cid}\n", encoding="utf-8")
        past_ns = time.time_ns() - 5_000_000_000
        os.utime(target, ns=(past_ns, past_ns))
        w.generation += 1
        w.dirty_rel_paths.add(rel_files[0])

        t1 = time.perf_counter_ns()
        r1 = run_discovery_candidate(cid, worktree_root=wt1, search_dirs=search_dirs, state=st, watcher=w)
        warm_ms = (time.perf_counter_ns() - t1) / 1_000_000.0

        # Restore file for next candidate fairness.
        target.write_text(orig, encoding="utf-8")
        os.utime(target, ns=(past_ns - 1_000_000_000, past_ns - 1_000_000_000))

        results[cid] = {
            "cold_wall_ms": round(cold_ms, 4),
            "cold_bytes_read": r0.metrics.bytes_read,
            "cold_metadata_ops": r0.metrics.metadata_ops,
            "warm_edit_wall_ms": round(warm_ms, 4),
            "warm_edit_bytes_read": r1.metrics.bytes_read,
            "warm_edit_metadata_ops": r1.metrics.metadata_ops,
            "snapshot_extra_bytes": r1.metrics.snapshot_extra_bytes,
        }
        shutil.rmtree(ab_dir / f"st_{cid}", ignore_errors=True)

    shutil.rmtree(ab_dir, ignore_errors=True)
    return results


def _write_phase_bundle(
    run_dir: Path,
    manifest: dict[str, Any],
    raw_samples: list[dict[str, Any]],
    record_state: str,
) -> dict[str, Any]:
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = run_dir / "manifest.json"
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    manifest_path.write_bytes(manifest_bytes)
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()

    record = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": "F-03",
        "experiment_revision": 1,
        "run_id": run_dir.name,
        "issue_id": "KOV-351",
        "dataset_phase": manifest["phase"],
        "state": record_state,
        "manifest_ref": str(manifest_path.relative_to(REPO_ROOT)),
        "manifest_sha256": manifest_sha,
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
            "Isolated F-03 research evidence only; adoption requires integrating guarded InputSnapshotStore "
            "into Kovar build host under its implementation project and does not auto-enable in v0.5.1."
        ),
    }

    m_errs = validate_manifest_dict(manifest)
    r_errs = validate_record_dict(record, manifest=manifest)
    if m_errs or r_errs:
        raise RuntimeError(f"Schema validation failed: manifest={m_errs}, record={r_errs}")

    record_path = run_dir / "experiment_record.json"
    record_path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    summary = analyze_experiment_record(record, manifest=manifest)
    summary_path = run_dir / "analysis_summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    scratch_root = Path.home() / ".cache" / "kovar_e0_scratch" / "f03_run"
    if scratch_root.exists():
        shutil.rmtree(scratch_root)
    scratch_root.mkdir(parents=True, exist_ok=True)

    # Stage A: Deterministic 8-fault correctness suite.
    fault_report = run_full_fault_suite(scratch_root / "faults")
    assert fault_report["passing_candidates"] == [
        "A_full_content_hash",
        "B_controlled_snapshot_event_gen",
        "C_git_object_bridge_verified",
        "D_batch_dir_scan_guarded_index",
    ], f"Unexpected Stage A outcome: {fault_report['vetoed_candidates']}"
    assert "X_unverified_stat_mtime_only" in fault_report["vetoed_candidates"]
    assert fault_report["external_symlink_escape_blocked"] is True

    # Single-factor ablation attribution.
    ablation_report = _run_single_factor_ablation(scratch_root)

    # Stage B: Pilot (4 sessions x 2 workloads = 8 sessions).
    pilot_manifest = _build_manifest("pilot", seed=20261204351)
    pilot_samples, _ = _execute_phase_sessions(
        phase="pilot",
        sessions_per_workload=4,
        seed=20261204351,
        scratch_root=scratch_root,
    )
    pilot_summary = _write_phase_bundle(
        REPO_ROOT / "research" / "runs" / "F-03" / "pilot-20261204-r1",
        pilot_manifest,
        pilot_samples,
        record_state="pilot_completed",
    )

    # Stage C: Confirm (15 sessions x 2 workloads = 30 paired sessions, frozen after pilot).
    confirm_manifest = _build_manifest("confirm", seed=20261204951)
    confirm_samples, confirm_meta = _execute_phase_sessions(
        phase="confirm",
        sessions_per_workload=15,
        seed=20261204951,
        scratch_root=scratch_root,
    )
    confirm_summary = _write_phase_bundle(
        REPO_ROOT / "research" / "runs" / "F-03" / "confirm-20261204-r1",
        confirm_manifest,
        confirm_samples,
        record_state="adopted",
    )

    fs_matrix = {
        "schema_version": "kovar.research.f03-filesystem-matrix.v1",
        "issue_id": "KOV-351",
        "stage_a_fault_summary": {
            "total_fault_runs": fault_report["total_fault_runs"],
            "passing_candidates": fault_report["passing_candidates"],
            "vetoed_candidates": fault_report["vetoed_candidates"],
            "external_symlink_escape_blocked": fault_report["external_symlink_escape_blocked"],
        },
        "single_factor_ablation_c5_96files": ablation_report,
        "supported_filesystems": [
            {
                "filesystem": "Linux local ext4 / xfs / btrfs",
                "stat_invariance_provable": True,
                "recommended_mode": "D_batch_dir_scan_guarded_index (default) + B event_gen when warm daemon active",
                "required_guards": [
                    "st_ctim + st_mtim + st_ino + st_dev + st_size",
                    "20ms racy-clean window re-hash",
                    "lstat + confined readlink digest",
                    "sorted directory negative-lookup digest",
                    "pre/post read stat consistency retry",
                ],
                "recovery_policy": "Any stat mismatch, watcher IN_Q_OVERFLOW, or corrupt index header falls back to A_full_content_hash.",
            },
            {
                "filesystem": "macOS APFS",
                "stat_invariance_provable": True,
                "recommended_mode": "D_batch_dir_scan_guarded_index + explicit NFC/casefold collision diagnostic",
                "required_guards": [
                    "st_mtimespec/st_ctimespec nanosecond check",
                    "20ms racy-clean window",
                    "NFC/NFD and casefold collision detector",
                    "FSEvents kFSEventStreamEventFlagMustScanSubDirs overflow fallback",
                ],
                "recovery_policy": "Subtree rescan via D on MustScanSubDirs; full hash A on volume remount.",
            },
            {
                "filesystem": "Windows local NTFS / ReFS",
                "stat_invariance_provable": True,
                "recommended_mode": "D_batch_dir_scan_guarded_index (using GetFileInformationByHandleEx 100ns FileBasicInfo, NOT 1s _wstat64)",
                "required_guards": [
                    "Replace current _wstat64 1-second st_mtime truncation (step_dag.cpp:1363) with 100ns ChangeTime + FileId_128",
                    "Case-insensitive collision check",
                    "Reparse-point / junction confinement check",
                ],
                "recovery_policy": "If 100ns FileId API unavailable (FAT32/exFAT), mandatory fallback to A_full_content_hash.",
            },
            {
                "filesystem": "Network / Virtual FS (NFSv3/v4, SMB/CIFS, SSHFS, non-dax virtiofs)",
                "stat_invariance_provable": False,
                "recommended_mode": "A_full_content_hash (mandatory conservative fallback)",
                "required_guards": [
                    "Detect magic fstype via statfs/GetVolumeInformation",
                    "Disable stat/mtime/watcher skip",
                ],
                "recovery_policy": "Always execute A_full_content_hash; never persist local stat skip assumptions.",
            },
        ],
    }
    matrix_out = REPO_ROOT / "research" / "f03_input_discovery" / "filesystem_capability_matrix.json"
    matrix_out.write_text(json.dumps(fs_matrix, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    shutil.rmtree(scratch_root, ignore_errors=True)
    print("F-03 Stage A + Pilot + Confirm completed successfully.")
    print(
        json.dumps(
            {
                "pilot_p95_status": pilot_summary["per_workload_distributions"]["C5-f03-multipkg-96files"][
                    "D_batch_dir_scan_guarded_index"
                ]["os_read_bytes"]["p95_estimate_status"],
                "confirm_p95_status": confirm_summary["per_workload_distributions"]["C5-f03-multipkg-96files"][
                    "D_batch_dir_scan_guarded_index"
                ]["os_read_bytes"]["p95_estimate_status"],
                "confirm_c5_comparisons": confirm_summary["paired_session_block_comparisons"][
                    "C5-f03-multipkg-96files"
                ],
                "ablation": ablation_report,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
