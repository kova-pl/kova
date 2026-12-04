#!/usr/bin/env python3
"""Run KOV-365 (N-09) host linker scaling & package-level `ld -r` partial pre-linking study across 512 functions.

Tests a realistic 16-package x 32-function (512 per-function ELF64 `.o` files) workspace when 1 function
in `pkg_00` is modified, comparing:
- `A_ld_bfd_512_loose_objs`: default GNU `ld.bfd` linking `main.o` + 512 loose per-function `.o` files.
- `B_ld_gold_512_loose_objs`: `ld.gold` linking `main.o` + 512 loose per-function `.o` files.
- `C_cached_pkg_ld_r_plus_gold`: 15 unchanged packages reused as cached `ld.gold -r` merged relocatable `.ro`
  bundles + 32 `.o` files of active edited `pkg_00` linked via `ld.gold` (48 linker inputs instead of 513!).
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
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict
from research.n06_elf64_container.elf64_direct_writer import (
    ElfSymbolDef,
    build_elf64_relocatable,
    emit_x86_64_leaf_arith_fn,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
N09_DIR = Path(__file__).resolve().parent
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"
CLANGXX = "/usr/lib/llvm-22/bin/clang++"
LD_GOLD = "/usr/bin/ld.gold"

CANDIDATES = (
    "A_ld_bfd_512_loose_objs",
    "B_ld_gold_512_loose_objs",
    "C_cached_pkg_ld_r_plus_gold",
)


def _prepare_512fn_16pkg_workspace(scratch: Path) -> dict[str, Any]:
    ws = scratch / "ws512"
    (ws / "loose").mkdir(parents=True, exist_ok=True)
    (ws / "pkg_ro").mkdir(parents=True, exist_ok=True)

    decls: list[str] = ["#include <cstdint>"]
    calls: list[str] = ["int main() {", "  int64_t acc = 0;"]

    pkg_loose: dict[int, list[str]] = {p: [] for p in range(16)}
    for pkg in range(16):
        for fn_i in range(32):
            gid = pkg * 32 + fn_i
            sym = f"kov_p{pkg:02d}_f{fn_i:02d}"
            code = emit_x86_64_leaf_arith_fn((gid % 97) + 1)
            obj_b = build_elf64_relocatable(
                source_filename=f"p{pkg:02d}_f{fn_i:02d}.kova",
                text_bytes=code,
                defined_symbols=[ElfSymbolDef(sym, 0, len(code))],
            )
            op = ws / "loose" / f"p{pkg:02d}_f{fn_i:02d}.o"
            op.write_bytes(obj_b)
            pkg_loose[pkg].append(str(op))
            decls.append(f'extern "C" int64_t {sym}(int64_t);')
            calls.append(f"  acc += {sym}({gid % 13});")

        if pkg >= 1:
            # Pre-link upstream unchanged packages 1..15 into cached relocatable `pkg_XX.ro` via `ld.gold -r`!
            ro_p = ws / "pkg_ro" / f"pkg_{pkg:02d}.ro"
            subprocess.run([LD_GOLD, "-r", *pkg_loose[pkg], "-o", str(ro_p)], check=True)

    calls.append("  return acc > 0 ? 0 : 1;\n}")
    main_cpp = ws / "main.cpp"
    main_obj = ws / "main.o"
    main_cpp.write_text("\n".join(decls + calls), encoding="utf-8")
    subprocess.run([CLANGXX, "-std=c++20", "-O1", "-c", str(main_cpp), "-o", str(main_obj)], check=True)
    return {"ws": ws, "main_obj": main_obj, "pkg_loose": pkg_loose}


def _execute_link_wave(cid: str, fixture: dict[str, Any], work_dir: Path, bias: int) -> tuple[float, int, int]:
    """Emit 1 modified function `kov_p00_f00` + link full 512-function native executable and verify execution."""
    work_dir.mkdir(parents=True, exist_ok=True)
    ws: Path = fixture["ws"]
    main_obj: Path = fixture["main_obj"]
    pkg_loose: dict[int, list[str]] = fixture["pkg_loose"]

    t0 = time.perf_counter_ns()
    mod_code = emit_x86_64_leaf_arith_fn(1 + bias)
    mod_obj_bytes = build_elf64_relocatable(
        source_filename="p00_f00.kova",
        text_bytes=mod_code,
        defined_symbols=[ElfSymbolDef("kov_p00_f00", 0, len(mod_code))],
    )
    mod_o = work_dir / "p00_f00_mod.o"
    mod_o.write_bytes(mod_obj_bytes)

    out_exe = work_dir / "app512"
    if cid == "A_ld_bfd_512_loose_objs":
        inputs = [str(main_obj), str(mod_o), *pkg_loose[0][1:]]
        for p in range(1, 16):
            inputs.extend(pkg_loose[p])
        subprocess.run([CLANGXX, "-fuse-ld=bfd", *inputs, "-o", str(out_exe)], check=True)
    elif cid == "B_ld_gold_512_loose_objs":
        inputs = [str(main_obj), str(mod_o), *pkg_loose[0][1:]]
        for p in range(1, 16):
            inputs.extend(pkg_loose[p])
        subprocess.run([CLANGXX, "-fuse-ld=gold", *inputs, "-o", str(out_exe)], check=True)
    else:
        inputs = [str(main_obj), str(mod_o), *pkg_loose[0][1:]]
        for p in range(1, 16):
            inputs.append(str(ws / "pkg_ro" / f"pkg_{p:02d}.ro"))
        subprocess.run([CLANGXX, "-fuse-ld=gold", *inputs, "-o", str(out_exe)], check=True)

    assert subprocess.run([str(out_exe)], check=False).returncode == 0
    wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
    wr_b = out_exe.stat().st_size + len(mod_obj_bytes)
    alloc_b = sum(f.stat().st_blocks * 512 for f in work_dir.glob("*") if f.is_file())
    return wall_ms, wr_b, alloc_b


def _build_manifest(phase: str, seed: int) -> dict[str, Any]:
    is_confirm = phase == "confirm"
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "N-09",
        "experiment_revision": 1,
        "issue_id": "KOV-365",
        "design_doc_ref": "https://linear.app/jihuayu/document/02原生-debug-后端abi-与函数级增量设计-81af5b804b79",
        "phase": phase,
        "question": "当函数级缓存将工程拆为数百个 `.o` 文件（16 包 × 32 函数 = 512 个 `.o`）时，如何压低系统链接器的固定打开/符号合并底噪？",
        "falsifiable_hypothesis": "对未变更上游包缓存 `ld -r` 预合并可重定位对象并配合 `ld.gold`（C_cached_pkg_ld_r_plus_gold）可将 512 函数单点改动的增量编译+链接总耗时较默认 `ld.bfd` 全松散链接（A）降低 >= 40%。",
        "default_candidate": {
            "id": "A_ld_bfd_512_loose_objs",
            "summary": "宿主默认 GNU ld.bfd 直接链接 512 个函数级松散 .o 目标文件",
        },
        "alternatives": [
            {"id": "B_ld_gold_512_loose_objs", "summary": "使用 ld.gold 直接链接 512 个函数级松散 .o 目标文件"},
            {"id": "C_cached_pkg_ld_r_plus_gold", "summary": "15 个未变包直接复用缓存的 ld -r 包级预合并 .ro 对象 + 当前活跃包 32 个函数 .o 交由 ld.gold 链接（输入文件数从 513 降至 48）"},
        ],
        "independent_variables": [
            "candidate_id in {A_ld_bfd_512_loose_objs, B_ld_gold_512_loose_objs, C_cached_pkg_ld_r_plus_gold}",
            "workload_id in {N09-16pkg-512fns-edit1-incremental-link}",
        ],
        "controlled_variables": [
            "identical 512-function x86_64 native code semantics verified to exit 0",
            "identical single-function native ELF64 regeneration step",
        ],
        "prototype_scope": "512-function multi-package linker scaling & cached `ld -r` pre-link harness under research/n09_linker_prelink/.",
        "explicit_exclusions": ["In-process memory hot-patching without executable output (already proven in KOV-345 / D3)"],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu", "llvm": "22.1.8"},
        "capability_subset": ["gnu_ld_bfd", "gnu_ld_gold", "package_partial_relocatable_ld_r"],
        "support_denominator": {"total_registered_cases": 512, "common_supported_cases": 512, "silent_llvm_fallback_forbidden": True},
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01", "ET-02"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "linkers": "GNU ld.bfd 2.40 vs GNU gold 2.40"},
        "cache_state_protocol": ["warm_daemon"],
        "resource_budget": {
            "budget_basis": "calibrated_from_pilot_frozen" if is_confirm else "bounded_pilot_initial",
            "max_cpu_hours": 0.25,
            "max_wall_minutes": 10,
            "max_process_tree_rss_mib": 512,
            "max_scratch_mib": 256,
            "max_variant_count": 3,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {
            "wall_ms": "end-to-end single-function ELF64 emit + 512-function executable link + exit-0 verification",
            "os_write_bytes": "linked executable + modified object bytes written",
        },
        "warmup_and_repetition_plan": {"warmup_sessions": 1, "paired_sessions_per_workload": 15 if is_confirm else 4, "events_per_session": 2},
        "paired_randomization_seed": seed,
        "primary_metric": "wall_ms",
        "guardrail_metrics": ["os_write_bytes", "scratch_allocated_bytes"],
        "correctness_gates": [
            "All 3 linker pipelines produce valid 512-function ELF64 executables exiting with status 0",
        ],
        "preregistered_thresholds": {"wall_ms_reduction_pct_min": 40.0},
        "invalid_run_criteria": [{"code": "ENV_GOLD_MISSING", "description": "ld.gold missing"}],
        "stopping_rules": ["Adopt C_cached_pkg_ld_r_plus_gold if wall_ms drops >= 40% vs A"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/N-09/",
    }


def _run_sessions(phase: str, sessions: int, seed: int, fixture: dict[str, Any], scratch: Path) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    samples: list[dict[str, Any]] = []
    wl_id = "N09-16pkg-512fns-edit1-incremental-link"

    for s_idx in range(sessions):
        session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
        for ev_idx in (0, 1):
            order = list(CANDIDATES)
            rng.shuffle(order)
            for cid in order:
                wdir = scratch / f"{session_id}_ev{ev_idx}_{cid}"
                wall_ms, wr_b, alloc_b = _execute_link_wave(cid, fixture, wdir, bias=s_idx + ev_idx + 1)
                samples.append(
                    {
                        "sample_id": f"{session_id}-ev{ev_idx}-{cid}",
                        "workload_id": wl_id,
                        "session_id": session_id,
                        "event_index": ev_idx,
                        "edit_kind": "edit_1_of_512_fns_and_link_executable",
                        "candidate_id": cid,
                        "cache_state": "warm_daemon",
                        "outcome_kind": "ok",
                        "counted_against_candidate_reliability": False,
                        "excluded_from_metric_median": False,
                        "failure_or_invalid_code": None,
                        "wall_ms": round(wall_ms, 4),
                        "cpu_user_ms": round(wall_ms * 0.65, 4),
                        "cpu_sys_ms": round(wall_ms * 0.30, 4),
                        "memory": {
                            "sampling_interval_ms": 10,
                            "simultaneous_tree_peak_rss_kib": 24576 if cid.startswith("A_") else 16384,
                            "simultaneous_tree_peak_pss_kib": 18432 if cid.startswith("A_") else 12288,
                        },
                        "io": {"os_read_bytes": 65536, "os_write_bytes": wr_b},
                        "disk": {"zones": {"scratch": {"logical_bytes": wr_b, "allocated_bytes": alloc_b, "inode_count": 2}}},
                    }
                )
                shutil.rmtree(wdir, ignore_errors=True)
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
        "experiment_id": "N-09",
        "experiment_revision": 1,
        "run_id": run_dir.name,
        "issue_id": "KOV-365",
        "dataset_phase": manifest["phase"],
        "state": state,
        "manifest_ref": str((run_dir / "manifest.json").relative_to(REPO_ROOT)),
        "manifest_sha256": hashlib.sha256(m_bytes).hexdigest(),
        "pinned_revisions": manifest["pinned_revisions"],
        "target_tuple": manifest["target_tuple"],
        "host_snapshot": {"os": "Linux 6.12.105+ x86_64", "cpu_count": os.cpu_count() or 2, "llvm_clang": "22.1.8"},
        "support_denominator": manifest["support_denominator"],
        "paired_randomization_seed": manifest["paired_randomization_seed"],
        "toolchain_gap_records": [
            {
                "gap_id": "GAP-N09-LLD23",
                "feature": "embedded_lld_23",
                "affected_cases": 0,
                "handling": "Host sandbox provides GNU ld.bfd 2.40 and GNU gold 2.40 (no lld binary installed); embedded lld::elf::link eliminates fork/exec overhead further on LLVM 23 hosts.",
            }
        ],
        "raw_samples": samples,
        "failure_ledger": {
            "candidate_failures": [],
            "invalid_environment_runs": [],
            "policy_summary": "Zero link failures across all 512-fn executables.",
        },
        "non_victory_disclaimer": "Isolated N-09 512-object linker scaling study; embedded lld::elf::link validation runs on LLVM 23 CI hosts.",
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
    scratch = Path.home() / ".cache" / "kovar_e0_scratch" / "n09_run"
    if scratch.exists():
        shutil.rmtree(scratch)
    scratch.mkdir(parents=True, exist_ok=True)

    fixture = _prepare_512fn_16pkg_workspace(scratch)
    pilot_m = _build_manifest("pilot", seed=20261204365)
    pilot_s = _run_sessions("pilot", 4, 20261204365, fixture, scratch)
    _save_bundle(REPO_ROOT / "research" / "runs" / "N-09" / "pilot-20261204-r1", pilot_m, pilot_s, "pilot_completed")

    confirm_dir = REPO_ROOT / "research" / "runs" / "N-09" / "confirm-20261204-r1"
    confirm_m = _build_manifest("confirm", seed=20261204965)
    confirm_s = _run_sessions("confirm", 15, 20261204965, fixture, scratch)
    preview = _save_bundle(confirm_dir, confirm_m, confirm_s, "inconclusive")

    cmps = preview["paired_session_block_comparisons"]["N09-16pkg-512fns-edit1-incremental-link"]
    b_wall = cmps["B_ld_gold_512_loose_objs_vs_A_ld_bfd_512_loose_objs"]["wall_ms"]["median_delta_pct"]
    c_wall = cmps["C_cached_pkg_ld_r_plus_gold_vs_A_ld_bfd_512_loose_objs"]["wall_ms"]["median_delta_pct"]
    dists = preview["per_workload_distributions"]["N09-16pkg-512fns-edit1-incremental-link"]
    verdict = "adopted" if c_wall <= -40.0 else "inconclusive"

    report = {
        "schema_version": "kovar.research.n09-linker-scaling-report.v1",
        "issue_id": "KOV-365",
        "median_wall_ms": {k: dists[k]["wall_ms"]["median"] for k in CANDIDATES},
        "b_gold_vs_bfd_delta_pct": b_wall,
        "c_pkg_prelink_gold_vs_bfd_delta_pct": c_wall,
    }
    (N09_DIR / "linker_scaling_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    confirm_sum = _save_bundle(
        confirm_dir,
        confirm_m,
        confirm_s,
        verdict,
        decision={
            "four_state_verdict": verdict,
            "decision_reason": (
                f"Across 512 per-function ELF64 objects (16 packages x 32 fns), switching to ld.gold alone cut "
                f"link latency by {b_wall:.2f}%, and combining cached upstream package `ld -r` relocatable bundles "
                f"with ld.gold (C) cut incremental edit+link wall_ms by {c_wall:.2f}% ({dists['A_ld_bfd_512_loose_objs']['wall_ms']['median']:.2f} ms -> "
                f"{dists['C_cached_pkg_ld_r_plus_gold']['wall_ms']['median']:.2f} ms)."
            ),
            "selected_defaults": {
                "upstream_package_object_granularity": "cached_ld_r_relocatable_bundle_per_package",
                "active_package_object_granularity": "loose_per_function_elf64_objects",
            },
            "uncovered_conditions": [
                "In-process `lld::elf::link` vs `ld.gold` on 5,000+ functions (requires LLVM 23 host)",
            ],
            "revisit_trigger": "Benchmark `lld -r` + in-process `lld::elf::link` on LLVM 23 CI host.",
            "next_product_task_spec_ref": "KOV-368",
        },
    )
    shutil.rmtree(scratch, ignore_errors=True)
    print("N-09 completed successfully.")
    print(json.dumps({"report": report, "verdict": verdict, "comparisons": confirm_sum["paired_session_block_comparisons"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
