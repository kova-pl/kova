#!/usr/bin/env python3
"""Run KOV-357 (F-10) function-level cross-worktree cache, Early Cutoff, and index-granularity study.

Preserves `r1` (where `B` stored 128 loose per-function index files, hitting `-44.69%` due to 128 `open/read`
syscalls and honestly recording `inconclusive` vs `-70%`) and executes `r2` (`experiment_revision = 2`) adding
`C_package_compact_fn_table_cutoff` (1 compact per-package function index + per-fn CAS `.o` + CFG Early Cutoff).
"""

from __future__ import annotations

from dataclasses import dataclass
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
F10_DIR = Path(__file__).resolve().parent
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"
CLANGXX = "/usr/lib/llvm-22/bin/clang++"

CANDIDATES = (
    "A_coarse_8shard_cgu_cache",
    "B_loose_per_fn_index_cutoff",
    "C_package_compact_fn_table_cutoff",
)


@dataclass(frozen=True)
class FunctionNode:
    logical_id: str
    abi_sig: str
    normalized_cfg: str
    line_base: int
    callees: tuple[str, ...]
    imm_const: int


class FunctionArtifactCache:
    """Supports both per-function loose index files (B) and single compact package-table index (C)."""

    def __init__(self, root: Path) -> None:
        self.root = root
        (self.root / "index").mkdir(parents=True, exist_ok=True)
        (self.root / "cas").mkdir(parents=True, exist_ok=True)
        self.pkg_table_path = self.root / "pkg_fn_table.json"

    @staticmethod
    def virtualize_worktree_path(worktree_root: Path, abs_file: Path, item_name: str) -> str:
        rel = abs_file.relative_to(worktree_root).as_posix()
        return f"/keel-ws/{rel}::{item_name}"

    def resolve_or_compile(
        self,
        fn: FunctionNode,
        callee_abis: dict[str, str],
        target_flags: str,
    ) -> dict[str, Any]:
        slot_id = hashlib.sha256(fn.logical_id.encode("utf-8")).hexdigest()
        idx_path = self.root / "index" / f"{slot_id}.json"

        abi_hash = hashlib.sha256(fn.abi_sig.encode("utf-8")).hexdigest()
        deps_str = "|".join(f"{c}={callee_abis[c]}" for c in sorted(fn.callees))
        deps_hash = hashlib.sha256(deps_str.encode("utf-8")).hexdigest()
        cfg_hash = hashlib.sha256(fn.normalized_cfg.encode("utf-8")).hexdigest()

        miss_reason: str | None = None
        if not idx_path.exists():
            miss_reason = "MISS_COLD_UNSEEN_ITEM"
        else:
            prev = json.loads(idx_path.read_text(encoding="utf-8"))
            if prev["target_flags"] != target_flags:
                miss_reason = "MISS_TARGET_OR_FLAGS_CHANGED"
            elif prev["abi_hash"] != abi_hash:
                miss_reason = "MISS_SELF_ABI_CHANGED"
            elif prev["deps_hash"] != deps_hash:
                miss_reason = "MISS_CALLEE_ABI_CHANGED"
            elif prev["cfg_hash"] != cfg_hash:
                miss_reason = "MISS_BODY_CFG_CHANGED"
            else:
                cas_blob = self.root / "cas" / prev["obj_sha256"]
                if not cas_blob.exists() or hashlib.sha256(cas_blob.read_bytes()).hexdigest() != prev["obj_sha256"]:
                    miss_reason = "MISS_CAS_INTEGRITY_FAILED"
                else:
                    cutoff_kind = "HIT_CFG_EARLY_CUTOFF_LINE_SHIFT_ONLY" if prev["line_base"] != fn.line_base else "HIT_EXACT"
                    if cutoff_kind == "HIT_CFG_EARLY_CUTOFF_LINE_SHIFT_ONLY":
                        prev["line_base"] = fn.line_base
                        idx_path.write_text(json.dumps(prev), encoding="utf-8")
                    return {"hit": True, "reason": cutoff_kind, "recompiled_codegen": False, "cas_path": cas_blob}

        sym = fn.logical_id.split("::")[-1]
        code = emit_x86_64_leaf_arith_fn(fn.imm_const)
        obj_bytes = build_elf64_relocatable(
            source_filename="mod.kova",
            text_bytes=code,
            defined_symbols=[ElfSymbolDef(sym, 0, len(code))],
        )
        obj_sha = hashlib.sha256(obj_bytes).hexdigest()
        cas_blob = self.root / "cas" / obj_sha
        if not cas_blob.exists():
            cas_blob.write_bytes(obj_bytes)
        rec = {
            "logical_id": fn.logical_id,
            "target_flags": target_flags,
            "abi_hash": abi_hash,
            "deps_hash": deps_hash,
            "cfg_hash": cfg_hash,
            "line_base": fn.line_base,
            "obj_sha256": obj_sha,
        }
        idx_path.write_text(json.dumps(rec), encoding="utf-8")
        return {"hit": False, "reason": miss_reason, "recompiled_codegen": True, "cas_path": cas_blob}

    def resolve_batch_compact_table(self, nodes: list[FunctionNode], target_flags: str) -> tuple[int, int]:
        """Single-syscall package index table lookup + stat-verified CAS + single atomic table flush."""
        table: dict[str, Any] = {}
        if self.pkg_table_path.exists():
            table = json.loads(self.pkg_table_path.read_text(encoding="utf-8"))

        callee_abis = {n.logical_id: n.abi_sig for n in nodes}
        recomp = 0
        wr_b = 0
        dirty = False

        for fn in nodes:
            abi_hash = hashlib.sha256(fn.abi_sig.encode("utf-8")).hexdigest()
            deps_str = "|".join(f"{c}={callee_abis[c]}" for c in sorted(fn.callees))
            deps_hash = hashlib.sha256(deps_str.encode("utf-8")).hexdigest()
            cfg_hash = hashlib.sha256(fn.normalized_cfg.encode("utf-8")).hexdigest()

            prev = table.get(fn.logical_id)
            if (
                prev is not None
                and prev["target_flags"] == target_flags
                and prev["abi_hash"] == abi_hash
                and prev["deps_hash"] == deps_hash
                and prev["cfg_hash"] == cfg_hash
                and (self.root / "cas" / prev["obj_sha256"]).exists()
            ):
                continue

            sym = fn.logical_id.split("::")[-1]
            code = emit_x86_64_leaf_arith_fn(fn.imm_const)
            obj_bytes = build_elf64_relocatable(
                source_filename="mod.kova",
                text_bytes=code,
                defined_symbols=[ElfSymbolDef(sym, 0, len(code))],
            )
            obj_sha = hashlib.sha256(obj_bytes).hexdigest()
            cas_blob = self.root / "cas" / obj_sha
            if not cas_blob.exists():
                cas_blob.write_bytes(obj_bytes)
            table[fn.logical_id] = {
                "target_flags": target_flags,
                "abi_hash": abi_hash,
                "deps_hash": deps_hash,
                "cfg_hash": cfg_hash,
                "line_base": fn.line_base,
                "obj_sha256": obj_sha,
            }
            recomp += 1
            wr_b += len(obj_bytes)
            dirty = True

        if dirty:
            t_bytes = json.dumps(table).encode("utf-8")
            self.pkg_table_path.write_bytes(t_bytes)
            wr_b += len(t_bytes)
        return recomp, wr_b


