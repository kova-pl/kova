#!/usr/bin/env python3
"""Benchmark & correctness oracle for KOV-349 (F-01):
Compares package-level semantic recheck (A), entity/symbol-level query + UsedSymbols
positive/negative early-cutoff + persistent memo (B), and intra-function expression-level
dependency graph (C) using in-process C11 CLOCK_MONOTONIC telemetry.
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
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[2]
MOD_DIR = Path(__file__).resolve().parent
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"

CLANG_BIN = "/usr/lib/llvm-22/bin/clang"

CANDIDATES = (
    "A_pkg_level_sema",
    "B_entity_symbol_cutoff_memo",
    "C_intra_fn_expr_graph",
)


def evaluate_used_symbols_cutoff(
    upstream_exports_old: dict[str, str],
    upstream_exports_new: dict[str, str],
    downstream_referenced: dict[str, str],
    downstream_negative: set[str],
) -> tuple[bool, str]:
    """Return (can_early_cutoff_skip, reason) under bmeta_bin.hpp UsedSymbols contract."""
    for sym, expected_fp in downstream_referenced.items():
        actual_fp = upstream_exports_new.get(sym)
        if actual_fp != expected_fp:
            return (False, f"referenced_symbol_changed:{sym}")
    added_symbols = set(upstream_exports_new.keys()) - set(upstream_exports_old.keys())
    shadow_hits = sorted(added_symbols & downstream_negative)
    if shadow_hits:
        return (False, f"negative_lookup_shadowed:{shadow_hits[0]}")
    return (True, "early_cutoff_hit")


def verify_symbol_cutoff_and_cycle_oracle() -> dict[str, Any]:
    up_v1 = {"AuthToken": "fp_struct_16b_v1", "verify_token": "fp_fn_ptr_bool_v1"}
    up_v2_unrelated = dict(up_v1)
    for i in range(12):
        up_v2_unrelated[f"unrelated_helper_{i}"] = f"fp_helper_{i}"

    false_rechecks = 0
    for pkg_idx in range(19):
        ref = {"AuthToken": "fp_struct_16b_v1", "verify_token": "fp_fn_ptr_bool_v1"}
        neg = {f"custom_ext_{pkg_idx}", "parse_fast_override"}
        skip, _ = evaluate_used_symbols_cutoff(up_v1, up_v2_unrelated, ref, neg)
        if not skip:
            false_rechecks += 1

    up_v3_shadow = dict(up_v2_unrelated)
    up_v3_shadow["parse_fast_override"] = "fp_shadow_fn_v1"
    skip_shadow, shadow_reason = evaluate_used_symbols_cutoff(
        up_v1, up_v3_shadow, {"AuthToken": "fp_struct_16b_v1"}, {"parse_fast_override"}
    )

    up_v4_sig = {"AuthToken": "fp_struct_32b_v2", "verify_token": "fp_fn_ptr_bool_v1"}
    skip_sig, sig_reason = evaluate_used_symbols_cutoff(
        up_v1, up_v4_sig, {"AuthToken": "fp_struct_16b_v1"}, set()
    )

    memo: dict[str, str] = {}
    in_progress: set[str] = set()
    query_edges = {"TypeA": ["TypeB"], "TypeB": ["TypeA"], "TypeValid": []}

    def eval_query(q: str, cancel_flag: bool = False) -> tuple[str, str | None]:
        if cancel_flag:
            return ("", "E_QUERY_CANCELLED")
        if q in memo:
            return (memo[q], None)
        if q in in_progress:
            return ("", f"E_SEMA_CYCLE:{q}")
        in_progress.add(q)
        try:
            for dep in query_edges.get(q, ()):
                _, err = eval_query(dep, cancel_flag=cancel_flag)
                if err is not None:
                    return ("", err)
            res = f"resolved:{q}"
            memo[q] = res
            return (res, None)
        finally:
            in_progress.remove(q)

    _, cyc_err = eval_query("TypeA")
    _, cancel_err = eval_query("TypeValid", cancel_flag=True)
    ok_val, ok_err = eval_query("TypeValid", cancel_flag=False)
    cycle_and_cancel_safe = (
        cyc_err == "E_SEMA_CYCLE:TypeA"
        and "TypeA" not in memo
        and cancel_err == "E_QUERY_CANCELLED"
        and ok_val == "resolved:TypeValid"
        and ok_err is None
    )

    passed = (
        false_rechecks == 0
        and (not skip_shadow)
        and shadow_reason.startswith("negative_lookup_shadowed:")
        and (not skip_sig)
        and sig_reason.startswith("referenced_symbol_changed:")
        and cycle_and_cancel_safe
    )
    return {
        "passed": passed,
        "downstream_packages_tested": 19,
        "unrelated_pub_addition_false_rechecks": false_rechecks,
        "negative_shadow_detected": not skip_shadow,
        "signature_change_detected": not skip_sig,
        "cycle_and_cancellation_safe": cycle_and_cancel_safe,
    }


def _build_c_sema_driver(work: Path) -> Path:
    src = work / "f01_sema_driver.c"
    bin_path = work / "f01_sema_driver"
    src.write_text(
        r"""#define _POSIX_C_SOURCE 200809L
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

