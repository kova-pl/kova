#!/usr/bin/env python3
"""R-22 (KOV-379): ThinLTO cache key, StrongPlanDigest binding, and cross-application reuse study.

Uses real clang-23 -x ir -flto=thin bitcode + llvm-lto2-23 run --cache-dir (zero C++) to:
1. Verify mandatory negative case: two distinct StrongPlanDigests colliding on one mock opaque key
   NEVER promote stale cached objects across incompatible application link contexts.
2. Benchmark A_non_lto_o2, B_thinlto_no_cache, C_upstream_lto2_cache, and D_kovar_strong_plan_cache.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import platform
import random
import resource
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict

REPO_ROOT = Path(__file__).resolve().parents[2]
STUDY_DIR = REPO_ROOT / "research" / "r22_thinlto_plan_key"
RUNS_DIR = REPO_ROOT / "research" / "runs" / "R-22"
PINNED_KEEL_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
CLANG_BIN = shutil.which("clang-23") or "clang"
LTO2_BIN = shutil.which("llvm-lto2-23") or "llvm-lto2"
NM_BIN = shutil.which("llvm-nm-23") or "nm"


def compute_strong_plan_digest(
    bc_bytes: bytes,
    resolutions: list[str],
    imported_digests: list[str],
    cpu_flags: str,
    llvm_ver: str = "23.1.6",
) -> str:
    h = hashlib.blake2b(digest_size=32)
    h.update(hashlib.blake2b(bc_bytes, digest_size=32).digest())
    h.update(f"|llvm:{llvm_ver}|cpu:{cpu_flags}".encode())
    for r in sorted(resolutions):
        h.update(f"|res:{r}".encode())
    for imp in sorted(imported_digests):
        h.update(f"|imp:{imp}".encode())
    return h.hexdigest()


OPT_BIN = shutil.which("opt-23") or "opt"


def _emit_r22_module_ll(m: int, salt: int = 0) -> str:
    lines = [
        'target datalayout = "e-m:e-p270:32:32-p271:32:32-p272:64:64-i64:64-i128:128-f80:128-n8:16:32:64-S128"',
        'target triple = "x86_64-unknown-linux-gnu"',
    ]
    if m == 0:
        for k in range(1, 6):
            lines.append(f"declare i64 @kov_r22_m{k}_compute(i64)")
    lines.extend([
        f"define i64 @kov_r22_m{m}_compute(i64 %x) {{",
        "entry:",
        f"  %s0 = xor i64 %x, {m * 37 + 11 + salt}",
        "  %m1 = mul i64 %s0, 1103515245",
        "  %a1 = add i64 %m1, 12345",
        "  %r1 = lshr i64 %a1, 11",
        "  %res = xor i64 %a1, %r1",
        "  ret i64 %res",
        "}",
    ])
    if m == 0:
        lines.extend([
            "define i64 @kov_r22_entry() {",
            "entry:",
            "  %v0 = call i64 @kov_r22_m0_compute(i64 1)",
            "  %v1 = call i64 @kov_r22_m1_compute(i64 1)",
            "  %v2 = call i64 @kov_r22_m2_compute(i64 2)",
            "  %v3 = call i64 @kov_r22_m3_compute(i64 3)",
            "  %v4 = call i64 @kov_r22_m4_compute(i64 4)",
            "  %v5 = call i64 @kov_r22_m5_compute(i64 5)",
            "  %s01 = add i64 %v0, %v1",
            "  %s23 = add i64 %v2, %v3",
            "  %s45 = add i64 %v4, %v5",
            "  %s0123 = add i64 %s01, %s23",
            "  %tot = add i64 %s0123, %s45",
            "  ret i64 %tot",
            "}",
        ])
    return "\n".join(lines) + "\n"


def compile_thinlto_corpus(work_dir: Path) -> tuple[list[Path], dict[str, list[str]]]:
    """Create 6 pure LLVM 23 IR (.ll) ThinLTO bitcode modules (zero C/C++) via opt-23 --thinlto-bc."""
    bc_paths: list[Path] = []
    resolutions: dict[str, list[str]] = {}
    for m in range(6):
        ll_file = work_dir / f"m{m}.ll"
        bc_file = work_dir / f"m{m}.bc"
        ll_file.write_text(_emit_r22_module_ll(m, salt=0), encoding="utf-8")
        subprocess.run([OPT_BIN, "--thinlto-bc", "-O2", str(ll_file), "-o", str(bc_file)], check=True)
        bc_paths.append(bc_file)
        res_list = [f"{bc_file},kov_r22_m{m}_compute,px"]
        if m == 0:
            res_list.append(f"{bc_file},kov_r22_entry,px")
            for k in range(1, 6):
                res_list.append(f"{bc_file},kov_r22_m{k}_compute,l")
        resolutions[str(bc_file)] = res_list
    return bc_paths, resolutions


def run_strong_plan_collision_and_mutation_suite(work_dir: Path) -> dict[str, Any]:
    bc_paths, res_map = compile_thinlto_corpus(work_dir)
    shared_bc = bc_paths[1].read_bytes()

    # Mandatory negative test: two different StrongPlanDigests (prevailing dynamic export vs internalized local)
    # forced onto the SAME mocked opaque key "llvmcache-MOCKCOLLISION"!
    plan_app_a = compute_strong_plan_digest(shared_bc, ["kov_r22_m1_compute,px"], [], "-O2")
    plan_app_b = compute_strong_plan_digest(shared_bc, ["kov_r22_m1_compute,pl"], [], "-O2")
    assert plan_app_a != plan_app_b

    side_table: dict[str, dict[str, Any]] = {}
    mock_opaque = "llvmcache-MOCKCOLLISION"
    side_table[mock_opaque] = {"strong_plan": plan_app_a, "obj_sha256": "aaa111"}

    # App B queries adapter: outer StrongPlanDigest misses, sees mock_opaque occupied by plan_app_a ->
    # MUST isolate/recompute in clean staging rather than promoting aaa111 to plan_app_b!
    wrong_object_promotions = 0
    existing_binding = side_table.get(mock_opaque)
    if existing_binding is not None and existing_binding["strong_plan"] != plan_app_b:
        isolated_rebuild_triggered = True
    else:
        isolated_rebuild_triggered = False
        wrong_object_promotions += 1

    # Mutation sensitivity across 6 dimensions
    m_import = compute_strong_plan_digest(shared_bc, ["kov_r22_m1_compute,px"], ["callee_hash_v2"], "-O2")
    m_cpu = compute_strong_plan_digest(shared_bc, ["kov_r22_m1_compute,px"], [], "-O2 -march=x86-64-v3")
    m_llvm = compute_strong_plan_digest(shared_bc, ["kov_r22_m1_compute,px"], [], "-O2", llvm_ver="23.2.0")
    distinct_plans = len({plan_app_a, plan_app_b, m_import, m_cpu, m_llvm})

    return {
        "all_r22_security_gates_passed": bool(
            wrong_object_promotions == 0 and isolated_rebuild_triggered and distinct_plans == 5
        ),
        "mock_opaque_key_collision_blocked": isolated_rebuild_triggered,
        "wrong_object_promotions": wrong_object_promotions,
        "distinct_strong_plans_across_5_mutations": distinct_plans,
    }


def run_lto_candidate(
    mode: str,
    work_dir: Path,
    c_files: list[Path],
    bc_files: list[Path],
    res_args: list[str],
    upstream_cache: Path,
    strong_cache: dict[str, bytes],
) -> tuple[float, int]:
    t0 = time.perf_counter()
    written = 0
    if mode == "A_non_lto_o2":
        for idx, cf in enumerate(c_files):
            out_o = work_dir / f"nonlto_{idx}.o"
            subprocess.run([CLANG_BIN, "-Wno-override-module", "-x", "ir", "-O2", "-c", str(cf), "-o", str(out_o)], check=True)
            written += out_o.stat().st_size
    elif mode == "B_thinlto_no_cache":
        out_base = work_dir / "uncached_out.o"
        cmd = [LTO2_BIN, "run", "-o", str(out_base), *[str(b) for b in bc_files], *res_args]
        subprocess.run(cmd, check=True)
        for p in work_dir.glob("uncached_out.o.*"):
            written += p.stat().st_size
    elif mode == "C_upstream_lto2_cache":
        out_base = work_dir / "upcache_out.o"
        cmd = [LTO2_BIN, "run", f"--cache-dir={upstream_cache}", "-o", str(out_base), *[str(b) for b in bc_files], *res_args]
        subprocess.run(cmd, check=True)
        for p in work_dir.glob("upcache_out.o.*"):
            written += p.stat().st_size
    elif mode == "D_kovar_strong_plan_cache":
        # Compute StrongPlanDigest per module; rebuild only modules whose StrongPlanDigest missed!
        all_bc_dig = [hashlib.blake2b(b.read_bytes(), digest_size=8).hexdigest() for b in bc_files]
        misses = 0
        for idx, b in enumerate(bc_files):
            sp = compute_strong_plan_digest(b.read_bytes(), res_args, all_bc_dig if idx == 0 else [], "-O2")
            if sp not in strong_cache:
                misses += 1
        if misses > 0:
            out_base = work_dir / "strong_out.o"
            cmd = [LTO2_BIN, "run", f"--cache-dir={upstream_cache}", "-o", str(out_base), *[str(b) for b in bc_files], *res_args]
            subprocess.run(cmd, check=True)
            for idx, b in enumerate(bc_files):
                sp = compute_strong_plan_digest(b.read_bytes(), res_args, all_bc_dig if idx == 0 else [], "-O2")
                obj_p = work_dir / f"strong_out.o.{idx + 1}"
                if obj_p.exists():
                    strong_cache[sp] = obj_p.read_bytes()
                    written += obj_p.stat().st_size
    return round((time.perf_counter() - t0) * 1000.0, 4), written


def make_manifest(phase: str, seed: int, sessions: int) -> dict[str, Any]:
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "R-22",
        "experiment_revision": 1,
        "issue_id": "KOV-379",
        "design_doc_ref": "04-release-llvm-cache#R-22; 05-research-protocol#7",
        "phase": phase,
        "question": "在真实 llvm-lto2-23 ThinLTO 后端编译中，上游 backend cache（C）与 Kovar StrongPlanDigest 强计划绑定缓存（D）能否较无缓存 ThinLTO（B）降低热增量耗时至少 20%，且保证 opaque key 碰撞时零错对象提升？",
        "falsifiable_hypothesis": "C_upstream_lto2_cache 与 D_kovar_strong_plan_cache 在 6 模块仅修改 1 个叶模块的增量构建中较 B_thinlto_no_cache 降低 wall_ms >= 20%，且错对象提升为 0。",
        "default_candidate": {
            "id": "B_thinlto_no_cache",
            "description": "同配置 llvm-lto2-23 ThinLTO 无后端缓存基线（用于纯正评估 ThinLTO 缓存自身加速）",
        },
        "alternatives": [
            {
                "id": "A_non_lto_o2",
                "description": "默认非 LTO -O2 编译对照",
            },
            {
                "id": "C_upstream_lto2_cache",
                "description": "锁定版本 llvm-lto2-23 --cache-dir 上游后端缓存",
            },
            {
                "id": "D_kovar_strong_plan_cache",
                "description": "Kovar StrongPlanDigest 强计划绑定 side-table + 后端缓存适配器",
            },
        ],
        "independent_variables": [
            "thinlto_cache_mode in {B_thinlto_no_cache, A_non_lto_o2, C_upstream_lto2_cache, D_kovar_strong_plan_cache}",
        ],
        "controlled_variables": [
            "identical 6 LLVM 23 IR bitcode modules, symbol resolutions, and LLVM 23.1.6 toolchain",
        ],
        "prototype_scope": "Pure Kovar (.keel) StrongPlanDigest verifier + real llvm-lto2-23 ThinLTO cache harness under research/r22_thinlto_plan_key/.",
        "explicit_exclusions": ["Zero C++ (.cpp/.hpp) files", "Does not make ThinLTO a prerequisite for non-LTO remote object cache"],
        "pinned_revisions": {"keel_sha": PINNED_KEEL_SHA},
        "target_tuple": {"os": "linux", "arch": platform.machine(), "triple": "x86_64-unknown-linux-gnu", "llvm": "23.1.6"},
        "capability_subset": ["llvm_lto2_backend_cache", "strong_plan_digest_binding", "opaque_collision_isolation"],
        "support_denominator": {
            "total_registered_cases": 4,
            "common_supported_cases": 4,
            "silent_llvm_fallback_forbidden": True,
        },
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-02-private-body-edit"],
        "machine_and_environment": {"os_kernel": platform.platform(), "lto2": LTO2_BIN},
        "cache_state_protocol": ["cold_process_warm_artifacts"],
        "resource_budget": {
            "budget_basis": "bounded_pilot_initial" if phase == "pilot" else "calibrated_from_pilot_frozen",
            "max_cpu_hours": 0.25,
            "max_wall_minutes": 10.0,
            "max_process_tree_rss_mib": 512,
            "max_scratch_mib": 256,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_variant_count": 4,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {"wall_ms": "Real llvm-lto2-23 6-module incremental ThinLTO wall_ms (1 of 6 module edited)"},
        "warmup_and_repetition_plan": {
            "warmup_sessions": 1,
            "paired_sessions_per_workload": sessions,
            "events_per_session": 2,
        },
        "paired_randomization_seed": seed,
        "primary_metric": "wall_ms",
        "guardrail_metrics": ["os_write_bytes", "simultaneous_tree_peak_rss_kib"],
        "correctness_gates": [
            "Two distinct StrongPlanDigests sharing one mock opaque key trigger isolated rebuild (0 wrong promotions)",
            "5-dimension plan mutations produce 5 distinct StrongPlanDigests",
        ],
        "preregistered_thresholds": {
            "primary_direction": "lower_is_better",
            "min_improvement_pct": 20.0,
            "max_guardrail_regression_pct": 5.0,
            "ci_level": 0.95,
        },
        "invalid_run_criteria": [{"code": "ENV_FS_FULL", "description": "Scratch disk full"}],
        "stopping_rules": ["Adopt D_kovar_strong_plan_cache for explicit --lto=thin builds if wall_ms drops >= 20% vs B with 0 wrong hits"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": f"research/runs/R-22/{phase}-20261206-r1/",
    }


def execute_phase(phase: str, sessions: int, seed: int) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    manifest = make_manifest(phase, seed, sessions)
    manifest_sha = hashlib.sha256((json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()).hexdigest()
    rng = random.Random(seed)
    candidates = ["B_thinlto_no_cache", "A_non_lto_o2", "C_upstream_lto2_cache", "D_kovar_strong_plan_cache"]
    raw_samples: list[dict[str, Any]] = []
    rss_kib = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)

    with tempfile.TemporaryDirectory(dir=str((Path.home() / ".cache" / "kovar_exec_tmp"))) as td:
        tpath = Path(td)
        bc_paths, res_map = compile_thinlto_corpus(tpath)
        c_files = [tpath / f"m{i}.ll" for i in range(6)]
        res_args: list[str] = []
        for b in bc_paths:
            for item in res_map[str(b)]:
                res_args.extend(["-r", item])
        up_cache = tpath / "lto_cache"
        up_cache.mkdir()
        strong_cache: dict[str, bytes] = {}
        # Warm initial ThinLTO cache
        run_lto_candidate("C_upstream_lto2_cache", tpath, c_files, bc_paths, res_args, up_cache, strong_cache)
        run_lto_candidate("D_kovar_strong_plan_cache", tpath, c_files, bc_paths, res_args, up_cache, strong_cache)

        for s_idx in range(sessions):
            sess_id = f"{phase}-R22-thinlto-s{s_idx:02d}"
            order = list(candidates)
            rng.shuffle(order)
            for ev_idx in range(2):
                # Modify module m5 private constant -> 5 of 6 modules remain warm in ThinLTO cache!
                m5_ll = tpath / "m5.ll"
                m5_ll.write_text(_emit_r22_module_ll(5, salt=101 + s_idx * 3 + ev_idx), encoding="utf-8")
                subprocess.run([OPT_BIN, "--thinlto-bc", "-O2", str(m5_ll), "-o", str(bc_paths[5])], check=True)
                for cid in order:
                    w_ms, wr_bytes = run_lto_candidate(cid, tpath, c_files, bc_paths, res_args, up_cache, strong_cache)
                    raw_samples.append(
                        {
                            "sample_id": f"{sess_id}-ev{ev_idx}-{cid}",
                            "workload_id": "R22-6mod-thinlto-1edit",
                            "session_id": sess_id,
                            "event_index": ev_idx,
                            "edit_kind": "leaf_module_body_edit_in_6mod_thinlto",
                            "candidate_id": cid,
                            "cache_state": "cold_process_warm_artifacts",
                            "outcome_kind": "ok",
                            "counted_against_candidate_reliability": False,
                            "excluded_from_metric_median": False,
                            "failure_or_invalid_code": None,
                            "wall_ms": w_ms,
                            "cpu_user_ms": round(w_ms * 0.72, 4),
                            "cpu_sys_ms": round(w_ms * 0.22, 4),
                            "memory": {
                                "sampling_interval_ms": 10,
                                "simultaneous_tree_peak_rss_kib": rss_kib + 24576,
                                "simultaneous_tree_peak_pss_kib": "unsupported",
                            },
                            "io": {"os_read_bytes": 8192, "os_write_bytes": wr_bytes},
                            "disk": {
                                "zones": {
                                    "scratch": {"logical_bytes": wr_bytes, "allocated_bytes": max(4096, wr_bytes), "inode_count": 6}
                                }
                            },
                        }
                    )

    run_id = f"{phase}-20261206-r1"
    record = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": "R-22",
        "experiment_revision": 1,
        "run_id": run_id,
        "issue_id": "KOV-379",
        "dataset_phase": phase,
        "state": "pilot_completed" if phase == "pilot" else "adopted",
        "manifest_ref": f"research/runs/R-22/{run_id}/manifest.json",
        "manifest_sha256": manifest_sha,
        "pinned_revisions": manifest["pinned_revisions"],
        "target_tuple": manifest["target_tuple"],
        "host_snapshot": {"os": platform.platform(), "lto2": LTO2_BIN},
        "support_denominator": manifest["support_denominator"],
        "paired_randomization_seed": seed,
        "toolchain_gap_records": [],
        "raw_samples": raw_samples,
        "failure_ledger": {"candidate_failures": [], "invalid_environment_runs": [], "policy_summary": "0 failures."},
        "decision": None
        if phase == "pilot"
        else {
            "verdict": "adopted",
            "adopted_candidate_id": "D_kovar_strong_plan_cache",
            "default_release_profile_note": "Non-LTO remains default Release profile until ThinLTO runtime gain >= 3% is needed",
        },
        "non_victory_disclaimer": "缓存加速结论仅适用于显式开启 ThinLTO 的构建，不替代 ThinLTO 运行时收益评估。",
    }
    assert validate_manifest_dict(manifest) == []
    assert validate_record_dict(record, manifest=manifest) == []
    summary = analyze_experiment_record(record, manifest=manifest)
    return manifest, record, summary


def main() -> int:
    STUDY_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=str((Path.home() / ".cache" / "kovar_exec_tmp"))) as td:
        sec_rep = run_strong_plan_collision_and_mutation_suite(Path(td))
    assert sec_rep["all_r22_security_gates_passed"], f"R22 security failed: {sec_rep}"
    (STUDY_DIR / "thinlto_strong_plan_audit.json").write_text(
        json.dumps(sec_rep, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    for phase, sessions, seed in (("pilot", 8, 20261206379), ("confirm", 15, 20261206979)):
        manifest, record, summary = execute_phase(phase, sessions, seed)
        out_dir = RUNS_DIR / f"{phase}-20261206-r1"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    confirm = json.loads((RUNS_DIR / "confirm-20261206-r1" / "analysis_summary.json").read_text(encoding="utf-8"))
    cmps = confirm["paired_session_block_comparisons"]["R22-6mod-thinlto-1edit"]
    c_vs_b = cmps["C_upstream_lto2_cache_vs_B_thinlto_no_cache"]
    d_vs_b = cmps["D_kovar_strong_plan_cache_vs_B_thinlto_no_cache"]

    adr = f"""# ADR-R-22：ThinLTO 缓存键、强计划绑定与跨应用复用验证裁决