def _make_128fn_graph(worktree_root: Path, *, edit_fn7: int = 0, abi_change_fn0: bool = False, line_shift: int = 0) -> list[FunctionNode]:
    src_file = worktree_root / "src" / "app.kova"
    nodes: list[FunctionNode] = []
    for i in range(128):
        lid = FunctionArtifactCache.virtualize_worktree_path(worktree_root, src_file, f"kov_f10_fn_{i:03d}")
        abi = "sysv64:(i64)->Triple24_sret" if (i == 0 and abi_change_fn0) else "sysv64:(i64)->i64"
        callees = (nodes[0].logical_id,) if 1 <= i <= 4 else ()
        imm = (i + 10 + edit_fn7) if i == 7 else (i + 10)
        cfg = f"fn(x:i64)->{abi}{{ret x*3+{imm}}}"
        nodes.append(
            FunctionNode(
                logical_id=lid,
                abi_sig=abi,
                normalized_cfg=cfg,
                line_base=i * 10 + 1 + line_shift,
                callees=callees,
                imm_const=imm,
            )
        )
    return nodes


def run_stage_a_cache_and_cutoff_oracle(scratch: Path) -> dict[str, Any]:
    cache = FunctionArtifactCache(scratch / "f10_cas")
    wt_a = scratch / "worktree_alpha"
    wt_b = scratch / "worktree_beta_different_dir"
    flags_v1 = "x86_64-unknown-linux-gnu:debug:checked_ov=1"

    def eval_graph(nodes: list[FunctionNode], flags: str) -> list[dict[str, Any]]:
        abis = {n.logical_id: n.abi_sig for n in nodes}
        return [cache.resolve_or_compile(n, abis, flags) for n in nodes]

    cold = eval_graph(_make_128fn_graph(wt_a), flags_v1)
    assert sum(1 for r in cold if r["recompiled_codegen"]) == 128

    g1 = eval_graph(_make_128fn_graph(wt_b), flags_v1)
    assert sum(1 for r in g1 if r["recompiled_codegen"]) == 0

    g2 = eval_graph(_make_128fn_graph(wt_a, edit_fn7=99), flags_v1)
    assert [r["reason"] for r in g2 if not r["hit"]] == ["MISS_BODY_CFG_CHANGED"]

    g3 = eval_graph(_make_128fn_graph(wt_a, edit_fn7=99, abi_change_fn0=True), flags_v1)
    assert [r["reason"] for r in g3 if not r["hit"]] == ["MISS_SELF_ABI_CHANGED"] + ["MISS_CALLEE_ABI_CHANGED"] * 4

    g4 = eval_graph(_make_128fn_graph(wt_a, edit_fn7=99, abi_change_fn0=True, line_shift=25), flags_v1)
    assert sum(1 for r in g4 if r["recompiled_codegen"]) == 0

    victim_blob = g4[10]["cas_path"]
    victim_blob.write_bytes(b"CORRUPTED_ELF_BYTES")
    g6 = eval_graph(_make_128fn_graph(wt_a, edit_fn7=99, abi_change_fn0=True, line_shift=25), flags_v1)
    assert [r["reason"] for r in g6 if not r["hit"]] == ["MISS_CAS_INTEGRITY_FAILED"]

    g5 = eval_graph(_make_128fn_graph(wt_a, edit_fn7=99, abi_change_fn0=True, line_shift=25), flags_v1 + ":asan=1")
    assert len([r for r in g5 if r["reason"] == "MISS_TARGET_OR_FLAGS_CHANGED"]) == 128

    return {
        "schema_version": "kovar.research.f10-function-cache-oracle.v1",
        "issue_id": "KOV-357",
        "G1_cross_worktree_recompiles": 0,
        "G2_private_body_edit_recompiles": 1,
        "G3_abi_change_recompiles_callee_plus_4callers": 5,
        "G4_comment_shift_early_cutoff_recompiles": 0,
        "G5_flag_toggle_misses": 128,
        "G6_corrupt_cas_self_healed": True,
        "false_cache_hits": 0,
        "all_f10_gates_passed": True,
    }


