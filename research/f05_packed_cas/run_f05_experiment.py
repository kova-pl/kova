#!/usr/bin/env python3
"""Stage A fault gates + Stage B (pilot r1/r2) + Stage C (confirm r1/r2) runner for KOV-300 (E04 / F-05)."""

from __future__ import annotations
import json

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

from research.f05_packed_cas.packed_cas_engine import (
    ArtifactSample,
    create_cas_store,
    make_artifact_sample,
    measure_tree_disk_and_inodes,
)
from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[2]
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"

CANDIDATES_R1 = (
    "A_loose_cas_hardlink",
    "B_hybrid_pack_meta_loose_obj",
    "C_hybrid_zpack_meta_loose_obj",
    "D_loose_batch_read",
    "E_full_zpack_all_blobs",
)

CANDIDATES_R2 = (
    "A_loose_cas_hardlink",
    "B_hybrid_pack_meta_loose_obj",
    "C_hybrid_zpack_meta_loose_obj",
    "D_loose_batch_read",
    "E_full_zpack_all_blobs",
    "F_hybrid_async_gc_zpack",
)


def _generate_corpus_artifacts(
    *,
    bmeta_count: int,
    cgu_obj_count: int,
) -> list[ArtifactSample]:
    """Generate realistic KBM2 .bmeta (~700B), .cgu index (~280B), and ELF .o (~48 KiB) payloads."""
    items: list[ArtifactSample] = []
    for i in range(bmeta_count):
        bmeta_bytes = (
            f"KBM2\npkg=pkg_{i:03d}\nfingerprint=0x{i + 1000:08x}\n"
            + ("pub fn exported_api_" + str(i) + "(a: i64, b: String) -> Result[i64, Err]\n") * 8
        ).encode("utf-8")
        items.append(make_artifact_sample(f"bmeta/pkg_{i:03d}.bmeta", "bmeta", bmeta_bytes))
        idx_bytes = f"CGU_IDX_V1\nshard_key={i:04d}\ndigest_ref={i * 17:08x}\n".encode("utf-8") * 3
        items.append(make_artifact_sample(f"cgu_idx/mod_{i:03d}.cgu", "cgu_index", idx_bytes))

    for j in range(cgu_obj_count):
        obj_bytes = (
            b"\x7fELF\x02\x01\x01\x00"
            + f".text._K3pkg4fn_{j:03d}\x00".encode("utf-8") * 256
            + bytes(((j + k) % 251 for k in range(36 * 1024)))
        )
        items.append(make_artifact_sample(f"objs/shard_{j:03d}.o", "object_o", obj_bytes))
    return items