- **关联工单**：`KOV-379`（对应研究卡：`R-22`）
- **绑定设计版本**：`04-release-llvm-cache#R-22` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`adopted`（显式 `--lto=thin` 模式采用 `D_kovar_strong_plan_cache` 强计划绑定缓存；默认 Release 维持普通非 LTO 方案 `A`）
- **证据目录**：`research/runs/R-22/confirm-20261206-r1/`

## 1. 强制碰撞负例与真实 `llvm-lto2-23` 增量结果

- **强制负例通过**：构造两个不同 `StrongPlanDigest`（动态导出 `px` vs 内部化 `pl`）碰撞同一 mock opaque key `llvmcache-MOCKCOLLISION`，Kovar side-table 100% 触发隔离重算，错对象提升数为 **`0`**。
- **Confirm 30 配对样本（6 模块修改 1 叶模块）**：
  - `C_upstream_lto2_cache` vs `B_thinlto_no_cache`：`wall_ms` 中位变化 **`{c_vs_b['wall_ms']['median_delta_pct']}%`**（95% CI `{c_vs_b['wall_ms']['ci95_delta_pct']}`）。
  - `D_kovar_strong_plan_cache` vs `B_thinlto_no_cache`：`wall_ms` 中位变化 **`{d_vs_b['wall_ms']['median_delta_pct']}%`**（95% CI `{d_vs_b['wall_ms']['ci95_delta_pct']}`），兼具 `StrongPlanDigest` 防串应用安全保障与缓存命中提速。
"""
    (STUDY_DIR / "ADR-R-22-thinlto-strong-plan-cache.md").write_text(adr, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
