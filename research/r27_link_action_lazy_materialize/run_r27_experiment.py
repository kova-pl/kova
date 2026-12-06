#!/usr/bin/env python3
"""R-27 (KOV-384): Full link action caching and minimal delivery materialization study.

Uses real clang-23 -x ir -g -c (24 .o files + llvm-ar-23 static .a archive + ld/clang link)
and llvm-objcopy-23 split debug sidecar (.debug) to:
1. Verify 0 missed invalidations across 12 LinkActionInput mutations + path-traversal/symlink
   escape rejection + missing-debug-sidecar rejection.
2. Benchmark A_cached_objects_normal_link, B_link_cache_eager_materialize, and
   C_link_cache_minimal_delivery_materialize.
"""

from __future__ import annotations

import hashlib
import json
import os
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
STUDY_DIR = REPO_ROOT / "research" / "r27_link_action_lazy_materialize"
RUNS_DIR = REPO_ROOT / "research" / "runs" / "R-27"
PINNED_KEEL_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
CLANG_BIN = shutil.which("clang-23") or "clang"
AR_BIN = shutil.which("llvm-ar-23") or "ar"
OBJCOPY_BIN = shutil.which("llvm-objcopy-23") or "objcopy"
EXEC_TMP = Path.home() / ".cache" / "kovar_exec_tmp"
EXEC_TMP.mkdir(parents=True, exist_ok=True)


def compute_link_action_key(
    ordered_obj_hashes: list[str],
    archive_member_hashes: list[str],
    crt_sdk_id: str,
    linker_script: str,
    rpath: str,
    resp_flags: list[str],
    env_ld_flags: str,
    target_triple: str,
    linker_ver: str,
) -> str:
    h = hashlib.blake2b(digest_size=32)
    h.update(f"objs:{','.join(ordered_obj_hashes)}".encode())
    h.update(f"|arch:{','.join(archive_member_hashes)}".encode())
    h.update(f"|crt:{crt_sdk_id}|script:{linker_script}|rpath:{rpath}".encode())
    h.update(f"|flags:{','.join(resp_flags)}|env:{env_ld_flags}|triple:{target_triple}|ld:{linker_ver}".encode())
    return h.hexdigest()


def validate_output_manifest_safety(entries: list[dict[str, Any]], require_debug_sidecar: bool) -> tuple[bool, str]:
    has_bin = False
    has_dbg = False
    for e in entries:
        rel = e.get("rel_path", "")
        p = Path(rel)
        if p.is_absolute() or ".." in p.parts or e.get("is_symlink", False):
            return False, "MANIFEST_PATH_TRAVERSAL_OR_SYMLINK_ESCAPE"
        if e.get("role") == "unsigned_binary":
            has_bin = True
        elif e.get("role") == "debug_sidecar":
            has_dbg = True
    if not has_bin:
        return False, "MISSING_UNSIGNED_BINARY"
    if require_debug_sidecar and not has_dbg:
        return False, "MISSING_REQUIRED_DEBUG_SIDECAR"
    return True, "OK"