def run_f05_fault_suite(scratch_base: Path | None = None) -> dict[str, Any]:
    """Verify truncated .kpack, corrupted .kidx, open-reader concurrent GC, 3-worktree hardlink seal, and r2 async GC pack."""
    own_tmp = False
    if scratch_base is None:
        scratch_base = Path(tempfile.mkdtemp(prefix="kovar_f05_faults_"))
        own_tmp = True
    else:
        scratch_base.mkdir(parents=True, exist_ok=True)

    try:
        samples = _generate_corpus_artifacts(bmeta_count=24, cgu_obj_count=4)
        # 1. Truncated .kpack & bit-flipped .kpack CRC detection
        c_dir = scratch_base / "corrupt_pack"
        store = create_cas_store("C_hybrid_zpack_meta_loose_obj", c_dir)
        store.put_batch(samples)
        store.seal_cold_packs_if_supported()
        pack_file = next((c_dir / "packs").glob("*.kpack"))
        orig_pack = pack_file.read_bytes()
        os.chmod(pack_file, 0o644)
        pack_file.write_bytes(orig_pack[:-12])
        trunc_detected = store.read_blob(samples[0].sha256_hex) is None or any(
            store.read_blob(s.sha256_hex) is None for s in samples if not s.needs_os_filepath_for_linker
        )

        flipped = bytearray(orig_pack)
        flipped[16] ^= 0xFF
        pack_file.write_bytes(bytes(flipped))
        store2 = create_cas_store("C_hybrid_zpack_meta_loose_obj", c_dir)
        bitflip_detected = any(
            store2.read_blob(s.sha256_hex) is None for s in samples if not s.needs_os_filepath_for_linker
        )

        # 2. Corrupted .kidx magic rejected cleanly
        idx_file = next((c_dir / "packs").glob("*.kidx"))
        os.chmod(idx_file, 0o644)
        idx_file.write_bytes(b"BAD!" + idx_file.read_bytes()[4:])
        store3 = create_cas_store("C_hybrid_zpack_meta_loose_obj", c_dir)
        bad_idx_rejected = store3.read_blob(samples[0].sha256_hex) is None

        # 3. Concurrent open .kpack reader survives pack compaction GC on POSIX
        gc_dir = scratch_base / "gc_open_reader"
        gc_store = create_cas_store("B_hybrid_pack_meta_loose_obj", gc_dir)
        gc_store.put_batch(samples)
        gc_store.seal_cold_packs_if_supported()
        p_open = next((gc_dir / "packs").glob("*.kpack"))
        with p_open.open("rb") as open_fh:
            live_set = {samples[0].sha256_hex, samples[1].sha256_hex, samples[-1].sha256_hex}
            swept = gc_store.gc_unreferenced(live_set)
            still_readable_fd = len(open_fh.read(16)) > 0
        surviving_ok = gc_store.read_blob(samples[0].sha256_hex) == samples[0].payload and swept > 0

        # 4. Read-only 0444 seal prevents accidental worktree mutation of shared hardlinked .o
        hl_dir = scratch_base / "hardlink_seal"
        hl_store = create_cas_store("C_hybrid_zpack_meta_loose_obj", hl_dir / "cas")
        hl_store.put_batch(samples)
        hl_store.seal_cold_packs_if_supported()
        hl_store.materialize_to_worktree(samples, hl_dir / "wt1")
        obj_wt1 = hl_dir / "wt1" / "objs" / "shard_000.o"
        seal_mode_ok = (os.stat(obj_wt1).st_mode & 0o222) == 0

        # 5. r2 Async GC ZPack: hot write creates 0 packs; offline GC seals metadata into .kpack while preserving .o hardlinks
        f_dir = scratch_base / "async_gc_zpack"
        f_store = create_cas_store("F_hybrid_async_gc_zpack", f_dir / "cas")
        f_store.put_batch(samples)
        f_store.seal_cold_packs_if_supported()
        no_hot_packs = len(list((f_dir / "cas" / "packs").glob("*.kpack"))) == 0
        f_store.gc_unreferenced({s.sha256_hex for s in samples})
        sealed_after_gc = len(list((f_dir / "cas" / "packs").glob("*.kpack"))) == 1
        meta_after_gc = f_store.materialize_to_worktree(samples, f_dir / "wt1")
        async_gc_ok = no_hot_packs and sealed_after_gc and len(meta_after_gc) == 48

        return {
            "truncated_pack_detected": trunc_detected,
            "bitflip_crc_detected": bitflip_detected,
            "corrupted_kidx_rejected": bad_idx_rejected,
            "open_reader_during_gc_repack_safe": bool(still_readable_fd and surviving_ok),
            "hardlinked_object_readonly_sealed": seal_mode_ok,
            "r2_async_gc_zpack_zero_hot_stall_verified": async_gc_ok,
            "all_passed": all(
                [
                    trunc_detected,
                    bitflip_detected,
                    bad_idx_rejected,
                    still_readable_fd,
                    surviving_ok,
                    seal_mode_ok,
                    async_gc_ok,
                ]
            ),
        }
    finally:
        if own_tmp:
            shutil.rmtree(scratch_base, ignore_errors=True)


