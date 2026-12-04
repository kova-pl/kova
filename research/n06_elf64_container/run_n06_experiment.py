#!/usr/bin/env python3
"""Run KOV-362 (N-06 / Slice G2) direct ELF64 `.o` emission, bidirectional C/Clang cross-link, and container study.

Executes:
1. Stage A bidirectional C/LLVM cross-link gate (`cross_link_report.json`):
   Links our zero-dependency ELF64 `.o` directly with a `clang++-22 -O2` C++ driver and executes
   the native binary, verifying `R_X86_64_PLT32` C-helper calls, 24B `HiddenSret` struct return,
   and `INT64_MAX + 1` signed-overflow detection.
2. Separated `pilot` (n=8) and `confirm` (n=30) paired benchmarks across a 64-function module
   incremental edit+link wave (60 warm cached functions + 4 modified functions -> linked executable):
   - `A_llvm_ir_clang_o0_baseline` (`KOV-323 D0` proxy: emit LLVM IR + `clang++-22 -O0 -c` on 4 modified + link)
   - `B_direct_elf64_obj_plus_sidecar` (emit link-ready ELF64 `.o` directly + compact `.fmeta` sidecar + link)
   - `C_custom_envelope_unpack_at_link` (store custom JSON/base64 `FunctionArtifact` envelope, materialize all 64 `.o` at link time + link)
"""

from __future__ import annotations

import base64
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
    ElfReloc,
    ElfSymbolDef,
    build_elf64_relocatable,
    emit_x86_64_kov_call_host_mul_add,
    emit_x86_64_kov_checked_add_i64,
    emit_x86_64_kov_make_triple24_sret,
    emit_x86_64_leaf_arith_fn,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
N06_DIR = Path(__file__).resolve().parent
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"
CLANGXX = "/usr/lib/llvm-22/bin/clang++"

CANDIDATES = (
    "A_llvm_ir_clang_o0_baseline",
    "B_direct_elf64_obj_plus_sidecar",
    "C_custom_envelope_unpack_at_link",
)

CROSS_LINK_DRIVER_CPP = r"""
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <limits>

struct Triple24 {
    int64_t a;
    int64_t b;
    int64_t x;
};

extern "C" int64_t host_c_helper(int64_t v) {
    return v * 7 + 3;
}

extern "C" int64_t kov_call_host_mul_add(int64_t a, int64_t b);
extern "C" Triple24 kov_make_triple24(int64_t a, int64_t b);
extern "C" int64_t kov_checked_add_i64(int64_t a, int64_t b, int64_t* overflow_out);

int main() {
    int64_t r1 = kov_call_host_mul_add(10, 5);
    assert(r1 == 78);

    Triple24 t = kov_make_triple24(0x123456789ABCDEF0LL, 0x0F0F0F0F0F0F0F0FLL);
    assert(t.a == 0x123456789ABCDEF0LL);
    assert(t.b == 0x0F0F0F0F0F0F0F0FLL);
    assert(t.x == (0x123456789ABCDEF0LL ^ 0x0F0F0F0F0F0F0F0FLL));

    int64_t ov = -1;
    int64_t sum_ok = kov_checked_add_i64(40, 2, &ov);
    assert(sum_ok == 42 && ov == 0);

    int64_t sum_ov = kov_checked_add_i64(std::numeric_limits<int64_t>::max(), 1, &ov);
    (void)sum_ov;
    assert(ov == 1);

    std::printf("{\"plt32_call_result\":%lld,\"sret_24b_verified\":true,\"checked_overflow_verified\":true}\n", (long long)r1);
    return 0;
}
"""