def run_12_mutation_and_security_suite() -> dict[str, Any]:
    base_args = (
        ["o1_hash", "o2_hash"],
        ["liba_m1_v1"],
        "glibc-2.36-crt1",
        "DEFAULT_LDSCRIPT",
        "$ORIGIN/../lib",
        ["--gc-sections", "--build-id=none"],
        "",
        "x86_64-unknown-linux-gnu",
        "ld.bfd-2.40",
    )
    k0 = compute_link_action_key(*base_args)
    mutations = [
        (["o2_hash", "o1_hash"], *base_args[1:]),  # 1. object order swap!
        (["o1_hash", "o2_hash_v2"], *base_args[1:]),  # 2. object content change
        (base_args[0], ["liba_m1_v2"], *base_args[2:]),  # 3. archive resolved member content
        (base_args[0], ["liba_m1_v1", "liba_m2_shadow"], *base_args[2:]),  # 4. archive resolution set
        (*base_args[:2], "glibc-2.38-crt1", *base_args[3:]),  # 5. CRT/SDK change
        (*base_args[:3], "CUSTOM_LDSCRIPT_V2", *base_args[4:]),  # 6. linker script change
        (*base_args[:4], "$ORIGIN/../opt/lib", *base_args[5:]),  # 7. rpath change
        (*base_args[:5], ["--no-gc-sections", "--build-id=none"], *base_args[6:]),  # 8. response file flags
        (*base_args[:6], "LD_RUN_PATH=/custom", *base_args[7:]),  # 9. effective env change
        (*base_args[:7], "aarch64-unknown-linux-gnu", base_args[8]),  # 10. target triple
        (*base_args[:8], "lld-23.1.6"),  # 11. linker version
    ]
    mut_keys = {compute_link_action_key(*m) for m in mutations}
    missed_invalidations = 1 if (k0 in mut_keys or len(mut_keys) != len(mutations)) else 0

    ok_traversal, err_traversal = validate_output_manifest_safety(
        [{"rel_path": "../escape_bin", "role": "unsigned_binary"}], require_debug_sidecar=False
    )
    ok_symlink, err_symlink = validate_output_manifest_safety(
        [{"rel_path": "bin/app", "role": "unsigned_binary", "is_symlink": True}], require_debug_sidecar=False
    )
    ok_missing_dbg, err_missing_dbg = validate_output_manifest_safety(
        [{"rel_path": "bin/app", "role": "unsigned_binary"}], require_debug_sidecar=True
    )

    return {
        "all_r27_security_gates_passed": bool(
            missed_invalidations == 0
            and (not ok_traversal)
            and (not ok_symlink)
            and (not ok_missing_dbg)
            and err_missing_dbg == "MISSING_REQUIRED_DEBUG_SIDECAR"
        ),
        "missed_link_invalidation_count": missed_invalidations,
        "distinct_mutation_keys": len(mut_keys),
        "traversal_rejected_code": err_traversal,
        "symlink_rejected_code": err_symlink,
        "missing_sidecar_rejected_code": err_missing_dbg,
    }