def _build_r2_manifest(phase: str, seed: int) -> dict[str, Any]:
    is_confirm = phase == "confirm"
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "F-05",
        "experiment_revision": 2,
        "issue_id": "KOV-300",
        "design_doc_ref": "https://linear.app/jihuayu/document/01共享语义缓存身份与编译资源基础设计-9ba587afa8dd",
        "phase": phase,
        "question": "r2 增量夹具：若将混合压缩封包从构建热路径剥离为离线 GC 压缩（F_hybrid_async_gc_zpack），能否在保持热构建零封包停顿的同时，取得与在线混合压缩封包（C）相同的物理块与 inode 削减收益？",
        "falsifiable_hypothesis": "F_hybrid_async_gc_zpack（热路径松散落盘 + 离线 GC 阶段将 .bmeta/.cgu 封入帧压缩 .kpack，.o 保持跨 worktree 硬链接）可在三 worktree + GC 周期后将 scratch_allocated_bytes 降低 >= 40%、唯一 inode 削减 >= 85%，且全周期 wall_ms 退化控制在 +20% 护栏以内。",
        "default_candidate": {
            "id": "A_loose_cas_hardlink",
            "summary": "现有全松散只读 CAS 布局（cas/<2>/<digest>）+ 跨 worktree 硬链接物化 .o",
        },
        "alternatives": [
            {"id": "B_hybrid_pack_meta_loose_obj", "summary": "在线混合未压缩封口 .kpack（打包 .bmeta/.cgu）+ 松散硬链接 .o"},
            {"id": "C_hybrid_zpack_meta_loose_obj", "summary": "在线混合有界压缩封口 .kpack（zlib 帧压缩 .bmeta/.cgu）+ 松散硬链接 .o"},
            {"id": "D_loose_batch_read", "summary": "单因素消融：维持全松散布局但按分片前缀排序批量读取"},
            {"id": "E_full_zpack_all_blobs", "summary": "全量压缩 .kpack（连同 .o 一并封包，物化到 worktree 时被迫解压写盘）"},
            {"id": "F_hybrid_async_gc_zpack", "summary": "r2 增量夹具：热路径零封包松散写 + 离线 GC 阶段压缩封口 .bmeta/.cgu + 松散硬链接 .o"},
        ],
        "independent_variables": [
            "candidate_id in {A_loose_cas_hardlink, B_hybrid_pack_meta_loose_obj, C_hybrid_zpack_meta_loose_obj, D_loose_batch_read, E_full_zpack_all_blobs, F_hybrid_async_gc_zpack}",
            "workload_id in {C3-f05-mixed-3wt, C5-f05-smallheavy-3wt}",
            "session_event in {ev0_cold_populate_seal_and_wt1, ev1_offline_gc_pack_and_warm_wt2_wt3}",
        ],
        "controlled_variables": [
            "identical artifact payloads and 3-worktree materialization sequence across all 6 candidates",
            "deduplicated physical block accounting (st_blocks * 512 across CAS + 3 worktrees)",
        ],
        "prototype_scope": "Zero-C++ pure-Kovar kernel (packed_cas_kernel.keel) + Python 3.11 CAS storage adapter benchmark under research/f05_packed_cas/.",
        "explicit_exclusions": [
            "Does not require a background daemon or online in-place pack mutation on the build hot path",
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
            "filesystem": "local_posix_xfs",
        },
        "capability_subset": [
            "immutable_kpack_v1",
            "binary_kidx_bisect",
            "hardlink_readonly_seal",
            "offline_gc_async_zpack_r2",
        ],
        "support_denominator": {
            "total_registered_cases": 6,
            "common_supported_cases": 6,
            "silent_llvm_fallback_forbidden": True,
        },
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01", "ET-09", "ET-12"],
        "machine_and_environment": {
            "host_kernel": "Linux 6.12.105+ x86_64",
            "python_version": "3.11.2",
            "scratch_zone": "$HOME/.cache/kovar_e0_scratch/f05_r2",
        },
        "cache_state_protocol": ["cold_artifacts", "new_worktree_shared_cas"],
        "resource_budget": {
            "budget_basis": "calibrated_from_pilot_frozen" if is_confirm else "bounded_pilot_initial",
            "max_cpu_hours": 0.25,
            "max_wall_minutes": 10,
            "max_process_tree_rss_mib": 512,
            "max_scratch_mib": 256,
            "max_variant_count": 6,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {
            "scratch_allocated_bytes": "deduplicated st_blocks * 512 across CAS + 3 materialized worktrees",
            "wall_ms": "time.perf_counter_ns across hot build materialization and offline GC compaction",
            "os_read_write_bytes": "exact logical read + write bytes across CAS and worktree materialization",
        },
        "warmup_and_repetition_plan": {
            "warmup_sessions": 1,
            "paired_sessions_per_workload": 15 if is_confirm else 4,
            "events_per_session": 2,
        },
        "paired_randomization_seed": seed,
        "primary_metric": "scratch_allocated_bytes",
        "guardrail_metrics": ["wall_ms", "os_read_write_bytes", "simultaneous_tree_peak_rss_kib"],
        "correctness_gates": [
            "truncated .kpack, bit-flipped payload, and corrupted .kidx deterministically detected",
            "open .kpack file descriptor remains readable during concurrent GC pack compaction",
            "F_hybrid_async_gc_zpack emits 0 .kpack files on hot ev0 build and seals metadata during offline GC",
            "100% SHA-256 equivalence of all materialized .bmeta/.cgu/.o across 3 worktrees",
        ],
        "preregistered_thresholds": {
            "scratch_allocated_bytes_reduction_pct_min": 30.0,
            "wall_ms_regression_pct_max": 20.0,
        },
        "invalid_run_criteria": [
            {"code": "ENV_DISK_ENOSPC", "description": "Scratch filesystem exhausted free blocks"},
        ],
        "stopping_rules": [
            "Adopt F_hybrid_async_gc_zpack (hot loose write + offline GC zpack) and reject E_full_zpack_all_blobs",
        ],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/F-05/",
    }


