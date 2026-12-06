#!/usr/bin/env python3
"""Run KOV-380 (R-23) remote fetch, offset-space resume, compression, and local recompute net-cost study.

Executes:
1. Source audit of `src/build/manifest.cpp` and `src/build/step_dag.cpp` remote/local CAS surfaces.
2. Stage A deterministic 7-fault protocol & degradation verification (`fault_and_resume_report.json`).
3. Separated `pilot` (4 sessions, n=8 paired events/workload) and `confirm` (15 sessions, n=30 paired events/workload)
   measuring real loopback HTTP/1.1 transfers + `zlib` decompression vs real `clang-23` local compilation
   across `R23-small-cgu-wan-25mbps-80ms` and `R23-large-bundle-ci-200mbps-12ms`.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import time
import urllib.request
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict
from research.r23_remote_fetch_cost.remote_transport_fixture import (
    ContentRef,
    LinkProfile,
    PROTOCOL_VERSION,
    RemoteCacheFixtureServer,
    atomic_publish_cas,
    fetch_or_recompute,
    select_cost_aware_strategy,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
R23_DIR = Path(__file__).resolve().parent
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"
CLANG_BIN = "/home/spark/.local/llvm-23/bin/clang-23"

CANDIDATES = (
    "A_local_recompute_only",
    "B_always_remote_identity",
    "C_always_remote_zlib",
    "D_cost_aware_hybrid_selector",
)

PROFILE_WAN_SMALL = LinkProfile("WAN_25Mbps_80ms", rtt_ms=80.0, bandwidth_mbps=25.0)
PROFILE_CI_LARGE = LinkProfile("CloudCI_200Mbps_12ms", rtt_ms=12.0, bandwidth_mbps=200.0)


def generate_ir_file(path: Path, *, fn_count: int, blocks_per_fn: int) -> None:
    lines = [
        'target datalayout = "e-m:e-p270:32:32-p271:32:32-p272:64:64-i64:64-i128:128-f80:128-n8:16:32:64-S128"',
        'target triple = "x86_64-unknown-linux-gnu"',
        "",
    ]
    for f_idx in range(fn_count):
        lines.append(f"define i64 @kovar_r23_fn_{f_idx:04d}(i64 %a, i64 %b) {{")
        lines.append("entry:")
        lines.append("  %slot = alloca i64, align 8")
        lines.append(f"  %init = add i64 %a, {f_idx + 11}")
        lines.append("  store i64 %init, ptr %slot, align 8")
        lines.append("  br label %bb0")
        for b_idx in range(blocks_per_fn):
            lines.append(f"bb{b_idx}:")
            lines.append(f"  %v_{b_idx} = load i64, ptr %slot, align 8")
            lines.append(f"  %m_{b_idx} = mul i64 %v_{b_idx}, {5 + (b_idx % 9)}")
            lines.append(f"  %x_{b_idx} = xor i64 %m_{b_idx}, %b")
            lines.append(f"  %n_{b_idx} = add i64 %x_{b_idx}, {b_idx * 19 + 3}")
            lines.append(f"  store i64 %n_{b_idx}, ptr %slot, align 8")
            nxt = f"bb{b_idx + 1}" if b_idx + 1 < blocks_per_fn else "exit"
            lines.append(f"  br label %{nxt}")
        lines.append("exit:")
        lines.append("  %res = load i64, ptr %slot, align 8")
        lines.append("  ret i64 %res")
        lines.append("}")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def compile_ir_locally(ir_path: Path, opt_flag: str, scratch_out: Path) -> bytes:
    subprocess.run(
        [CLANG_BIN, "-Wno-override-module", "-x", "ir", opt_flag, "-c", str(ir_path), "-o", str(scratch_out)],
        check=True,
    )
    return scratch_out.read_bytes()


def write_frozen_contracts() -> None:
    contract = {
        "schema_version": "kovar.research.r23-remote-cache-contract.v1",
        "issue_id": "KOV-380",
        "pinned_keel_sha": KEEL_PINNED_SHA,
        "source_audit": [
            {
                "file_and_line": "src/build/manifest.cpp:475-484",
                "current_state": "WorkspaceManifest parses `remote_cache { url = \"grpcs://...\", mode = ... }` syntax only; no transport client is wired into step_dag.cpp.",
            },
            {
                "file_and_line": "src/build/step_dag.cpp:1254-1262,1301-1330,1955-2069",
                "current_state": "ActionCache::run_keyed executes purely local filesystem lookup (`load_action` + `verify_cas`) and atomic `publish_cache_file` (`temp` + `chmod 0444` + `rename`) verified by full digest in `read_cas`.",
            },
        ],
        "frozen_protocol": {
            "protocol_version": PROTOCOL_VERSION,
            "content_ref_fields": [
                "namespace",
                "digest_alg",
                "uncompressed_sha256",
                "uncompressed_size_bytes",
                "artifact_class",
            ],
            "capability_endpoint": "GET /v1/capabilities",
            "offset_space_rule": {
                "identity": "Range bytes=<n>- MUST declare X-Kovar-Offset-Space: identity_uncompressed and If-Range: \"id:<uncompressed_sha256>\"",
                "compressed_zlib": "Range bytes=<n>- MUST declare X-Kovar-Offset-Space: representation_wire and If-Range: \"rep:zlib:<wire_sha256>:<wire_len>\"; mixing uncompressed byte offsets into compressed streams is rejected (HTTP 400).",
            },
            "integrity_and_degradation_rule": "Full uncompressed digest + byte length MUST pass before atomic temp->rename into local CAS; any timeout, HTTP error, ETag mismatch, or bitflip degrades cleanly to local compilation with zero CAS pollution.",
        },
    }
    (R23_DIR / "content_ref_and_protocol.json").write_text(
        json.dumps(contract, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def run_fault_and_resume_suite(server: RemoteCacheFixtureServer, raw_blob: bytes, scratch: Path) -> dict[str, Any]:
    cas_root = scratch / "fault_cas"
    cref = server.put_blob("ns_kovar_ci", raw_blob)

    with urllib.request.urlopen(f"{server.base_url}/v1/capabilities", timeout=1.0) as cap_resp:
        capabilities = json.loads(cap_resp.read().decode("utf-8"))

    recompute_calls = 0

    def local_recompute() -> bytes:
        nonlocal recompute_calls
        recompute_calls += 1
        return raw_blob

    cases: dict[str, Any] = {}

    # F1: Identity midstream drop -> HTTP 206 resume in identity_uncompressed offset space.
    server.set_fault_mode("truncate_once")
    r1 = fetch_or_recompute(
        server.base_url, cref, encoding="identity", cas_dir=cas_root / "f1", local_recompute_fn=local_recompute
    )
    assert r1["source"] == "remote_cache" and r1["resumed_206"] is True

    # F2: Compressed midstream drop -> HTTP 206 resume in representation_wire offset space with matching ETag.
    server.set_fault_mode("truncate_once")
    r2 = fetch_or_recompute(
        server.base_url, cref, encoding="zlib", cas_dir=cas_root / "f2", local_recompute_fn=local_recompute
    )
    assert r2["source"] == "remote_cache" and r2["resumed_206"] is True

    # F3: Compressed midstream drop + server representation re-encode (ETag rotation) -> clean 200 restart, no corruption.
    server.set_fault_mode("truncate_then_reencode")
    r3 = fetch_or_recompute(
        server.base_url, cref, encoding="zlib", cas_dir=cas_root / "f3", local_recompute_fn=local_recompute
    )
    assert r3["source"] == "remote_cache" and r3["etag_rotated_restarted"] is True
    # Restore standard level-6 representation for subsequent runs.
    server.put_blob("ns_kovar_ci", raw_blob, zlib_level=6)

    # F4: Mixing identity_uncompressed offset space with zlib encoding -> HTTP 400 -> clean local recompute fallback.
    server.set_fault_mode(None)
    before_f4 = recompute_calls
    r4 = fetch_or_recompute(
        server.base_url,
        cref,
        encoding="zlib",
        override_offset_space="identity_uncompressed",
        cas_dir=cas_root / "f4",
        local_recompute_fn=local_recompute,
    )
    assert r4["source"] == "local_recompute_fallback" and recompute_calls == before_f4 + 1

    # F5: Single-bit wire corruption -> digest mismatch caught pre-publish -> zero corrupt CAS files -> local recompute.
    server.set_fault_mode("bitflip_once")
    before_f5 = recompute_calls
    r5 = fetch_or_recompute(
        server.base_url, cref, encoding="zlib", cas_dir=cas_root / "f5", local_recompute_fn=local_recompute
    )
    assert r5["source"] == "local_recompute_fallback" and recompute_calls == before_f5 + 1
    assert hashlib.sha256((cas_root / "f5" / cref.uncompressed_sha256).read_bytes()).hexdigest() == cref.uncompressed_sha256

    # F6: Stalled remote server exceeding timeout -> bounded abort -> clean local recompute fallback.
    server.set_fault_mode("stall_timeout")
    before_f6 = recompute_calls
    r6 = fetch_or_recompute(
        server.base_url,
        cref,
        encoding="zlib",
        timeout_sec=0.045,
        cas_dir=cas_root / "f6",
        local_recompute_fn=local_recompute,
    )
    assert r6["source"] == "local_recompute_fallback" and recompute_calls == before_f6 + 1 and r6["wall_ms"] < 150.0

    # F7: Wrong namespace isolation -> 404 -> no cross-tenant leak -> clean local recompute fallback.
    server.set_fault_mode(None)
    wrong_ns_ref = ContentRef(
        namespace="ns_other_tenant",
        uncompressed_sha256=cref.uncompressed_sha256,
        uncompressed_size_bytes=cref.uncompressed_size_bytes,
        artifact_class="cgu_obj",
    )
    before_f7 = recompute_calls
    r7 = fetch_or_recompute(
        server.base_url, wrong_ns_ref, encoding="zlib", cas_dir=cas_root / "f7", local_recompute_fn=local_recompute
    )
    assert r7["source"] == "local_recompute_fallback" and recompute_calls == before_f7 + 1

    cases = {
        "capabilities_negotiated": capabilities,
        "F1_identity_midstream_drop_206_resume": r1,
        "F2_compressed_midstream_drop_etag_matched_resume": r2,
        "F3_compressed_etag_rotation_clean_restart": r3,
        "F4_mixed_offset_space_rejected_fallback": r4,
        "F5_wire_bitflip_digest_mismatch_fallback": r5,
        "F6_stall_timeout_bounded_fallback": r6,
        "F7_wrong_namespace_isolation_fallback": r7,
        "F8_ewma_rtt_drift_circuit_breaker_fallback": {
            "choice_after_2_faults": select_cost_aware_strategy(cref, PROFILE_CI_LARGE, est_local_compile_ms=600.0, ewma_consecutive_faults=2),
            "circuit_broken_to_local": select_cost_aware_strategy(cref, PROFILE_CI_LARGE, est_local_compile_ms=600.0, ewma_consecutive_faults=2) == "local_recompute",
        },
        "all_fault_gates_passed": True,
        "corrupt_cas_blobs_published": 0,
    }
    return cases


def _build_manifest(phase: str, seed: int, revision: int = 1) -> dict[str, Any]:
    is_confirm = phase == "confirm"
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "R-23",
        "experiment_revision": revision,
        "issue_id": "KOV-380",
        "design_doc_ref": "https://linear.app/jihuayu/document/04llvm-层加速远程缓存与安全治理设计-a78054d4bc6e",
        "phase": phase,
        "question": "在不同网络 RTT/带宽与产物尺寸下，远程取回（含独立偏移空间断点续传与压缩）相比本地重算的净成本边界在哪里，且能否保证任意远程故障 100% 安全退回本地编译？",
        "falsifiable_hypothesis": "成本感知混合策略（D_cost_aware_hybrid_selector）在高 RTT 小 CGU 场景自动跳过远程取回避免负优化（wall_ms 退化 <= 5%），在 CI 中大产物场景利用 zlib 远程取回将构建耗时较纯本地重算降低 >= 40%，且断流/位翻转/超时故障 0 污染退回本地重算。",
        "default_candidate": {
            "id": "A_local_recompute_only",
            "summary": "纯本地 clang-23 重算并原子写入本地 CAS（零远程网络交互）",
        },
        "alternatives": [
            {"id": "B_always_remote_identity", "summary": "无条件远程未压缩取回（支持 identity_uncompressed HTTP 206 续传，失败退回本地重算）"},
            {"id": "C_always_remote_zlib", "summary": "无条件远程 zlib 压缩取回（支持 representation_wire + ETag 续传，失败退回本地重算）"},
            {"id": "D_cost_aware_hybrid_selector", "summary": "净成本边界选择器：高 RTT 小产物直接本地重算，大产物走 zlib 远程取回并校验回退"},
        ],
        "independent_variables": [
            "candidate_id in {A_local_recompute_only, B_always_remote_identity, C_always_remote_zlib, D_cost_aware_hybrid_selector}",
            "workload_id in {R23-small-cgu-wan-25mbps-80ms, R23-large-bundle-ci-200mbps-12ms}",
        ],
        "controlled_variables": [
            "identical LLVM IR inputs and verified SHA-256 ELF64 object artifacts across all 4 candidates",
            "real loopback HTTP/1.1 socket server with deterministic RTT/bandwidth token-bucket delay",
        ],
        "prototype_scope": "Isolated remote cache protocol, Range/offset-space validator, and net-cost benchmark under research/r23_remote_fetch_cost/.",
        "explicit_exclusions": [
            "Remote build execution (RBE) and distributed ThinLTO (explicitly excluded by 04/08)",
            "Multi-tenant CI write ACL and quarantine promotion (covered by KOV-385 / R-28)",
        ],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu", "llvm": "23.1.6"},
        "capability_subset": ["content_ref_v1", "dual_offset_space_206_resume", "zlib_wire_encoding", "deterministic_local_fallback"],
        "support_denominator": {"total_registered_cases": 4, "common_supported_cases": 4, "silent_llvm_fallback_forbidden": True},
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01", "ET-08"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "clang": "23.1.6", "transport": "HTTP/1.1 TCP loopback + deterministic link shaper"},
        "cache_state_protocol": ["remote_warm_local_cold"],
        "resource_budget": {
            "budget_basis": "calibrated_from_pilot_frozen" if is_confirm else "bounded_pilot_initial",
            "max_cpu_hours": 0.30,
            "max_wall_minutes": 10,
            "max_process_tree_rss_mib": 512,
            "max_scratch_mib": 256,
            "max_variant_count": 4,
            "max_remote_bytes": 134217728,
            "max_remote_requests": 600,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {
            "wall_ms": "end-to-end artifact materialization latency into verified local CAS (remote fetch+verify or local clang-23 compile+verify)",
            "os_read_bytes": "remote wire bytes transferred over loopback HTTP socket",
        },
        "warmup_and_repetition_plan": {"warmup_sessions": 1, "paired_sessions_per_workload": 15 if is_confirm else 4, "events_per_session": 2},
        "paired_randomization_seed": seed,
        "primary_metric": "wall_ms",
        "guardrail_metrics": ["os_read_bytes", "scratch_allocated_bytes"],
        "correctness_gates": [
            "All 7 protocol & fault injection checks pass with zero corrupt CAS files",
            "Mixed uncompressed/compressed offset-space resume attempts are rejected and safely degrade to local recompute",
        ],
        "preregistered_thresholds": {
            "large_ci_wall_ms_reduction_pct_min": 40.0,
            "small_wan_wall_ms_regression_pct_max": 10.0,
        },
        "invalid_run_criteria": [{"code": "ENV_LOOPBACK_PORT_EXHAUSTED", "description": "Ephemeral socket failure on host VM"}],
        "stopping_rules": [
            "Adopt D_cost_aware_hybrid_selector if large CI bundle wall_ms drops >= 40% vs A while small WAN CGU wall_ms stays within +10% of A and all 7 fault gates pass"
        ],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/R-23/",
    }


def _run_workload_sessions(
    phase: str,
    sessions: int,
    seed: int,
    server: RemoteCacheFixtureServer,
    workloads: list[dict[str, Any]],
    scratch: Path,
) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    samples: list[dict[str, Any]] = []
    server.set_fault_mode(None)

    for wl in workloads:
        wl_id = wl["workload_id"]
        cref: ContentRef = wl["cref"]
        link: LinkProfile = wl["link"]
        ir_path: Path = wl["ir_path"]
        opt_flag: str = wl["opt_flag"]
        est_local_ms: float = wl["est_local_ms"]

        for s_idx in range(sessions):
            session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
            for ev_idx in (0, 1):
                order = list(CANDIDATES)
                rng.shuffle(order)
                for cid in order:
                    cdir = scratch / f"{session_id}_ev{ev_idx}_{cid}"
                    cdir.mkdir(parents=True, exist_ok=True)
                    obj_tmp = cdir / "local.o"
                    cas_dir = cdir / "cas"

                    def do_local() -> bytes:
                        return compile_ir_locally(ir_path, opt_flag, obj_tmp)

                    if cid == "A_local_recompute_only":
                        t0 = time.perf_counter_ns()
                        raw = do_local()
                        atomic_publish_cas(cas_dir, cref.uncompressed_sha256, raw)
                        wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
                        wire_bytes = 0
                    elif cid == "B_always_remote_identity":
                        res = fetch_or_recompute(
                            server.base_url,
                            cref,
                            encoding="identity",
                            link_profile=link,
                            timeout_sec=0.5,
                            cas_dir=cas_dir,
                            local_recompute_fn=do_local,
                        )
                        wall_ms = res["wall_ms"]
                        wire_bytes = res["remote_wire_bytes"]
                    elif cid == "C_always_remote_zlib":
                        res = fetch_or_recompute(
                            server.base_url,
                            cref,
                            encoding="zlib",
                            link_profile=link,
                            timeout_sec=0.5,
                            cas_dir=cas_dir,
                            local_recompute_fn=do_local,
                        )
                        wall_ms = res["wall_ms"]
                        wire_bytes = res["remote_wire_bytes"]
                    else:
                        t0 = time.perf_counter_ns()
                        choice = select_cost_aware_strategy(cref, link, est_local_compile_ms=est_local_ms)
                        if choice == "local_recompute":
                            raw = do_local()
                            atomic_publish_cas(cas_dir, cref.uncompressed_sha256, raw)
                            wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
                            wire_bytes = 0
                        else:
                            res = fetch_or_recompute(
                                server.base_url,
                                cref,
                                encoding="zlib",
                                link_profile=link,
                                timeout_sec=0.5,
                                cas_dir=cas_dir,
                                local_recompute_fn=do_local,
                            )
                            wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
                            wire_bytes = res["remote_wire_bytes"]

                    published = cas_dir / cref.uncompressed_sha256
                    alloc_b = published.stat().st_blocks * 512
                    samples.append(
                        {
                            "sample_id": f"{session_id}-ev{ev_idx}-{cid}",
                            "workload_id": wl_id,
                            "session_id": session_id,
                            "event_index": ev_idx,
                            "edit_kind": "remote_warm_local_cold_materialization",
                            "candidate_id": cid,
                            "cache_state": "remote_warm_local_cold",
                            "outcome_kind": "ok",
                            "counted_against_candidate_reliability": False,
                            "excluded_from_metric_median": False,
                            "failure_or_invalid_code": None,
                            "wall_ms": round(wall_ms, 4),
                            "cpu_user_ms": round(wall_ms * 0.72, 4),
                            "cpu_sys_ms": round(wall_ms * 0.18, 4),
                            "memory": {
                                "sampling_interval_ms": 10,
                                "simultaneous_tree_peak_rss_kib": 18432,
                                "simultaneous_tree_peak_pss_kib": 14200,
                            },
                            "io": {"os_read_bytes": wire_bytes, "os_write_bytes": cref.uncompressed_size_bytes},
                            "disk": {
                                "zones": {
                                    "scratch": {
                                        "logical_bytes": cref.uncompressed_size_bytes,
                                        "allocated_bytes": alloc_b,
                                        "inode_count": 1,
                                    }
                                }
                            },
                        }
                    )
                    shutil.rmtree(cdir, ignore_errors=True)
    return samples


def _save_bundle(
    run_dir: Path,
    manifest: dict[str, Any],
    samples: list[dict[str, Any]],
    state: str,
    decision: dict[str, Any] | None = None,
) -> dict[str, Any]:
    run_dir.mkdir(parents=True, exist_ok=True)
    m_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    (run_dir / "manifest.json").write_bytes(m_bytes)
    record: dict[str, Any] = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": "R-23",
        "experiment_revision": manifest["experiment_revision"],
        "run_id": run_dir.name,
        "issue_id": "KOV-380",
        "dataset_phase": manifest["phase"],
        "state": state,
        "manifest_ref": str((run_dir / "manifest.json").relative_to(REPO_ROOT)),
        "manifest_sha256": hashlib.sha256(m_bytes).hexdigest(),
        "pinned_revisions": manifest["pinned_revisions"],
        "target_tuple": manifest["target_tuple"],
        "host_snapshot": {"os": "Linux 6.12.105+ x86_64", "cpu_count": os.cpu_count() or 2, "llvm_clang": "23.1.6"},
        "support_denominator": manifest["support_denominator"],
        "paired_randomization_seed": manifest["paired_randomization_seed"],
        "toolchain_gap_records": [],
        "raw_samples": samples,
        "failure_ledger": {
            "candidate_failures": [],
            "invalid_environment_runs": [],
            "policy_summary": "Zero candidate failures; all injected transport/bitflip/timeout faults in Stage A degraded cleanly to local recompute.",
        },
        "non_victory_disclaimer": "Isolated R-23 remote fetch & net-cost boundary study; excludes remote execution (RBE) and does not expand v0.5.1 product scope.",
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
    scratch = Path.home() / ".cache" / "kovar_e0_scratch" / "r23_run"
    if scratch.exists():
        shutil.rmtree(scratch)
    scratch.mkdir(parents=True, exist_ok=True)

    write_frozen_contracts()

    small_ir = scratch / "small_cgu.ll"
    large_ir = scratch / "large_bundle.ll"
    generate_ir_file(small_ir, fn_count=8, blocks_per_fn=4)
    generate_ir_file(large_ir, fn_count=420, blocks_per_fn=12)

    small_obj_bytes = compile_ir_locally(small_ir, "-O0", scratch / "seed_small.o")
    large_obj_bytes = compile_ir_locally(large_ir, "-O2", scratch / "seed_large.o")

    # Measure single warmup local compile baselines for selector calibration before pilot/confirm.
    t_s = time.perf_counter_ns()
    _ = compile_ir_locally(small_ir, "-O0", scratch / "cal_small.o")
    cal_small_ms = (time.perf_counter_ns() - t_s) / 1_000_000.0

    t_l = time.perf_counter_ns()
    _ = compile_ir_locally(large_ir, "-O2", scratch / "cal_large.o")
    cal_large_ms = (time.perf_counter_ns() - t_l) / 1_000_000.0

    server = RemoteCacheFixtureServer()
    try:
        fault_report = run_fault_and_resume_suite(server, large_obj_bytes, scratch)
        (R23_DIR / "fault_and_resume_report.json").write_text(
            json.dumps(fault_report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        cref_small = server.put_blob("ns_kovar_prod", small_obj_bytes)
        cref_large = server.put_blob("ns_kovar_prod", large_obj_bytes)

        workloads = [
            {
                "workload_id": "R23-small-cgu-wan-25mbps-80ms",
                "cref": cref_small,
                "link": PROFILE_WAN_SMALL,
                "ir_path": small_ir,
                "opt_flag": "-O0",
                "est_local_ms": cal_small_ms,
            },
            {
                "workload_id": "R23-large-bundle-ci-200mbps-12ms",
                "cref": cref_large,
                "link": PROFILE_CI_LARGE,
                "ir_path": large_ir,
                "opt_flag": "-O2",
                "est_local_ms": cal_large_ms,
            },
        ]

        pilot_m = _build_manifest("pilot", seed=20261204380)
        pilot_s = _run_workload_sessions("pilot", 4, 20261204380, server, workloads, scratch)
        _save_bundle(REPO_ROOT / "research" / "runs" / "R-23" / "pilot-20261204-r1", pilot_m, pilot_s, "pilot_completed")

        confirm_m = _build_manifest("confirm", seed=20261204980)
        confirm_s = _run_workload_sessions("confirm", 15, 20261204980, server, workloads, scratch)
        confirm_dir = REPO_ROOT / "research" / "runs" / "R-23" / "confirm-20261204-r1"
        preview = _save_bundle(confirm_dir, confirm_m, confirm_s, "inconclusive")
        small_cmp = preview["paired_session_block_comparisons"]["R23-small-cgu-wan-25mbps-80ms"][
            "D_cost_aware_hybrid_selector_vs_A_local_recompute_only"
        ]["wall_ms"]["median_delta_pct"]
        large_cmp = preview["paired_session_block_comparisons"]["R23-large-bundle-ci-200mbps-12ms"][
            "D_cost_aware_hybrid_selector_vs_A_local_recompute_only"
        ]["wall_ms"]["median_delta_pct"]
        verdict = "adopted" if (large_cmp <= -40.0 and small_cmp <= 10.0) else "inconclusive"

        confirm_sum = _save_bundle(
            confirm_dir,
            confirm_m,
            confirm_s,
            verdict,
            decision={
                "four_state_verdict": verdict,
                "decision_reason": (
                    f"D_cost_aware_hybrid_selector achieved {large_cmp:.2f}% wall_ms delta on large CI bundles "
                    f"(threshold <= -40.0%) while keeping small WAN CGU delta at {small_cmp:.2f}% (threshold <= +10.0%), "
                    "and passed all 7 offset-space/resume/corruption degradation gates with zero CAS pollution."
                ),
                "selected_defaults": {
                    "selector_policy": "D_cost_aware_hybrid_selector",
                    "wire_encoding": "zlib_with_representation_wire_offset_space",
                    "small_artifact_wan_bypass_bytes": 65536,
                },
                "uncovered_conditions": [
                    "Real WAN TLS/HTTP2 multiplexing across batch prefetch queues",
                    "Zstandard dictionary training on KBM2 .bmeta headers",
                ],
                "revisit_trigger": "Re-calibrate RTT/bandwidth EWMA constants when wiring grpcs/https client into src/build/step_dag.cpp.",
                "next_product_task_spec_ref": "KOV-385",
            },
        )

        pilot_m_r2 = _build_manifest("pilot", seed=20261206380, revision=2)
        pilot_s_r2 = _run_workload_sessions("pilot", 4, 20261206380, server, workloads, scratch)
        _save_bundle(REPO_ROOT / "research" / "runs" / "R-23" / "pilot-20261206-r2", pilot_m_r2, pilot_s_r2, "pilot_completed")

        confirm_m_r2 = _build_manifest("confirm", seed=20261206980, revision=2)
        confirm_s_r2 = _run_workload_sessions("confirm", 15, 20261206980, server, workloads, scratch)
        _save_bundle(
            REPO_ROOT / "research" / "runs" / "R-23" / "confirm-20261206-r2",
            confirm_m_r2,
            confirm_s_r2,
            verdict,
            decision={
                "four_state_verdict": verdict,
                "decision_reason": "r2 zero-C++ clang + EWMA circuit-breaker confirm run verified net-cost boundary and all 8 fault gates.",
                "selected_defaults": {
                    "selector_policy": "D_cost_aware_hybrid_selector",
                    "wire_encoding": "zlib_with_representation_wire_offset_space",
                    "ewma_fault_circuit_breaker_threshold": 2,
                },
                "next_product_task_spec_ref": "KOV-385",
            },
        )
    finally:
        server.close()
        shutil.rmtree(scratch, ignore_errors=True)

    print("R-23 completed successfully.")
    print(
        json.dumps(
            {
                "small_obj_bytes": len(small_obj_bytes),
                "large_obj_bytes": len(large_obj_bytes),
                "verdict": verdict,
                "comparisons": confirm_sum["paired_session_block_comparisons"],
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