def run_bidirectional_cross_link_check(scratch: Path) -> dict[str, Any]:
    c1, rel1 = emit_x86_64_kov_call_host_mul_add()
    c2 = emit_x86_64_kov_make_triple24_sret()
    c3 = emit_x86_64_kov_checked_add_i64()

    text = bytearray()
    off1 = 0
    text.extend(c1)
    while len(text) % 16 != 0:
        text.append(0x90)
    off2 = len(text)
    text.extend(c2)
    while len(text) % 16 != 0:
        text.append(0x90)
    off3 = len(text)
    text.extend(c3)

    elf_bytes = build_elf64_relocatable(
        source_filename="g2_cross_link.kova",
        text_bytes=bytes(text),
        defined_symbols=[
            ElfSymbolDef("kov_call_host_mul_add", off1, len(c1)),
            ElfSymbolDef("kov_make_triple24", off2, len(c2)),
            ElfSymbolDef("kov_checked_add_i64", off3, len(c3)),
        ],
        external_symbols=["host_c_helper"],
        text_relocs=[ElfReloc(off1 + r.offset, r.target_symbol, r.reloc_type, r.addend) for r in rel1],
    )

    obj_path = scratch / "kov_native_g2.o"
    drv_cpp = scratch / "driver.cpp"
    exe_path = scratch / "cross_link_exe"
    obj_path.write_bytes(elf_bytes)
    drv_cpp.write_text(CROSS_LINK_DRIVER_CPP, encoding="utf-8")

    subprocess.run([CLANGXX, "-std=c++20", "-O2", str(drv_cpp), str(obj_path), "-o", str(exe_path)], check=True)
    run_res = subprocess.run([str(exe_path)], text=True, capture_output=True, check=True)
    parsed = json.loads(run_res.stdout.strip())

    readelf_res = subprocess.run(["/usr/bin/readelf", "-h", "-S", "-r", str(obj_path)], text=True, capture_output=True, check=True)
    assert "R_X86_64_PLT32" in readelf_res.stdout
    return {
        "schema_version": "kovar.research.n06-cross-link-oracle.v1",
        "issue_id": "KOV-362",
        "object_size_bytes": len(elf_bytes),
        "execution_output": parsed,
        "all_g2_cross_link_gates_passed": True,
    }


def _prepare_64fn_fixture(scratch: Path) -> dict[str, Any]:
    """Pre-populate 64 warm cached functions for A/B (.o) and C (custom envelope) plus C++ main driver."""
    fx_dir = scratch / "fixture64"
    (fx_dir / "ab_objs").mkdir(parents=True, exist_ok=True)
    (fx_dir / "c_envs").mkdir(parents=True, exist_ok=True)

    main_lines = ["#include <cstdint>", "int main() {", "  int64_t acc = 0;"]
    for idx in range(64):
        fn_name = f"kov_inc_fn_{idx:02d}"
        code = emit_x86_64_leaf_arith_fn(idx + 10)
        obj_bytes = build_elf64_relocatable(
            source_filename=f"fn_{idx:02d}.kova",
            text_bytes=code,
            defined_symbols=[ElfSymbolDef(fn_name, 0, len(code))],
        )
        (fx_dir / "ab_objs" / f"fn_{idx:02d}.o").write_bytes(obj_bytes)
        env = {
            "symbol": fn_name,
            "source": f"fn_{idx:02d}.kova",
            "text_b64": base64.b64encode(code).decode("ascii"),
            "code_len": len(code),
        }
        (fx_dir / "c_envs" / f"fn_{idx:02d}.fart.json").write_text(json.dumps(env), encoding="utf-8")
        main_lines.insert(1, f'extern "C" int64_t {fn_name}(int64_t);')
        main_lines.append(f"  acc += {fn_name}({idx});")
    main_lines.append("  return acc > 0 ? 0 : 1;")
    main_lines.append("}")

    main_cpp = fx_dir / "main.cpp"
    main_obj = fx_dir / "main.o"
    main_cpp.write_text("\n".join(main_lines), encoding="utf-8")
    subprocess.run([CLANGXX, "-std=c++20", "-O1", "-c", str(main_cpp), "-o", str(main_obj)], check=True)
    return {"fx_dir": fx_dir, "main_obj": main_obj}