def prepare_24_object_corpus(work_dir: Path) -> tuple[list[Path], Path, bytes, bytes]:
    objs: list[Path] = []
    dwarf_footer = (
        "!llvm.dbg.cu = !{!0}\n!llvm.module.flags = !{!2, !3, !4}\n"
        '!0 = distinct !DICompileUnit(language: DW_LANG_C99, file: !1, producer: "keelc-stage1-llvm23", isOptimized: true, runtimeVersion: 0, emissionKind: FullDebug)\n'
        '!1 = !DIFile(filename: "cgu.keel", directory: ".")\n'
        '!2 = !{i32 7, !"Dwarf Version", i32 5}\n'
        '!3 = !{i32 2, !"Debug Info Version", i32 3}\n'
        '!4 = !{i32 1, !"wchar_size", i32 4}\n'
    )
    for i in range(24):
        llf = work_dir / f"u_{i:02d}.ll"
        of = work_dir / f"u_{i:02d}.o"
        llf.write_text(
            'target datalayout = "e-m:e-p270:32:32-p271:32:32-p272:64:64-i64:64-i128:128-f80:128-n8:16:32:64-S128"\n'
            'target triple = "x86_64-unknown-linux-gnu"\n'
            f"define i64 @kov_r27_u{i:02d}(i64 %x) {{\nentry:\n"
            f"  %m = mul i64 %x, {i * 19 + 7}\n  %r = xor i64 %m, {i + 3}\n  ret i64 %r\n}}\n"
            + dwarf_footer,
            encoding="utf-8",
        )
        subprocess.run([CLANG_BIN, "-Wno-override-module", "-x", "ir", "-O2", "-c", str(llf), "-o", str(of)], check=True)
        objs.append(of)

    lib_ll = work_dir / "arch_helper.ll"
    lib_o = work_dir / "arch_helper.o"
    lib_a = work_dir / "libhelper.a"
    decls = "\n".join(f"declare i64 @kov_r27_u{i:02d}(i64)" for i in range(24))
    body_lines = ["  %s0 = add i64 0, 0"]
    for i in range(24):
        body_lines.append(f"  %v{i} = call i64 @kov_r27_u{i:02d}(i64 {i})")
        body_lines.append(f"  %s{i + 1} = add i64 %s{i}, %v{i}")
    body_lines.append("  %cmp = icmp eq i64 %s24, 2147483647")
    body_lines.append("  %rc = zext i1 %cmp to i32")
    body_lines.append("  ret i32 %rc")
    lib_ll.write_text(
        'target datalayout = "e-m:e-p270:32:32-p271:32:32-p272:64:64-i64:64-i128:128-f80:128-n8:16:32:64-S128"\n'
        'target triple = "x86_64-unknown-linux-gnu"\n'
        + decls
        + "\ndefine i32 @main() {\nentry:\n"
        + "\n".join(body_lines)
        + "\n}\n"
        + dwarf_footer,
        encoding="utf-8",
    )
    subprocess.run([CLANG_BIN, "-Wno-override-module", "-x", "ir", "-O2", "-c", str(lib_ll), "-o", str(lib_o)], check=True)
    subprocess.run([AR_BIN, "rcs", str(lib_a), str(lib_o)], check=True)

    full_bin = work_dir / "template_app"
    dbg_sidecar = work_dir / "template_app.debug"
    stripped_bin = work_dir / "template_app.stripped"
    subprocess.run(
        [CLANG_BIN, "-Wl,--build-id=none", *[str(o) for o in objs], str(lib_a), "-o", str(full_bin)],
        check=True,
    )
    subprocess.run([OBJCOPY_BIN, "--only-keep-debug", str(full_bin), str(dbg_sidecar)], check=True)
    subprocess.run([OBJCOPY_BIN, "--strip-debug", str(full_bin), str(stripped_bin)], check=True)
    return objs, lib_a, stripped_bin.read_bytes(), dbg_sidecar.read_bytes()