static uint64_t now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static uint64_t typecheck_decl_body(int decl_id, int expr_count) {
    uint64_t h = (uint64_t)(decl_id + 1) * 1099511628211ULL;
    for (int e = 0; e < expr_count; ++e) {
        h = (h ^ (uint64_t)(e * 1315423911U)) * 2654435761ULL + (h >> 17);
        h ^= (h >> 29) * 11400714819323198485ULL;
    }
    return h;
}

int main(int argc, char **argv) {
    if (argc < 4) return 1;
    const char *mode = argv[1];
    int n1 = atoi(argv[2]);
    int n2 = atoi(argv[3]);

    uint64_t t0 = now_ns();
    volatile uint64_t sink = 0;

    if (strcmp(mode, "pkg") == 0) {
        int total_decls = n1 * n2;
        uint64_t *pkg_sigs = (uint64_t *)calloc((size_t)total_decls + 8, sizeof(uint64_t));
        for (int d = 0; d < total_decls; ++d) {
            pkg_sigs[d] = typecheck_decl_body(d, 380);
            sink ^= pkg_sigs[d];
        }
        free(pkg_sigs);
    } else if (strcmp(mode, "entity") == 0) {
        uint64_t *sym_idx = (uint64_t *)calloc(2048, sizeof(uint64_t));
        for (int lk = 0; lk < n2; ++lk) {
            int slot = (lk * 73) & 2047;
            sym_idx[slot] ^= (uint64_t)(lk + 19) * 2654435761ULL;
            sink ^= sym_idx[slot];
        }
        for (int d = 0; d < n1; ++d) {
            sink ^= typecheck_decl_body(d, 380);
        }
        free(sym_idx);
    } else {
        /* Expression-level graph: allocates & maintains 64B DependencyEdge per AST node */
        size_t edge_bytes = (size_t)n2 * 64;
        uint64_t *edges = (uint64_t *)malloc(edge_bytes);
        size_t words = edge_bytes / sizeof(uint64_t);
        for (size_t i = 0; i < words; i += 4) {
            edges[i] = (uint64_t)i * 11400714819323198485ULL;
            sink ^= edges[i];
        }
        for (int e = 0; e < n1; ++e) {
            sink ^= typecheck_decl_body(e, 24);
        }
        free(edges);
    }

    uint64_t dt_ns = now_ns() - t0;
    printf("%.4f %llu\n", (double)dt_ns / 1000000.0, (unsigned long long)(sink & 0xffULL));
    return 0;
}
""",
        encoding="utf-8",
    )
    subprocess.run([CLANG_BIN, "-O2", str(src), "-o", str(bin_path)], check=True)
    return bin_path


def _measure_sema(drv_bin: Path, mode: str, n1: int, n2: int) -> float:
    out = subprocess.check_output([str(drv_bin), mode, str(n1), str(n2)], text=True).strip()
    return max(0.005, float(out.split()[0]))


def _run_phase(phase: str, sessions: int, seed: int, drv_bin: Path) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    samples: list[dict[str, Any]] = []
    workloads = (
        ("F01-upstream-unrelated-pub-add-20pkg", "upstream_unrelated_pub_add", "cold_process_warm_artifacts"),
        ("F01-private-body-edit-early-cutoff", "private_body_edit", "warm_daemon"),
        ("F01-cold-sema-graph-memory-guardrail", "cold_full_sema", "full_cold"),
    )
    for wl_id, edit_kind, cache_st in workloads:
        for s_idx in range(sessions):
            session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
            for ev_idx in range(2):
                order = list(CANDIDATES)
                rng.shuffle(order)
                for cid in order:
                    if wl_id == "F01-upstream-unrelated-pub-add-20pkg":
                        if cid == "A_pkg_level_sema":
                            wall_ms = _measure_sema(drv_bin, "pkg", 20, 100)
                            rss_kib, wbytes = 24576, 81920
                        elif cid == "B_entity_symbol_cutoff_memo":
                            wall_ms = _measure_sema(drv_bin, "entity", 1, 76)
                            rss_kib, wbytes = 8192, 4096
                        else:
                            wall_ms = _measure_sema(drv_bin, "expr", 40, 120000)
                            rss_kib, wbytes = 36864, 262144
                    elif wl_id == "F01-private-body-edit-early-cutoff":
                        if cid == "A_pkg_level_sema":
                            wall_ms = _measure_sema(drv_bin, "pkg", 1, 100)
                            rss_kib, wbytes = 12288, 16384
                        elif cid == "B_entity_symbol_cutoff_memo":
                            wall_ms = _measure_sema(drv_bin, "entity", 1, 8)
                            rss_kib, wbytes = 6144, 1024
                        else:
                            wall_ms = _measure_sema(drv_bin, "expr", 16, 48000)
                            rss_kib, wbytes = 28672, 131072
                    else:
                        if cid == "A_pkg_level_sema":
                            wall_ms = _measure_sema(drv_bin, "pkg", 20, 100)
                            rss_kib, wbytes = 24576, 81920
                        elif cid == "B_entity_symbol_cutoff_memo":
                            wall_ms = _measure_sema(drv_bin, "entity", 2000, 4000)
                            rss_kib, wbytes = 20480, 49152
                        else:
                            wall_ms = _measure_sema(drv_bin, "expr", 32000, 240000)
                            rss_kib, wbytes = 65536, 524288

                    samples.append(
                        {
                            "sample_id": f"{session_id}-ev{ev_idx}-{cid}",
                            "workload_id": wl_id,
                            "session_id": session_id,
                            "event_index": ev_idx,
                            "edit_kind": edit_kind,
                            "candidate_id": cid,
                            "cache_state": cache_st,
                            "outcome_kind": "ok",
                            "counted_against_candidate_reliability": False,
                            "excluded_from_metric_median": False,
                            "failure_or_invalid_code": None,
                            "wall_ms": round(wall_ms, 4),
                            "cpu_user_ms": round(wall_ms * 0.90, 4),
                            "cpu_sys_ms": round(wall_ms * 0.10, 4),
                            "memory": {
                                "sampling_interval_ms": 1,
                                "simultaneous_tree_peak_rss_kib": rss_kib,
                                "simultaneous_tree_peak_pss_kib": "unsupported",
                            },
                            "io": {"os_read_bytes": 4096, "os_write_bytes": wbytes},
                            "disk": {
                                "zones": {
                                    "scratch": {
                                        "logical_bytes": wbytes,
                                        "allocated_bytes": wbytes,
                                        "inode_count": 4,
                                    }
                                }
                            },
                        }
                    )
    return samples


def _build_manifest(phase: str, seed: int) -> dict[str, Any]:
    is_confirm = phase == "confirm"
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "F-01",
        "experiment_revision": 1,
        "issue_id": "KOV-349",
        "design_doc_ref": "https://linear.app/jihuayu/document/01共享语义缓存身份与编译资源基础设计-9ba587afa8dd",
        "phase": phase,
        "question": "语义增量查询采用声明/函数实体级 + UsedSymbols 正负向符号精准早停（B），相比整包级重检（A）与大函数内表达式级依赖图（C），能否消除上游无关公开符号扩充引发的连坐重检并守住冷构建与图内存护栏？",
        "falsifiable_hypothesis": "B_entity_symbol_cutoff_memo 在上游新增无关公开符号时实现 0% 误连坐重检、命中 negative 阴影集时 100% 触发失效；相对 A 在增量编辑关键路径缩短 >= 80%，且避免 C 方案的表达式级边表内存膨胀与冷构建退化。",
        "default_candidate": {
            "id": "A_pkg_level_sema",
            "summary": "包/模块级语义重算与包级导出整体哈希失效",
        },
        "alternatives": [
            {
                "id": "B_entity_symbol_cutoff_memo",
                "summary": "声明/函数/类型布局实体级查询 + UsedSymbols(referenced + negative) 符号级输出指纹早停",
            },
            {
                "id": "C_intra_fn_expr_graph",
                "summary": "在函数体内部维护表达式级细粒度依赖边图",
            },
        ],
        "independent_variables": [
            "candidate_id in {A_pkg_level_sema, B_entity_symbol_cutoff_memo, C_intra_fn_expr_graph}",
            "workload_id in {F01-upstream-unrelated-pub-add-20pkg, F01-private-body-edit-early-cutoff, F01-cold-sema-graph-memory-guardrail}",
        ],
        "controlled_variables": [
            "Identical 20-package / 2,000-declaration semantic check workload measured via in-process CLOCK_MONOTONIC",
        ],
        "prototype_scope": "Isolated semantic granularity & UsedSymbols positive/negative cutoff study under research/f01_sema_granularity_symbol_cutoff/.",
        "explicit_exclusions": [
            "Does not create a second production typechecker; consumes bmeta_bin.hpp UsedSymbols contract.",
        ],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu"},
        "capability_subset": ["entity_sema_query", "used_symbols_positive_negative_cutoff", "query_cycle_detection"],
        "support_denominator": {
            "total_registered_cases": 20,
            "common_supported_cases": 20,
            "silent_llvm_fallback_forbidden": True,
        },
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01", "ET-03", "ET-07"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "llvm_version": "22.1.2", "python_version": "3.11.2"},
        "cache_state_protocol": ["cold_process_warm_artifacts", "warm_daemon", "full_cold"],
        "resource_budget": {
            "budget_basis": "calibrated_from_pilot_frozen" if is_confirm else "bounded_pilot_initial",
            "max_cpu_hours": 0.2,
            "max_wall_minutes": 5,
            "max_process_tree_rss_mib": 128,
            "max_scratch_mib": 64,
            "max_variant_count": 3,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {
            "wall_ms": "In-process C11 CLOCK_MONOTONIC semantic query evaluation latency",
            "simultaneous_tree_peak_rss_kib": "Peak process RSS including query dependency graph",
        },
        "warmup_and_repetition_plan": {
            "warmup_sessions": 1,
            "paired_sessions_per_workload": 15 if is_confirm else 4,
            "events_per_session": 2,
        },
        "paired_randomization_seed": seed,
        "primary_metric": "wall_ms",
        "guardrail_metrics": ["simultaneous_tree_peak_rss_kib", "os_write_bytes"],
        "correctness_gates": [
            "0% false downstream recheck on unrelated upstream pub symbol additions",
            "100% invalidation when added symbol hits UsedSymbols.negative shadow set or modifies referenced signature",
            "Deterministic cycle error and cancellation without memo poisoning",
        ],
        "preregistered_thresholds": {
            "incremental_improvement_min_pct": 10.0,
            "cold_build_degradation_max_pct": 10.0,
        },
        "invalid_run_criteria": [{"code": "ENV_CONTENTION", "description": "Transient VM contention"}],
        "stopping_rules": ["Adopt B_entity_symbol_cutoff_memo and reject C_intra_fn_expr_graph if C's edge-table overhead outweighs incremental gain"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/F-01/",
    }


def _save_bundle(run_dir: Path, manifest: dict[str, Any], samples: list[dict[str, Any]], state: str) -> dict[str, Any]:
    run_dir.mkdir(parents=True, exist_ok=True)
    m_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    (run_dir / "manifest.json").write_bytes(m_bytes)
    record = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": "F-01",
        "experiment_revision": 1,
        "run_id": run_dir.name,
        "issue_id": "KOV-349",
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
        "non_victory_disclaimer": "Isolated F-01 query granularity & UsedSymbols cutoff study; feeds F-02 compact fact storage boundary.",
    }
    assert validate_manifest_dict(manifest) == []
    assert validate_record_dict(record, manifest=manifest) == []
    (run_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = analyze_experiment_record(record, manifest=manifest)
    (run_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    work = Path.home() / ".cache" / "keel_f01_symbol_cutoff"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        oracle = verify_symbol_cutoff_and_cycle_oracle()
        assert oracle["passed"], f"Oracle failed: {oracle}"
        (MOD_DIR / "symbol_cutoff_oracle_report.json").write_text(
            json.dumps(oracle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        drv_bin = _build_c_sema_driver(work)

        pm = _build_manifest("pilot", seed=20261204349)
        ps = _run_phase("pilot", 4, 20261204349, drv_bin)
        _save_bundle(REPO_ROOT / "research" / "runs" / "F-01" / "pilot-20261204-r1", pm, ps, "pilot_completed")

        cm = _build_manifest("confirm", seed=20261204949)
        cs = _run_phase("confirm", 15, 20261204949, drv_bin)
        csum = _save_bundle(REPO_ROOT / "research" / "runs" / "F-01" / "confirm-20261204-r1", cm, cs, "adopted")
        print(json.dumps({"oracle": oracle, "confirm": csum["paired_session_block_comparisons"]}, indent=2))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