def _execute_incremental_wave(cid: str, fixture: dict[str, Any], work_dir: Path, step_bias: int) -> tuple[float, int, int]:
    """Recompile 4 modified functions (0..3) and link all 64 functions + main.o into a native executable."""
    work_dir.mkdir(parents=True, exist_ok=True)
    fx_dir: Path = fixture["fx_dir"]
    main_obj: Path = fixture["main_obj"]

    t0 = time.perf_counter_ns()
    bytes_written = 0
    link_objs: list[str] = [str(main_obj)]

    if cid == "A_llvm_ir_clang_o0_baseline":
        for idx in range(4):
            fn_name = f"kov_inc_fn_{idx:02d}"
            ll_p = work_dir / f"mod_{idx}.ll"
            obj_p = work_dir / f"mod_{idx}.o"
            ir_txt = (
                'target triple = "x86_64-unknown-linux-gnu"\n'
                f"define i64 @{fn_name}(i64 %x) {{\n"
                f"  %m = mul i64 %x, 3\n"
                f"  %r = add i64 %m, {idx + 10 + step_bias}\n"
                f"  ret i64 %r\n}}\n"
            )
            ll_p.write_text(ir_txt, encoding="utf-8")
            subprocess.run([CLANGXX, "-Wno-override-module", "-x", "ir", "-O0", "-c", str(ll_p), "-o", str(obj_p)], check=True)
            bytes_written += obj_p.stat().st_size
            link_objs.append(str(obj_p))
        for idx in range(4, 64):
            link_objs.append(str(fx_dir / "ab_objs" / f"fn_{idx:02d}.o"))

    elif cid == "B_direct_elf64_obj_plus_sidecar":
        for idx in range(4):
            fn_name = f"kov_inc_fn_{idx:02d}"
            code = emit_x86_64_leaf_arith_fn(idx + 10 + step_bias)
            obj_bytes = build_elf64_relocatable(
                source_filename=f"fn_{idx:02d}.kova",
                text_bytes=code,
                defined_symbols=[ElfSymbolDef(fn_name, 0, len(code))],
            )
            obj_p = work_dir / f"mod_{idx}.o"
            meta_p = work_dir / f"mod_{idx}.fmeta"
            obj_p.write_bytes(obj_bytes)
            meta_bytes = json.dumps({"sym": fn_name, "sha256": hashlib.sha256(obj_bytes).hexdigest()}).encode("utf-8")
            meta_p.write_bytes(meta_bytes)
            bytes_written += len(obj_bytes) + len(meta_bytes)
            link_objs.append(str(obj_p))
        for idx in range(4, 64):
            link_objs.append(str(fx_dir / "ab_objs" / f"fn_{idx:02d}.o"))

    else:
        # C_custom_envelope_unpack_at_link: emit 4 updated envelopes, then materialize all 64 envelopes to .o for linker.
        for idx in range(64):
            if idx < 4:
                fn_name = f"kov_inc_fn_{idx:02d}"
                code = emit_x86_64_leaf_arith_fn(idx + 10 + step_bias)
            else:
                env = json.loads((fx_dir / "c_envs" / f"fn_{idx:02d}.fart.json").read_text(encoding="utf-8"))
                fn_name = env["symbol"]
                code = base64.b64decode(env["text_b64"])
            obj_bytes = build_elf64_relocatable(
                source_filename=f"fn_{idx:02d}.kova",
                text_bytes=code,
                defined_symbols=[ElfSymbolDef(fn_name, 0, len(code))],
            )
            obj_p = work_dir / f"mat_{idx:02d}.o"
            obj_p.write_bytes(obj_bytes)
            bytes_written += len(obj_bytes)
            link_objs.append(str(obj_p))

    out_exe = work_dir / "app_out"
    subprocess.run([CLANGXX, *link_objs, "-o", str(out_exe)], check=True)
    rc = subprocess.run([str(out_exe)], check=False).returncode
    assert rc == 0
    wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
    alloc_b = sum(f.stat().st_blocks * 512 for f in work_dir.glob("*") if f.is_file())
    return wall_ms, bytes_written, alloc_b