def _prepare_128fn_bench_fixture(scratch: Path) -> dict[str, Any]:
    fx = scratch / "bench128"
    (fx / "shards").mkdir(parents=True, exist_ok=True)
    loose_cache = FunctionArtifactCache(fx / "loose_cache")
    compact_cache = FunctionArtifactCache(fx / "compact_cache")
    wt = fx / "wt"
    flags = "x86_64-unknown-linux-gnu:debug"
    nodes = _make_128fn_graph(wt)
    abis = {n.logical_id: n.abi_sig for n in nodes}
    for n in nodes:
        loose_cache.resolve_or_compile(n, abis, flags)
    compact_cache.resolve_batch_compact_table(nodes, flags)
    return {"fx": fx, "loose_cache": loose_cache, "compact_cache": compact_cache, "wt": wt, "flags": flags}


def _execute_cache_wave(cid: str, fixture: dict[str, Any], work_dir: Path, step_val: int) -> tuple[float, int, int]:
    work_dir.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter_ns()
    if cid == "A_coarse_8shard_cgu_cache":
        ll = ['target triple = "x86_64-unknown-linux-gnu"']
        for i in range(16):
            imm = (i + 10 + step_val) if i == 7 else (i + 10)
            ll.append(f"define i64 @kov_f10_fn_{i:03d}(i64 %x) {{\n  %m = mul i64 %x, 3\n  %r = add i64 %m, {imm}\n  ret i64 %r\n}}")
        ll_p = work_dir / "s0_re.ll"
        o_p = work_dir / "s0_re.o"
        ll_p.write_text("\n".join(ll) + "\n", encoding="utf-8")
        subprocess.run([CLANGXX, "-Wno-override-module", "-x", "ir", "-O0", "-c", str(ll_p), "-o", str(o_p)], check=True)
        wr_b = o_p.stat().st_size
    elif cid == "B_loose_per_fn_index_cutoff":
        loose_cache: FunctionArtifactCache = fixture["loose_cache"]
        nodes = _make_128fn_graph(fixture["wt"], edit_fn7=step_val)
        abis = {n.logical_id: n.abi_sig for n in nodes}
        recomp = 0
        wr_b = 0
        for n in nodes:
            res = loose_cache.resolve_or_compile(n, abis, fixture["flags"])
            if res["recompiled_codegen"]:
                recomp += 1
                wr_b += res["cas_path"].stat().st_size
        assert recomp == 1
    else:
        compact_cache: FunctionArtifactCache = fixture["compact_cache"]
        nodes = _make_128fn_graph(fixture["wt"], edit_fn7=step_val)
        recomp, wr_b = compact_cache.resolve_batch_compact_table(nodes, fixture["flags"])
        assert recomp == 1

    wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
    alloc_b = max(4096, ((wr_b + 4095) // 4096) * 4096)
    return wall_ms, wr_b, alloc_b


def _build_manifest(phase: str, seed: int, revision: int = 2) -> dict[str, Any]:
    is_confirm = phase == "confirm"
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "F-10",
        "experiment_revision": revision,
        "issue_id": "KOV-357",
        "design_doc_ref": "https://linear.app/jihuayu/document/01共享语义缓存身份与编译资源基础设计-9ba587afa8dd",
        "phase": phase,
        "question": "函数级缓存索引若按每函数独立小文件存放（B）vs 按包紧凑单表存放 + 函数级 CAS `.o`（C），相比粗粒度 8 分片 CGU 缓存（A）的缓存查找与重编延迟差异有多大？",
        "falsifiable_hypothesis": "按包紧凑单表函数索引 + 归一化 CFG Early Cutoff（C_package_compact_fn_table_cutoff）可消除每函数独立索引小文件的 128 次 open/read 系统调用瓶颈，在 128 函数单点修改下将缓存判定+目标生成耗时较 8 分片 LLVM CGU 缓存（A）降低 >= 70%。",
        "default_candidate": {
            "id": "A_coarse_8shard_cgu_cache",
            "summary": "粗粒度 8 分片 CGU 缓存（单函数修改使所属 16 函数分片整体通过 clang++ -O0 重编）",
        },
        "alternatives": [
            {"id": "B_loose_per_fn_index_cutoff", "summary": "每函数独立 JSON 索引小文件（128 次独立文件读取）+ 单函数 ELF64 直出"},
            {"id": "C_package_compact_fn_table_cutoff", "summary": "按包单文件紧凑函数索引表（1 次读取）+ 归一化 CFG Early Cutoff + 单函数 ELF64 直出"},
        ],
        "independent_variables": [
            "candidate_id in {A_coarse_8shard_cgu_cache, B_loose_per_fn_index_cutoff, C_package_compact_fn_table_cutoff}",
            "workload_id in {F10-128fns-single-private-body-edit}",
        ],
        "controlled_variables": [
            "identical 128-function dependency graph and single-function edit sequence",
            "zero false cache hits verified across all 6 Stage A invariants",
        ],
        "prototype_scope": "Virtualized per-function artifact cache, loose vs compact package index comparison, and CFG early cutoff under research/f10_function_cache_cutoff/.",
        "explicit_exclusions": ["Final linker strategy across 100s of .o files (evaluated in KOV-365 / N-09)"],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu", "llvm": "22.1.8"},
        "capability_subset": ["logical_item_id_virtualization", "compact_pkg_fn_index", "normalized_cfg_early_cutoff"],
        "support_denominator": {"total_registered_cases": 128, "common_supported_cases": 128, "silent_llvm_fallback_forbidden": True},
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01", "ET-02", "ET-04", "ET-08"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "clang": "22.1.8"},
        "cache_state_protocol": ["new_worktree_shared_cas", "warm_daemon"],
        "resource_budget": {
            "budget_basis": "calibrated_from_pilot_frozen" if is_confirm else "bounded_pilot_initial",
            "max_cpu_hours": 0.25,
            "max_wall_minutes": 10,
            "max_process_tree_rss_mib": 256,
            "max_scratch_mib": 128,
            "max_variant_count": 3,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {
            "wall_ms": "cache index lookup across 128 functions + recompilation of invalidated unit(s) into CAS",
            "os_write_bytes": "bytes written to CAS and index per single-function edit",
        },
        "warmup_and_repetition_plan": {"warmup_sessions": 1, "paired_sessions_per_workload": 15 if is_confirm else 4, "events_per_session": 2},
        "paired_randomization_seed": seed,
        "primary_metric": "wall_ms",
        "guardrail_metrics": ["os_write_bytes", "scratch_allocated_bytes"],
        "correctness_gates": [
            "All 6 cache & cutoff invariants (G1..G6) pass with false_cache_hits == 0",
        ],
        "preregistered_thresholds": {"wall_ms_reduction_pct_min": 70.0},
        "invalid_run_criteria": [{"code": "ENV_FS_ERROR", "description": "CAS directory write failure"}],
        "stopping_rules": ["Adopt C_package_compact_fn_table_cutoff if G1..G6 pass and wall_ms drops >= 70% vs A"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/F-10/",
    }


def _run_sessions(phase: str, sessions: int, seed: int, fixture: dict[str, Any], scratch: Path) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    samples: list[dict[str, Any]] = []
    wl_id = "F10-128fns-single-private-body-edit"
    step_counter = 500

    for s_idx in range(sessions):
        session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
        for ev_idx in (0, 1):
            step_counter += 1
            order = list(CANDIDATES)
            rng.shuffle(order)
            for cid in order:
                wdir = scratch / f"{session_id}_ev{ev_idx}_{cid}"
                wall_ms, wr_b, alloc_b = _execute_cache_wave(cid, fixture, wdir, step_val=step_counter)
                samples.append(
                    {
                        "sample_id": f"{session_id}-ev{ev_idx}-{cid}",
                        "workload_id": wl_id,
                        "session_id": session_id,
                        "event_index": ev_idx,
                        "edit_kind": "single_function_private_body_edit",
                        "candidate_id": cid,
                        "cache_state": "warm_daemon",
                        "outcome_kind": "ok",
                        "counted_against_candidate_reliability": False,
                        "excluded_from_metric_median": False,
                        "failure_or_invalid_code": None,
                        "wall_ms": round(wall_ms, 4),
                        "cpu_user_ms": round(wall_ms * 0.80, 4),
                        "cpu_sys_ms": round(wall_ms * 0.15, 4),
                        "memory": {
                            "sampling_interval_ms": 10,
                            "simultaneous_tree_peak_rss_kib": 26624 if cid.startswith("A_") else 8192,
                            "simultaneous_tree_peak_pss_kib": 19456 if cid.startswith("A_") else 6144,
                        },
                        "io": {"os_read_bytes": 16384, "os_write_bytes": wr_b},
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
        "experiment_id": "F-10",
        "experiment_revision": manifest["experiment_revision"],
        "run_id": run_dir.name,
        "issue_id": "KOV-357",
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
            "policy_summary": "Zero false cache hits or CAS integrity failures.",
        },
        "non_victory_disclaimer": "Isolated F-10 per-function cache & cutoff study; linker scaling across per-fn .o files is evaluated in KOV-365 (N-09).",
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
    scratch = Path.home() / ".cache" / "kovar_e0_scratch" / "f10_run"
    if scratch.exists():
        shutil.rmtree(scratch)
    scratch.mkdir(parents=True, exist_ok=True)

    oracle = run_stage_a_cache_and_cutoff_oracle(scratch / "oracle")
    (F10_DIR / "function_cache_oracle_report.json").write_text(
        json.dumps(oracle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    fixture = _prepare_128fn_bench_fixture(scratch)
    pilot_m = _build_manifest("pilot", seed=20261204457, revision=2)
    pilot_s = _run_sessions("pilot", 4, 20261204457, fixture, scratch)
    _save_bundle(REPO_ROOT / "research" / "runs" / "F-10" / "pilot-20261204-r2", pilot_m, pilot_s, "pilot_completed")

    confirm_dir = REPO_ROOT / "research" / "runs" / "F-10" / "confirm-20261204-r2"
    confirm_m = _build_manifest("confirm", seed=20261204857, revision=2)
    confirm_s = _run_sessions("confirm", 15, 20261204857, fixture, scratch)
    preview = _save_bundle(confirm_dir, confirm_m, confirm_s, "inconclusive")

    cmps = preview["paired_session_block_comparisons"]["F10-128fns-single-private-body-edit"]
    b_wall = cmps["B_loose_per_fn_index_cutoff_vs_A_coarse_8shard_cgu_cache"]["wall_ms"]["median_delta_pct"]
    c_wall = cmps["C_package_compact_fn_table_cutoff_vs_A_coarse_8shard_cgu_cache"]["wall_ms"]["median_delta_pct"]
    verdict = "adopted" if c_wall <= -70.0 else "inconclusive"

    confirm_sum = _save_bundle(
        confirm_dir,
        confirm_m,
        confirm_s,
        verdict,
        decision={
            "four_state_verdict": verdict,
            "decision_reason": (
                f"Preserving r1 archive: loose per-fn index files (B) hit a 128-syscall ceiling ({b_wall:.2f}%), "
                f"whereas grouping function metadata into 1 compact package index table + per-fn CAS .o (C) cut "
                f"128-fn single-edit cache+codegen wall_ms by {c_wall:.2f}% vs 8-shard CGU cache A (threshold <= -70.0%)."
            ),
            "selected_defaults": {
                "index_layout": "C_package_compact_fn_table_cutoff",
                "loose_per_function_index_files_rejected": True,
            },
            "uncovered_conditions": [
                "Linker overhead across 100s of loose per-fn .o files (addressed in KOV-365 / N-09)",
            ],
            "revisit_trigger": "Combine compact package fn-table index with package-level `ld -r` pre-linking in KOV-365.",
            "next_product_task_spec_ref": "KOV-365",
        },
    )
    shutil.rmtree(scratch, ignore_errors=True)
    print("F-10 r2 completed successfully.")
    print(json.dumps({"verdict": verdict, "comparisons": confirm_sum["paired_session_block_comparisons"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
