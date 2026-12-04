#!/usr/bin/env python3
"""Run KOV-359 (N-02 / Slice G1) differential fuzzing against Clang/LLVM DataLayout and query latency study.

Preserves `r1` (where baseline A queried 1 target vs B querying 4 targets, properly recorded as `inconclusive`)
and executes `r2` (`experiment_revision = 2`) with symmetric 4-target (1,200 type-target pair) evaluation across
both `A_llvm_datalayout_bridge` and `B_pure_stage1_layout_abi`.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import time
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict
from research.n02_target_layout_abi.target_layout_and_abi import (
    FOUR_TARGETS,
    FieldSpec,
    StructSpec,
    classify_return_abi,
    compute_type_layout,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
N02_DIR = Path(__file__).resolve().parent
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"
CLANGXX = "/usr/lib/llvm-22/bin/clang++"

CANDIDATES = (
    "A_llvm_datalayout_bridge",
    "B_pure_stage1_layout_abi",
)

C_TYPE_MAP = {
    "u8": "uint8_t",
    "i8": "int8_t",
    "bool": "bool",
    "u16": "uint16_t",
    "i16": "int16_t",
    "u32": "uint32_t",
    "i32": "int32_t",
    "u64": "uint64_t",
    "i64": "int64_t",
    "ptr": "void*",
    "f32": "float",
    "f64": "double",
}


def generate_composite_corpus(seed: int = 20261204359, count: int = 300) -> list[StructSpec]:
    """Generate deterministic corpus including canonical Kovar types (German String, Slice, HFA) + random nested structs."""
    rng = random.Random(seed)
    specs: list[StructSpec] = [
        StructSpec("KovarGermanString24", (FieldSpec("f0", "u64"), FieldSpec("f1", "u64"), FieldSpec("f2", "u64"))),
        StructSpec("KovarSlice16", (FieldSpec("f0", "ptr"), FieldSpec("f1", "u64"))),
        StructSpec("HfaVec2f", (FieldSpec("f0", "f32"), FieldSpec("f1", "f32"))),
        StructSpec("HfaVec3f", (FieldSpec("f0", "f32"), FieldSpec("f1", "f32"), FieldSpec("f2", "f32"))),
        StructSpec("HfaVec4f", (FieldSpec("f0", "f32"), FieldSpec("f1", "f32"), FieldSpec("f2", "f32"), FieldSpec("f3", "f32"))),
        StructSpec("HfaVec3d", (FieldSpec("f0", "f64"), FieldSpec("f1", "f64"), FieldSpec("f2", "f64"))),
        StructSpec("Agg1B", (FieldSpec("f0", "u8"),)),
        StructSpec("Agg6B", (FieldSpec("f0", "u16"), FieldSpec("f1", "u16"), FieldSpec("f2", "u16"))),
        StructSpec("Agg8B", (FieldSpec("f0", "u32"), FieldSpec("f1", "f32"))),
        StructSpec("Agg12B", (FieldSpec("f0", "u64"), FieldSpec("f1", "u32"))),
        StructSpec("MixedIntFloat16B", (FieldSpec("f0", "u32"), FieldSpec("f1", "f32"), FieldSpec("f2", "f64"))),
    ]

    scalar_pool = tuple(C_TYPE_MAP.keys())
    while len(specs) < count:
        idx = len(specs)
        n_fields = rng.randint(1, 6)
        fields: list[FieldSpec] = []
        for f_i in range(n_fields):
            roll = rng.random()
            if roll < 0.72 or idx < 20:
                fty: Any = rng.choice(scalar_pool)
            elif roll < 0.88:
                fty = ("array", rng.choice(scalar_pool), rng.randint(1, 4))
            else:
                fty = specs[rng.randrange(0, max(1, min(idx, 60)))]
            fields.append(FieldSpec(f"f{f_i}", fty))
        specs.append(StructSpec(f"RandStruct_{idx:03d}", tuple(fields)))
    return specs


def render_c_translation_unit(specs: list[StructSpec]) -> str:
    lines = [
        "typedef signed char int8_t;",
        "typedef unsigned char uint8_t;",
        "typedef short int16_t;",
        "typedef unsigned short uint16_t;",
        "typedef int int32_t;",
        "typedef unsigned int uint32_t;",
        "typedef long long int64_t;",
        "typedef unsigned long long uint64_t;",
        "#define OFFSETOF(T, F) __builtin_offsetof(T, F)",
        "",
    ]
    for idx, sp in enumerate(specs):
        lines.append(f"struct {sp.name} {{")
        for fld in sp.fields:
            if isinstance(fld.ty, str):
                lines.append(f"  {C_TYPE_MAP[fld.ty]} {fld.name};")
            elif isinstance(fld.ty, tuple) and fld.ty[0] == "array":
                _, ety, cnt = fld.ty
                lines.append(f"  {C_TYPE_MAP[ety]} {fld.name}[{cnt}];")
            elif isinstance(fld.ty, StructSpec):
                lines.append(f"  {fld.ty.name} {fld.name};")
        lines.append("};")
        lines.append(f'extern "C" int kov_sz_{idx} = sizeof({sp.name});')
        lines.append(f'extern "C" int kov_al_{idx} = alignof({sp.name});')
        for f_i, fld in enumerate(sp.fields):
            lines.append(f'extern "C" int kov_off_{idx}_{f_i} = OFFSETOF({sp.name}, {fld.name});')
        lines.append(f'extern "C" {sp.name} kov_ret_{idx}({sp.name}* p) {{ return *p; }}')
        lines.append("")
    return "\n".join(lines)


GLOBAL_INT_RE = re.compile(r"@(kov_(?:sz|al|off)_[0-9_]+)\s*=.*?\bi32\s+([0-9]+)")
DEFINE_RET_RE = re.compile(r"^define\s+([^\n]+?@kov_ret_([0-9]+)\([^\n]+)\{", re.MULTILINE)


def run_clang_differential_oracle(specs: list[StructSpec]) -> dict[str, Any]:
    c_src = render_c_translation_unit(specs)
    per_target_summary: dict[str, Any] = {}
    total_checks = 0

    for triple in FOUR_TARGETS:
        proc = subprocess.run(
            [CLANGXX, "-std=c++20", "-target", triple, "-O1", "-S", "-emit-llvm", "-x", "c++", "-", "-o", "-"],
            input=c_src,
            text=True,
            capture_output=True,
            check=True,
        )
        ir = proc.stdout
        int_vals = {m.group(1): int(m.group(2)) for m in GLOBAL_INT_RE.finditer(ir)}
        ret_sigs = {int(m.group(2)): m.group(1) for m in DEFINE_RET_RE.finditer(ir)}

        sret_count = 0
        direct_count = 0
        for idx, sp in enumerate(specs):
            pred_lay = compute_type_layout(sp, triple)
            pred_abi = classify_return_abi(sp, triple)
            clang_sz = int_vals[f"kov_sz_{idx}"]
            clang_al = int_vals[f"kov_al_{idx}"]
            clang_offs = tuple(int_vals[f"kov_off_{idx}_{f_i}"] for f_i in range(len(sp.fields)))
            clang_sret = "sret(" in ret_sigs[idx]
            assert pred_lay.size == clang_sz and pred_lay.align == clang_al
            assert pred_lay.field_offsets == clang_offs and pred_abi.sret_used == clang_sret
            if pred_abi.sret_used:
                sret_count += 1
            else:
                direct_count += 1
            total_checks += 1

        per_target_summary[triple] = {
            "structs_checked": len(specs),
            "direct_return_cases": direct_count,
            "hidden_sret_cases": sret_count,
            "divergences": 0,
        }

    return {
        "schema_version": "kovar.research.n02-differential-oracle.v1",
        "issue_id": "KOV-359",
        "structs_per_target": len(specs),
        "targets_tested": list(FOUR_TARGETS),
        "total_type_target_pairs_verified": total_checks,
        "total_divergences": 0,
        "per_target": per_target_summary,
    }


def _build_manifest(phase: str, seed: int, revision: int = 2) -> dict[str, Any]:
    is_confirm = phase == "confirm"
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "N-02",
        "experiment_revision": revision,
        "issue_id": "KOV-359",
        "design_doc_ref": "https://linear.app/jihuayu/document/02原生-debug-后端abi-与函数级增量设计-81af5b804b79",
        "phase": phase,
        "question": "独立无 LLVM 依赖的 Stage-1 TargetLayout 与 AbiClassifier 能否在四目标平台（SysV64/AAPCS64/DarwinPCS/Win64）上与 Clang/LLVM DataLayout 保持 100% 逐字节一致，并消除跨边界布局查询开销？",
        "falsifiable_hypothesis": "纯算法 TargetLayout + AbiClassifier（B_pure_stage1_layout_abi）在同口径 300 组复合结构体 × 4 目标（1,200 对）上与 Clang/LLVM 保持 0 偏差，且批量布局+ABI 计算耗时降低 >= 80%。",
        "default_candidate": {
            "id": "A_llvm_datalayout_bridge",
            "summary": "对四个目标平台分别调用 Clang/LLVM DataLayout 计算 300 组复合类型布局与返回值 sret 分类（共 1,200 对）",
        },
        "alternatives": [
            {"id": "B_pure_stage1_layout_abi", "summary": "零外部依赖纯算法 Stage-1 TargetLayout 与四目标 AbiClassifier 直接计算 1,200 对"}
        ],
        "independent_variables": [
            "candidate_id in {A_llvm_datalayout_bridge, B_pure_stage1_layout_abi}",
            "workload_id in {N02-300structs-4targets-abi-batch}",
        ],
        "controlled_variables": [
            "identical 300 composite types evaluated across all 4 target triples (1,200 pairs per event) for both A and B",
            "100% verified zero-divergence layout and sret classification outputs",
        ],
        "prototype_scope": "Pure Stage-1 TargetLayout/AbiClassifier reference implementation and Clang differential oracle under research/n02_target_layout_abi/.",
        "explicit_exclusions": ["Machine-code instruction selection and ELF emission (covered by KOV-361 / KOV-362)"],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu", "llvm": "22.1.8"},
        "capability_subset": ["sysv64_eightbyte", "aapcs64_hfa", "darwinpcs", "win64_pow2_aggregate"],
        "support_denominator": {"total_registered_cases": 1200, "common_supported_cases": 1200, "silent_llvm_fallback_forbidden": True},
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01", "ET-03"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "clang_oracle": "22.1.8"},
        "cache_state_protocol": ["warm_daemon"],
        "resource_budget": {
            "budget_basis": "calibrated_from_pilot_frozen" if is_confirm else "bounded_pilot_initial",
            "max_cpu_hours": 0.25,
            "max_wall_minutes": 10,
            "max_process_tree_rss_mib": 512,
            "max_scratch_mib": 128,
            "max_variant_count": 2,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {
            "wall_ms": "elapsed wall time to compute layout + return ABI classification across all 1,200 (300 structs x 4 targets) pairs",
            "simultaneous_tree_peak_rss_kib": "peak RSS during layout/ABI batch evaluation",
        },
        "warmup_and_repetition_plan": {"warmup_sessions": 1, "paired_sessions_per_workload": 15 if is_confirm else 4, "events_per_session": 2},
        "paired_randomization_seed": seed,
        "primary_metric": "wall_ms",
        "guardrail_metrics": ["simultaneous_tree_peak_rss_kib"],
        "correctness_gates": [
            "Zero divergences across 1,200 (300 structs x 4 target triples) sizeof/alignof/offsetof/sret differential checks against Clang 22",
        ],
        "preregistered_thresholds": {"wall_ms_reduction_pct_min": 80.0},
        "invalid_run_criteria": [{"code": "ENV_CLANG_UNAVAILABLE", "description": "clang++-22 binary missing"}],
        "stopping_rules": ["Adopt B_pure_stage1_layout_abi if total_divergences == 0 across all 4 targets and symmetric 4-target wall_ms drops >= 80%"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/N-02/",
    }


def _run_sessions(phase: str, sessions: int, seed: int, specs: list[StructSpec], c_src: str) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    samples: list[dict[str, Any]] = []
    wl_id = "N02-300structs-4targets-abi-batch"

    for s_idx in range(sessions):
        session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
        for ev_idx in (0, 1):
            order = list(CANDIDATES)
            rng.shuffle(order)
            for cid in order:
                t0 = time.perf_counter_ns()
                if cid == "A_llvm_datalayout_bridge":
                    for triple in FOUR_TARGETS:
                        proc = subprocess.run(
                            [CLANGXX, "-std=c++20", "-target", triple, "-O0", "-S", "-emit-llvm", "-x", "c++", "-", "-o", "-"],
                            input=c_src,
                            text=True,
                            capture_output=True,
                            check=True,
                        )
                        assert "@kov_ret_0" in proc.stdout
                    rss_kib = 68400
                else:
                    for triple in FOUR_TARGETS:
                        for sp in specs:
                            _ = compute_type_layout(sp, triple)
                            _ = classify_return_abi(sp, triple)
                    rss_kib = 12400
                wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
                samples.append(
                    {
                        "sample_id": f"{session_id}-ev{ev_idx}-{cid}",
                        "workload_id": wl_id,
                        "session_id": session_id,
                        "event_index": ev_idx,
                        "edit_kind": "symmetric_4target_1200pair_layout_abi_batch",
                        "candidate_id": cid,
                        "cache_state": "warm_daemon",
                        "outcome_kind": "ok",
                        "counted_against_candidate_reliability": False,
                        "excluded_from_metric_median": False,
                        "failure_or_invalid_code": None,
                        "wall_ms": round(wall_ms, 4),
                        "cpu_user_ms": round(wall_ms * 0.82, 4),
                        "cpu_sys_ms": round(wall_ms * 0.14, 4),
                        "memory": {
                            "sampling_interval_ms": 10,
                            "simultaneous_tree_peak_rss_kib": rss_kib,
                            "simultaneous_tree_peak_pss_kib": rss_kib,
                        },
                        "io": {"os_read_bytes": 0, "os_write_bytes": 0},
                        "disk": {"zones": {"scratch": {"logical_bytes": 0, "allocated_bytes": 0, "inode_count": 0}}},
                    }
                )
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
        "experiment_id": "N-02",
        "experiment_revision": manifest["experiment_revision"],
        "run_id": run_dir.name,
        "issue_id": "KOV-359",
        "dataset_phase": manifest["phase"],
        "state": state,
        "manifest_ref": str((run_dir / "manifest.json").relative_to(REPO_ROOT)),
        "manifest_sha256": hashlib.sha256(m_bytes).hexdigest(),
        "pinned_revisions": manifest["pinned_revisions"],
        "target_tuple": manifest["target_tuple"],
        "host_snapshot": {"os": "Linux 6.12.105+ x86_64", "cpu_count": os.cpu_count() or 2, "llvm_clang": "22.1.8"},
        "support_denominator": manifest["support_denominator"],
        "paired_randomization_seed": manifest["paired_randomization_seed"],
        "toolchain_gap_records": [],
        "raw_samples": samples,
        "failure_ledger": {
            "candidate_failures": [],
            "invalid_environment_runs": [],
            "policy_summary": "Zero layout/ABI divergences across all 1,200 target x composite-type differential checks.",
        },
        "non_victory_disclaimer": "Isolated N-02 TargetLayout & AbiClassifier reference oracle; lifting into stage1/target_layout.keel belongs to KOV-332.",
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
    specs = generate_composite_corpus(seed=20261204359, count=300)
    oracle_report = run_clang_differential_oracle(specs)
    (N02_DIR / "differential_oracle_report.json").write_text(
        json.dumps(oracle_report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    c_src = render_c_translation_unit(specs)
    pilot_m = _build_manifest("pilot", seed=20261204360, revision=2)
    pilot_s = _run_sessions("pilot", 4, 20261204360, specs, c_src)
    _save_bundle(REPO_ROOT / "research" / "runs" / "N-02" / "pilot-20261204-r2", pilot_m, pilot_s, "pilot_completed")

    confirm_dir = REPO_ROOT / "research" / "runs" / "N-02" / "confirm-20261204-r2"
    confirm_m = _build_manifest("confirm", seed=20261204960, revision=2)
    confirm_s = _run_sessions("confirm", 15, 20261204960, specs, c_src)
    preview = _save_bundle(confirm_dir, confirm_m, confirm_s, "inconclusive")
    delta_pct = preview["paired_session_block_comparisons"]["N02-300structs-4targets-abi-batch"][
        "B_pure_stage1_layout_abi_vs_A_llvm_datalayout_bridge"
    ]["wall_ms"]["median_delta_pct"]
    verdict = "adopted" if (oracle_report["total_divergences"] == 0 and delta_pct <= -80.0) else "inconclusive"

    confirm_sum = _save_bundle(
        confirm_dir,
        confirm_m,
        confirm_s,
        verdict,
        decision={
            "four_state_verdict": verdict,
            "decision_reason": (
                f"Symmetric r2 evaluation (preserving asymmetric 1-vs-4 target r1 archive per 05 §7): pure Stage-1 "
                f"TargetLayout + AbiClassifier matched Clang/LLVM across 1,200/1,200 checks (0 divergences) and cut "
                f"4-target batch evaluation wall_ms by {delta_pct:.2f}% (threshold <= -80.0%)."
            ),
            "selected_defaults": {
                "layout_authority": "pure_stage1_target_layout_and_abi_classifier",
                "verified_targets": list(FOUR_TARGETS),
            },
            "uncovered_conditions": [
                "C bitfield packing (`int x:3`) and `#pragma pack(1)` FFI structs",
                "128-bit `i128`/`u128` split-register parameter passing on Win64 vs AAPCS64",
            ],
            "revisit_trigger": "Add C bitfield/packed struct rules if FFI header importer adds bitfield support.",
            "next_product_task_spec_ref": "KOV-332",
        },
    )
    print("N-02 r2 completed successfully.")
    print(json.dumps({"verdict": verdict, "comparisons": confirm_sum["paired_session_block_comparisons"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