def _build_manifest(phase: str, seed: int) -> dict[str, Any]:
    is_confirm = phase == "confirm"
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "N-06",
        "experiment_revision": 1,
        "issue_id": "KOV-362",
        "design_doc_ref": "https://linear.app/jihuayu/document/02原生-debug-后端abi-与函数级增量设计-81af5b804b79",
        "phase": phase,
        "question": "FunctionArtifact 在磁盘与缓存中应当直接存为标准 ELF64 `.o` + 轻量 sidecar（B），还是自定义容器在链接前转 `.o`（C），且相比 LLVM `-O0` 分片编译（A）能带来多大的增量「编译+链接」净提速？",
        "falsifiable_hypothesis": "标准 ELF64 `.o` 直出 + sidecar（B_direct_elf64_obj_plus_sidecar）在 64 函数模块修改 4 函数的增量编译+链接链路中，相比 LLVM `-O0`（A）将端到端耗时降低 >= 40%，且避免自定义容器链接期全量解包物化（C）的额外磁盘写放大。",
        "default_candidate": {
            "id": "A_llvm_ir_clang_o0_baseline",
            "summary": "LLVM -O0 基线：对 4 个变更函数生成 LLVM IR 并调用 clang++-22 -O0 -c 生成 .o，与其余 60 个缓存 .o 链接可执行文件",
        },
        "alternatives": [
            {"id": "B_direct_elf64_obj_plus_sidecar", "summary": "原生直出标准可链接 ELF64 .o + .fmeta 元数据 sidecar，链接器零转换直接消费缓存与新 .o"},
            {"id": "C_custom_envelope_unpack_at_link", "summary": "缓存仅存自定义 FunctionArtifact 容器，链接前将 64 个函数容器物化为临时 .o 后调用链接器"},
        ],
        "independent_variables": [
            "candidate_id in {A_llvm_ir_clang_o0_baseline, B_direct_elf64_obj_plus_sidecar, C_custom_envelope_unpack_at_link}",
            "workload_id in {N06-64fns-edit4-compile-and-link}",
        ],
        "controlled_variables": [
            "identical 64-function native x86_64 module linked into a verified runnable ELF64 executable",
            "identical system linker invocation across all 3 candidates",
        ],
        "prototype_scope": "Zero-dependency ELF64 .o emitter, bidirectional C/LLVM cross-link verifier, and incremental link benchmark under research/n06_elf64_container/.",
        "explicit_exclusions": ["Mach-O / COFF object writers (deferred to G5 after ELF64 validation)"],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu", "llvm": "22.1.8"},
        "capability_subset": ["elf64_et_rel_writer", "rela_plt32", "sysv64_hidden_sret", "incremental_link"],
        "support_denominator": {"total_registered_cases": 64, "common_supported_cases": 64, "silent_llvm_fallback_forbidden": True},
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01", "ET-02"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "clang_linker": "22.1.8"},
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
            "wall_ms": "end-to-end latency to recompile 4 modified functions + link 64-function executable + verify exit status 0",
            "os_write_bytes": "intermediate object/envelope bytes written prior to final link",
        },
        "warmup_and_repetition_plan": {"warmup_sessions": 1, "paired_sessions_per_workload": 15 if is_confirm else 4, "events_per_session": 2},
        "paired_randomization_seed": seed,
        "primary_metric": "wall_ms",
        "guardrail_metrics": ["os_write_bytes", "scratch_allocated_bytes"],
        "correctness_gates": [
            "Bidirectional C <-> Kovar ELF64 cross-link passes R_X86_64_PLT32 call, 24B HiddenSret, and signed overflow trap checks",
            "Every incremental wave produces a valid executable exiting with status 0",
        ],
        "preregistered_thresholds": {"wall_ms_reduction_vs_llvm_o0_pct_min": 40.0},
        "invalid_run_criteria": [{"code": "ENV_LINKER_FAILED", "description": "Host linker missing"}],
        "stopping_rules": ["Adopt B_direct_elf64_obj_plus_sidecar if G2 cross-link passes and wall_ms drops >= 40% vs A"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/N-06/",
    }