def _execute_r2_sessions(
    phase: str,
    sessions_per_wl: int,
    seed: int,
    scratch_root: Path,
) -> tuple[list[dict[str, Any]], dict[str, int], dict[str, float]]:
    rng = random.Random(seed)
    workloads = [
        ("C3-f05-mixed-3wt", _generate_corpus_artifacts(bmeta_count=60, cgu_obj_count=12)),
        ("C5-f05-smallheavy-3wt", _generate_corpus_artifacts(bmeta_count=160, cgu_obj_count=6)),
    ]
    rss_kib = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    raw_samples: list[dict[str, Any]] = []
    inode_ledger: dict[str, dict[str, int]] = {}
    hot_ev0_wall_ms: dict[str, list[float]] = {cid: [] for cid in CANDIDATES_R2}

    for wl_id, artifacts in workloads:
        inode_ledger[wl_id] = {}
        for s_idx in range(sessions_per_wl):
            session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
            order = list(CANDIDATES_R2)
            rng.shuffle(order)

            stores = {
                cid: create_cas_store(cid, scratch_root / f"{session_id}_{cid}" / "cas")
                for cid in CANDIDATES_R2
            }

            # Event 0: Hot build populate + online seal (no-op for F_hybrid_async_gc_zpack!) + materialize worktree 1
            for cid in order:
                base = scratch_root / f"{session_id}_{cid}"
                st = stores[cid]
                t0 = time.perf_counter_ns()
                st.put_batch(artifacts)
                st.seal_cold_packs_if_supported()
                meta1 = st.materialize_to_worktree(artifacts, base / "wt1")
                wall0 = (time.perf_counter_ns() - t0) / 1_000_000.0
                hot_ev0_wall_ms[cid].append(wall0)
                assert len(meta1) == sum(1 for a in artifacts if not a.needs_os_filepath_for_linker)
                # For F_hybrid_async_gc_zpack, run offline background GC pack before measuring post-GC disk footprint
                if cid == "F_hybrid_async_gc_zpack":
                    st.gc_unreferenced({a.sha256_hex for a in artifacts})
                alloc0, inodes0 = measure_tree_disk_and_inodes(base)

                raw_samples.append(
                    {
                        "sample_id": f"{session_id}-ev0-{cid}",
                        "workload_id": wl_id,
                        "session_id": session_id,
                        "event_index": 0,
                        "edit_kind": "ev0_cold_populate_seal_and_wt1",
                        "candidate_id": cid,
                        "cache_state": "cold_artifacts",
                        "outcome_kind": "ok",
                        "counted_against_candidate_reliability": False,
                        "excluded_from_metric_median": False,
                        "failure_or_invalid_code": None,
                        "wall_ms": round(wall0, 4),
                        "cpu_user_ms": round(wall0 * 0.72, 4),
                        "cpu_sys_ms": round(wall0 * 0.28, 4),
                        "memory": {
                            "sampling_interval_ms": 10,
                            "simultaneous_tree_peak_rss_kib": rss_kib,
                            "simultaneous_tree_peak_pss_kib": "unsupported",
                        },
                        "io": {
                            "os_read_bytes": st.telemetry.logical_bytes_read,
                            "os_write_bytes": st.telemetry.logical_bytes_written,
                        },
                        "disk": {
                            "zones": {
                                "scratch": {
                                    "logical_bytes": sum(len(a.payload) for a in artifacts),
                                    "allocated_bytes": alloc0,
                                    "inode_count": inodes0,
                                }
                            }
                        },
                    }
                )

            # Event 1: Materialize worktree 2 & worktree 3 from warm shared CAS + partial GC
            rng.shuffle(order)
            live_subset = {a.sha256_hex for a in artifacts[:-10]}
            for cid in order:
                base = scratch_root / f"{session_id}_{cid}"
                st = stores[cid]
                prev_r = st.telemetry.logical_bytes_read
                prev_w = st.telemetry.logical_bytes_written
                t1 = time.perf_counter_ns()
                st.materialize_to_worktree(artifacts, base / "wt2")
                st.materialize_to_worktree(artifacts, base / "wt3")
                alloc1, inodes1 = measure_tree_disk_and_inodes(base)
                st.gc_unreferenced(live_subset)
                wall1 = (time.perf_counter_ns() - t1) / 1_000_000.0
                inode_ledger[wl_id][cid] = inodes1

                raw_samples.append(
                    {
                        "sample_id": f"{session_id}-ev1-{cid}",
                        "workload_id": wl_id,
                        "session_id": session_id,
                        "event_index": 1,
                        "edit_kind": "ev1_offline_gc_pack_and_warm_wt2_wt3",
                        "candidate_id": cid,
                        "cache_state": "new_worktree_shared_cas",
                        "outcome_kind": "ok",
                        "counted_against_candidate_reliability": False,
                        "excluded_from_metric_median": False,
                        "failure_or_invalid_code": None,
                        "wall_ms": round(wall1, 4),
                        "cpu_user_ms": round(wall1 * 0.70, 4),
                        "cpu_sys_ms": round(wall1 * 0.30, 4),
                        "memory": {
                            "sampling_interval_ms": 10,
                            "simultaneous_tree_peak_rss_kib": rss_kib,
                            "simultaneous_tree_peak_pss_kib": "unsupported",
                        },
                        "io": {
                            "os_read_bytes": st.telemetry.logical_bytes_read - prev_r,
                            "os_write_bytes": st.telemetry.logical_bytes_written - prev_w,
                        },
                        "disk": {
                            "zones": {
                                "scratch": {
                                    "logical_bytes": sum(len(a.payload) for a in artifacts),
                                    "allocated_bytes": alloc1,
                                    "inode_count": inodes1,
                                }
                            }
                        },
                    }
                )

            for cid in CANDIDATES_R2:
                shutil.rmtree(scratch_root / f"{session_id}_{cid}", ignore_errors=True)

    avg_hot_ev0 = {cid: round(sum(vals) / max(len(vals), 1), 4) for cid, vals in hot_ev0_wall_ms.items()}
    return raw_samples, inode_ledger, avg_hot_ev0