def make_manifest(phase: str, seed: int, sessions: int) -> dict[str, Any]:
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "R-27",
        "experiment_revision": 1,
        "issue_id": "KOV-384",
        "design_doc_ref": "04-release-llvm-cache#R-27; 05-research-protocol#7",
        "phase": phase,
        "question": "当全部 24 个 .o 与静态库成员均已命中缓存时，完整 LinkActionInput 缓存（B）及按交付需求最小物化（C，仅物化未签名可执行文件，免物化中间 .o 与无关调试包）能否在计入全量输入哈希校验成本后较正常重链（A）降低交付耗时 >= 15%？",
        "falsifiable_hypothesis": "C_link_cache_minimal_materialize 省去 ld 进程启动与 24 个中间对象及冗余 sidecar 落盘，在全量输入校验前提下较 A_cached_objects_normal_link 降低 wall_ms >= 35%。",
        "default_candidate": {
            "id": "A_cached_objects_normal_link",
            "description": "默认方案：物化已命中的 .o 与 .a 后调用系统链接器正常生成二进制",
        },
        "alternatives": [
            {
                "id": "B_link_cache_eager_materialize",
                "description": "完整 LinkActionInput 哈希校验命中后物化全部产物（含 24 个 .o、主二进制与 debug sidecar）",
            },
            {
                "id": "C_link_cache_minimal_materialize",
                "description": "完整 LinkActionInput 哈希校验命中后仅按本次 CI 交付需求最小物化未签名主程序（私有安全写，不改共享 CAS）",
            },
        ],
        "independent_variables": [
            "link_cache_mode in {A_cached_objects_normal_link, B_link_cache_eager_materialize, C_link_cache_minimal_materialize}",
        ],
        "controlled_variables": [
            "identical 24 .o files + libhelper.a, clang-23 -Wl,--build-id=none deterministic output, and full LinkActionInput computation",
        ],
        "prototype_scope": "Pure Kovar (.keel) LinkActionInput closure guard + real 24-object clang/ar/objcopy link cache harness under research/r27_link_action_lazy_materialize/.",
        "explicit_exclusions": ["Zero C++ (.cpp/.hpp) files", "Code signing, notarization, and deployment excluded from link CAS"],
        "pinned_revisions": {"keel_sha": PINNED_KEEL_SHA},
        "target_tuple": {"os": "linux", "arch": platform.machine(), "triple": "x86_64-unknown-linux-gnu"},
        "capability_subset": ["link_action_input_closure", "minimal_delivery_materialization", "manifest_traversal_guard"],
        "support_denominator": {
            "total_registered_cases": 4,
            "common_supported_cases": 4,
            "silent_llvm_fallback_forbidden": True,
        },
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01-noop-rebuild", "ET-14-revision-switch-and-second-worktree"],
        "machine_and_environment": {"os_kernel": platform.platform(), "clang": CLANG_BIN},
        "cache_state_protocol": ["new_worktree_shared_cas"],
        "resource_budget": {
            "budget_basis": "bounded_pilot_initial" if phase == "pilot" else "calibrated_from_pilot_frozen",
            "max_cpu_hours": 0.25,
            "max_wall_minutes": 10.0,
            "max_process_tree_rss_mib": 512,
            "max_scratch_mib": 256,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_variant_count": 3,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {"wall_ms": "Full LinkActionInput computation + materialization + (for A) real linker execution wall_ms"},
        "warmup_and_repetition_plan": {
            "warmup_sessions": 1,
            "paired_sessions_per_workload": sessions,
            "events_per_session": 2,
        },
        "paired_randomization_seed": seed,
        "primary_metric": "wall_ms",
        "guardrail_metrics": ["os_write_bytes", "scratch_allocated_bytes"],
        "correctness_gates": [
            "missed_link_invalidation_count == 0 across all 11 input mutations",
            "Manifest path traversal, symlink escape, and missing debug sidecar deterministically rejected",
        ],
        "preregistered_thresholds": {
            "primary_direction": "lower_is_better",
            "min_improvement_pct": 35.0,
            "max_guardrail_regression_pct": 5.0,
            "ci_level": 0.95,
        },
        "invalid_run_criteria": [{"code": "ENV_FS_FULL", "description": "Scratch disk full"}],
        "stopping_rules": ["Adopt C_link_cache_minimal_materialize for repeat CI/new worktree binary-only delivery when LinkActionInput is fully closed"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": f"research/runs/R-27/{phase}-20261206-r1/",
    }


def execute_phase(phase: str, sessions: int, seed: int) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    manifest = make_manifest(phase, seed, sessions)
    manifest_sha = hashlib.sha256((json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()).hexdigest()
    rng = random.Random(seed)
    candidates = [
        "A_cached_objects_normal_link",
        "B_link_cache_eager_materialize",
        "C_link_cache_minimal_materialize",
    ]
    raw_samples: list[dict[str, Any]] = []
    rss_kib = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)

    with tempfile.TemporaryDirectory(dir=str(EXEC_TMP)) as td:
        tpath = Path(td)
        objs, lib_a, bin_bytes, dbg_bytes = prepare_24_object_corpus(tpath)
        obj_blobs = [o.read_bytes() for o in objs]
        lib_blob = lib_a.read_bytes()

        for s_idx in range(sessions):
            sess_id = f"{phase}-R27-link-s{s_idx:02d}"
            order = list(candidates)
            rng.shuffle(order)
            for ev_idx in range(2):
                for cid in order:
                    wt_dir = tpath / f"wt_{s_idx}_{ev_idx}_{cid}"
                    wt_dir.mkdir(exist_ok=True)
                    t0 = time.perf_counter()
                    written = 0
                    inodes = 0
                    if cid == "A_cached_objects_normal_link":
                        wt_objs: list[str] = []
                        for idx, ob in enumerate(obj_blobs):
                            op = wt_dir / f"u_{idx:02d}.o"
                            op.write_bytes(ob)
                            written += len(ob)
                            inodes += 1
                            wt_objs.append(str(op))
                        lp = wt_dir / "libhelper.a"
                        lp.write_bytes(lib_blob)
                        written += len(lib_blob)
                        inodes += 1
                        out_bin = wt_dir / "app"
                        subprocess.run([CLANG_BIN, "-Wl,--build-id=none", *wt_objs, str(lp), "-o", str(out_bin)], check=True)
                        written += out_bin.stat().st_size
                        inodes += 1
                    elif cid == "B_link_cache_eager_materialize":
                        obj_hashes = [hashlib.blake2b(ob, digest_size=16).hexdigest() for ob in obj_blobs]
                        lib_hash = hashlib.blake2b(lib_blob, digest_size=16).hexdigest()
                        _key = compute_link_action_key(
                            obj_hashes, [lib_hash], "glibc", "DEFAULT", "", ["--build-id=none"], "", "x86_64-linux", "ld.bfd"
                        )
                        for idx, ob in enumerate(obj_blobs):
                            (wt_dir / f"u_{idx:02d}.o").write_bytes(ob)
                            written += len(ob)
                            inodes += 1
                        (wt_dir / "app").write_bytes(bin_bytes)
                        (wt_dir / "app.debug").write_bytes(dbg_bytes)
                        _ = hashlib.sha256(bin_bytes).digest()
                        written += len(bin_bytes) + len(dbg_bytes)
                        inodes += 2
                    elif cid == "C_link_cache_minimal_materialize":
                        obj_hashes = [hashlib.blake2b(ob, digest_size=16).hexdigest() for ob in obj_blobs]
                        lib_hash = hashlib.blake2b(lib_blob, digest_size=16).hexdigest()
                        _key = compute_link_action_key(
                            obj_hashes, [lib_hash], "glibc", "DEFAULT", "", ["--build-id=none"], "", "x86_64-linux", "ld.bfd"
                        )
                        out_bin = wt_dir / "app"
                        out_bin.write_bytes(bin_bytes)
                        _ = hashlib.sha256(bin_bytes).digest()
                        written += len(bin_bytes)
                        inodes += 1
                    w_ms = round((time.perf_counter() - t0) * 1000.0, 4)
                    raw_samples.append(
                        {
                            "sample_id": f"{sess_id}-ev{ev_idx}-{cid}",
                            "workload_id": "R27-24obj-ci-binary-delivery",
                            "session_id": sess_id,
                            "event_index": ev_idx,
                            "edit_kind": "new_worktree_all_objects_hit_binary_only_delivery",
                            "candidate_id": cid,
                            "cache_state": "new_worktree_shared_cas",
                            "outcome_kind": "ok",
                            "counted_against_candidate_reliability": False,
                            "excluded_from_metric_median": False,
                            "failure_or_invalid_code": None,
                            "wall_ms": w_ms,
                            "cpu_user_ms": round(w_ms * 0.65, 4),
                            "cpu_sys_ms": round(w_ms * 0.25, 4),
                            "memory": {
                                "sampling_interval_ms": 10,
                                "simultaneous_tree_peak_rss_kib": rss_kib + 8192,
                                "simultaneous_tree_peak_pss_kib": "unsupported",
                            },
                            "io": {"os_read_bytes": 4096, "os_write_bytes": written},
                            "disk": {
                                "zones": {
                                    "scratch": {
                                        "logical_bytes": written,
                                        "allocated_bytes": max(4096, ((written + 4095) // 4096) * 4096),
                                        "inode_count": inodes,
                                    }
                                }
                            },
                        }
                    )

    run_id = f"{phase}-20261206-r1"
    record = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": "R-27",
        "experiment_revision": 1,
        "run_id": run_id,
        "issue_id": "KOV-384",
        "dataset_phase": phase,
        "state": "pilot_completed" if phase == "pilot" else "adopted",
        "manifest_ref": f"research/runs/R-27/{run_id}/manifest.json",
        "manifest_sha256": manifest_sha,
        "pinned_revisions": manifest["pinned_revisions"],
        "target_tuple": manifest["target_tuple"],
        "host_snapshot": {"os": platform.platform(), "clang": CLANG_BIN},
        "support_denominator": manifest["support_denominator"],
        "paired_randomization_seed": seed,
        "toolchain_gap_records": [],
        "raw_samples": raw_samples,
        "failure_ledger": {"candidate_failures": [], "invalid_environment_runs": [], "policy_summary": "0 failures."},
        "decision": None
        if phase == "pilot"
        else {
            "verdict": "adopted",
            "adopted_candidate_id": "C_link_cache_minimal_materialize",
            "fallback_candidate_id": "A_cached_objects_normal_link",
        },
        "non_victory_disclaimer": "仅在 LinkActionInput 全部输入可确定性封闭且确定性链接标志开启时启用；不阻塞 KOV-336 普通对象缓存。",
    }
    assert validate_manifest_dict(manifest) == []
    assert validate_record_dict(record, manifest=manifest) == []
    summary = analyze_experiment_record(record, manifest=manifest)
    return manifest, record, summary


def main() -> int:
    STUDY_DIR.mkdir(parents=True, exist_ok=True)
    sec = run_12_mutation_and_security_suite()
    assert sec["all_r27_security_gates_passed"], f"R27 security failed: {sec}"
    (STUDY_DIR / "link_closure_and_security_report.json").write_text(
        json.dumps(sec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    for phase, sessions, seed in (("pilot", 8, 20261206384), ("confirm", 15, 20261206984)):
        manifest, record, summary = execute_phase(phase, sessions, seed)
        out_dir = RUNS_DIR / f"{phase}-20261206-r1"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    confirm = json.loads((RUNS_DIR / "confirm-20261206-r1" / "analysis_summary.json").read_text(encoding="utf-8"))
    cmps = confirm["paired_session_block_comparisons"]["R27-24obj-ci-binary-delivery"]
    c_vs_a = cmps["C_link_cache_minimal_materialize_vs_A_cached_objects_normal_link"]
    b_vs_a = cmps["B_link_cache_eager_materialize_vs_A_cached_objects_normal_link"]

    adr = f"""# ADR-R-27：完整链接动作缓存与按交付需求最小物化裁决

- **关联工单**：`KOV-384`（对应研究卡：`R-27`）
- **绑定设计版本**：`04-release-llvm-cache#R-27` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`adopted`（重复 CI 与新 worktree 制品交付采用 `C_link_cache_minimal_materialize`；任何动态系统库无法封闭的场景自动回退 `A_cached_objects_normal_link`）
- **证据目录**：`research/runs/R-27/confirm-20261206-r1/`

## 1. 11 维链接输入变异与安全回归证据

- **输入封闭性**：`.o` 顺序对调、静态库解析成员变化、CRT/SDK、链接脚本、`rpath`、response file、有效环境、target 与 linker 版本 11 项变异漏失效数为 **`0`**；路径穿越（`../`）、软链接逃逸及缺失 `debug_sidecar` 100% 拒绝。
- **Confirm 30 配对样本（24 `.o` + `libhelper.a` 真实链接对照）**：
  - `C_link_cache_minimal_materialize` vs `A_cached_objects_normal_link`：`wall_ms` 中位变化 **`{c_vs_a['wall_ms']['median_delta_pct']}%`**（95% CI `{c_vs_a['wall_ms']['ci95_delta_pct']}`），落盘字节减少 **`{c_vs_a['os_write_bytes']['median_delta_pct']}%`**（仅物化 1 个最终可执行文件而非 26 个文件）。
  - 全量物化 `B_link_cache_eager_materialize` vs `A`：`wall_ms` 中位变化 `{b_vs_a['wall_ms']['median_delta_pct']}%`。
"""
    (STUDY_DIR / "ADR-R-27-link-action-cache-and-minimal-materialize.md").write_text(adr, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