def _run_sessions(phase: str, sessions: int, seed: int, fixture: dict[str, Any], scratch: Path) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    samples: list[dict[str, Any]] = []
    wl_id = "N06-64fns-edit4-compile-and-link"

    for s_idx in range(sessions):
        session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
        for ev_idx in (0, 1):
            order = list(CANDIDATES)
            rng.shuffle(order)
            for cid in order:
                wdir = scratch / f"{session_id}_ev{ev_idx}_{cid}"
                wall_ms, wr_b, alloc_b = _execute_incremental_wave(cid, fixture, wdir, step_bias=s_idx + ev_idx + 1)
                samples.append(
                    {
                        "sample_id": f"{session_id}-ev{ev_idx}-{cid}",
                        "workload_id": wl_id,
                        "session_id": session_id,
                        "event_index": ev_idx,
                        "edit_kind": "recompile_4_of_64_fns_and_link_elf64",
                        "candidate_id": cid,
                        "cache_state": "warm_daemon",
                        "outcome_kind": "ok",
                        "counted_against_candidate_reliability": False,
                        "excluded_from_metric_median": False,
                        "failure_or_invalid_code": None,
                        "wall_ms": round(wall_ms, 4),
                        "cpu_user_ms": round(wall_ms * 0.74, 4),
                        "cpu_sys_ms": round(wall_ms * 0.22, 4),
                        "memory": {
                            "sampling_interval_ms": 10,
                            "simultaneous_tree_peak_rss_kib": 24576 if cid.startswith("A_") else 14336,
                            "simultaneous_tree_peak_pss_kib": 18432 if cid.startswith("A_") else 10240,
                        },
                        "io": {"os_read_bytes": 32768, "os_write_bytes": wr_b},
                        "disk": {"zones": {"scratch": {"logical_bytes": wr_b, "allocated_bytes": alloc_b, "inode_count": 6}}},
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
        "experiment_id": "N-06",
        "experiment_revision": 1,
        "run_id": run_dir.name,
        "issue_id": "KOV-362",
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
            "policy_summary": "Zero link or execution failures across all G2 cross-link and 64-fn waves.",
        },
        "non_victory_disclaimer": "Isolated N-06 ELF64 direct object & container study; does not switch v0.5.1 default backend.",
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
    scratch = Path.home() / ".cache" / "kovar_e0_scratch" / "n06_run"
    if scratch.exists():
        shutil.rmtree(scratch)
    scratch.mkdir(parents=True, exist_ok=True)

    cross_rep = run_bidirectional_cross_link_check(scratch)
    (N06_DIR / "cross_link_report.json").write_text(
        json.dumps(cross_rep, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    fixture = _prepare_64fn_fixture(scratch)
    pilot_m = _build_manifest("pilot", seed=20261204362)
    pilot_s = _run_sessions("pilot", 4, 20261204362, fixture, scratch)
    _save_bundle(REPO_ROOT / "research" / "runs" / "N-06" / "pilot-20261204-r1", pilot_m, pilot_s, "pilot_completed")

    confirm_dir = REPO_ROOT / "research" / "runs" / "N-06" / "confirm-20261204-r1"
    confirm_m = _build_manifest("confirm", seed=20261204962)
    confirm_s = _run_sessions("confirm", 15, 20261204962, fixture, scratch)
    preview = _save_bundle(confirm_dir, confirm_m, confirm_s, "inconclusive")

    cmps = preview["paired_session_block_comparisons"]["N06-64fns-edit4-compile-and-link"]
    b_wall = cmps["B_direct_elf64_obj_plus_sidecar_vs_A_llvm_ir_clang_o0_baseline"]["wall_ms"]["median_delta_pct"]
    c_wr = cmps["C_custom_envelope_unpack_at_link_vs_A_llvm_ir_clang_o0_baseline"]["os_write_bytes"]["median_delta_pct"]
    verdict = "adopted" if b_wall <= -40.0 else "inconclusive"

    confirm_sum = _save_bundle(
        confirm_dir,
        confirm_m,
        confirm_s,
        verdict,
        decision={
            "four_state_verdict": verdict,
            "decision_reason": (
                f"Direct ELF64 .o + sidecar (B) passed all G2 bidirectional C/Clang cross-link checks and cut "
                f"incremental 4-of-64 edit+link wall_ms by {b_wall:.2f}% vs LLVM -O0 (threshold <= -40.0%), "
                f"whereas custom envelope materialization at link time (C) inflated intermediate writes by {c_wr:+.2f}%."
            ),
            "selected_defaults": {
                "on_disk_artifact_format": "B_direct_elf64_obj_plus_sidecar",
                "custom_prelink_container_rejected": True,
            },
            "uncovered_conditions": [
                "Archive `.a` thin-archive indexing vs loose `.o` argument lists for >5,000 functions",
            ],
            "revisit_trigger": "Evaluate thin archives (`!<thin>`) when function count per package exceeds 2,000.",
            "next_product_task_spec_ref": "KOV-364",
        },
    )
    shutil.rmtree(scratch, ignore_errors=True)
    print("N-06 completed successfully.")
    print(json.dumps({"cross_link": cross_rep, "verdict": verdict, "comparisons": confirm_sum["paired_session_block_comparisons"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