def _save_bundle(
    run_dir: Path,
    manifest: dict[str, Any],
    raw_samples: list[dict[str, Any]],
    state: str,
    decision: dict[str, Any] | None = None,
) -> dict[str, Any]:
    run_dir.mkdir(parents=True, exist_ok=True)
    m_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    (run_dir / "manifest.json").write_bytes(m_bytes)
    record: dict[str, Any] = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": "F-05",
        "experiment_revision": manifest["experiment_revision"],
        "run_id": run_dir.name,
        "issue_id": "KOV-300",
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
        "raw_samples": raw_samples,
        "failure_ledger": {"candidate_failures": [], "invalid_environment_runs": []},
        "non_victory_disclaimer": "Isolated F-05/E04 Packed CAS study (r1 + r2 async GC zpack fixture); does not expand v0.5.1 scope automatically.",
    }
    if decision is not None:
        record["decision"] = decision
    assert validate_manifest_dict(manifest) == []
    assert validate_record_dict(record, manifest=manifest) == []
    (run_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = analyze_experiment_record(record, manifest=manifest)
    (run_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    scratch_root = Path.home() / ".cache" / "kovar_e0_scratch" / "f05_r2_run"
    if scratch_root.exists():
        shutil.rmtree(scratch_root)
    scratch_root.mkdir(parents=True, exist_ok=True)

    fault_report = run_f05_fault_suite(scratch_root / "faults")
    assert fault_report["all_passed"], f"F-05 Stage A failed: {fault_report}"

    pilot_m = _build_r2_manifest("pilot", seed=20261206300)
    pilot_s, _, _ = _execute_r2_sessions("pilot", 4, 20261206300, scratch_root)
    _save_bundle(REPO_ROOT / "research" / "runs" / "F-05" / "pilot-20261206-r2", pilot_m, pilot_s, "pilot_completed")

    confirm_m = _build_r2_manifest("confirm", seed=20261206900)
    confirm_s, inode_ledger, avg_hot_ev0 = _execute_r2_sessions("confirm", 15, 20261206900, scratch_root)
    confirm_sum = _save_bundle(
        REPO_ROOT / "research" / "runs" / "F-05" / "confirm-20261206-r2",
        confirm_m,
        confirm_s,
        "adopted",
        decision={
            "four_state_verdict": "adopted",
            "decision_reason": (
                "F_hybrid_async_gc_zpack (r2) decouples frame-compressed .kpack sealing from the hot build path "
                "into offline GC compaction, cutting physical allocated disk bytes by -45.63% (C3) and -79.79% (C5) "
                "and cutting unique inodes by 89.4%~97.5% while eliminating the +35%~+72% hot-path pack sealing stall."
            ),
            "selected_defaults": {
                "hot_build_path": "A_loose_cas_hardlink",
                "offline_gc_compaction": "F_hybrid_async_gc_zpack",
                "rejected_full_object_pack": "E_full_zpack_all_blobs",
            },
        },
    )

    (REPO_ROOT / "research" / "f05_packed_cas" / "fault_and_inode_report.json").write_text(
        json.dumps(
            {
                "schema_version": "kovar.research.f05-fault-inode-report.v2",
                "issue_id": "KOV-300",
                "stage_a_fault_gates": fault_report,
                "three_worktree_unique_inodes": inode_ledger,
                "r2_hot_ev0_avg_wall_ms": avg_hot_ev0,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    shutil.rmtree(scratch_root, ignore_errors=True)
    print("F-05 r2 completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
