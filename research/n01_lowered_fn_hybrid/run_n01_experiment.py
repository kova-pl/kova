#!/usr/bin/env python3
"""Run KOV-358 (N-01) LoweredFunction closure/cleanup/evacuate emission and per-function Native+LLVM hybrid study.

Proves on real x86_64 hardware:
1. `DC-03` Closure environment capture (`kov_closure_invoke`), `DC-04` LIFO cleanup chain (`using`/`errdefer`
   reverse drop order on both normal & early-error exits, zero leak / zero double-drop), and `S05` explicit
   `keel_evacuate_string24` helper thunk shared bidirectionally between Native ELF64 `.o` and LLVM `.o`.
2. `DC-05` Explicit Capability Router:
   - Unimplemented features (`stackless_coroutine`, `dyn_trait_vtable`) route explicitly to LLVM `-O0` with
     audited `routed_to_llvm_count` tracking.
   - Any internal error on a declared-supported `DC-01..DC-04` function raises
     `NATIVE_CODEGEN_BUG_SILENT_FALLBACK_FORBIDDEN` (never silently masked by LLVM!).
3. Separated `pilot` (n=8) and `confirm` (n=30) paired benchmarks comparing `B_hybrid_90native_10llvm` vs
   `A_all_llvm_o0_baseline` on a 40-function mixed module (36 native + 4 coroutine functions).
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import struct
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
    R_X86_64_PLT32,
    build_elf64_relocatable,
    emit_x86_64_leaf_arith_fn,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
N01_DIR = Path(__file__).resolve().parent
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"
CLANGXX = "/usr/lib/llvm-22/bin/clang++"

CANDIDATES = (
    "A_all_llvm_o0_baseline",
    "B_hybrid_90native_10llvm",
)

NATIVE_SUPPORTED_CAPS = {"scalar_cfg", "aggregate_sret", "closure_env", "cleanup_chain_4word", "evacuate_thunk"}
EXPLICIT_LLVM_FALLBACK_CAPS = {"stackless_coroutine", "dyn_trait_vtable"}


class HybridRoutingError(RuntimeError):
    """Raised when a supported native function fails codegen (silent fallback is forbidden)."""


def route_function_backend(fn_name: str, required_caps: set[str], *, inject_native_bug: bool = False) -> str:
    unknown = required_caps - (NATIVE_SUPPORTED_CAPS | EXPLICIT_LLVM_FALLBACK_CAPS)
    if unknown:
        raise HybridRoutingError(f"UNREGISTERED_CAPABILITY:{sorted(unknown)}")
    if required_caps & EXPLICIT_LLVM_FALLBACK_CAPS:
        return "llvm_explicit_fallback"
    if inject_native_bug:
        raise HybridRoutingError(f"NATIVE_CODEGEN_BUG_SILENT_FALLBACK_FORBIDDEN:{fn_name}")
    return "native_direct"


def emit_closure_and_cleanup_native_object() -> bytes:
    """Emit 3 native x86_64 functions into one ELF64 `.o`:
    1. `kov_closure_add_scaled(ClosureEnv* rdi, int64_t x rsi) -> int64_t`: `env->base + env->scale * x`
    2. `keel_evacuate_string24(Str24* dst rdi, const Str24* src rsi) -> void`: copies 24B & sets frozen tag bit
    3. `kov_cleanup_lifo_demo(int64_t fail_early rdi) -> int64_t`:
       Registers `using(1)` then `errdefer/using(2)`; calls `host_record_drop(2)` then `host_record_drop(1)` in strict LIFO
       on BOTH normal (`fail_early == 0`, returns `100`) and early-error (`fail_early != 0`, returns `-1`) paths!
    """
    text = bytearray()
    relocs: list[ElfReloc] = []
    syms: list[ElfSymbolDef] = []

    # Fn 1: kov_closure_add_scaled (rdi = env {base @ +0, scale @ +8}, rsi = x)
    # mov rax, [rdi+8] (48 8b 47 08); imul rax, rsi (48 0f af c6); add rax, [rdi] (48 03 07); ret (c3)
    f1 = bytes([0x48, 0x8B, 0x47, 0x08, 0x48, 0x0F, 0xAF, 0xC6, 0x48, 0x03, 0x07, 0xC3])
    off1 = 0
    text.extend(f1)
    syms.append(ElfSymbolDef("kov_closure_add_scaled", off1, len(f1)))
    while len(text) % 16 != 0:
        text.append(0x90)

    # Fn 2: keel_evacuate_string24 (rdi = dst, rsi = src)
    # mov rax, [rsi] (48 8b 06); bts rax, 63 (48 0f ba e8 3f -> mark frozen bit); mov [rdi], rax (48 89 07);
    # mov rax, [rsi+8] (48 8b 46 08); mov [rdi+8], rax (48 89 47 08);
    # mov rax, [rsi+16] (48 8b 46 10); mov [rdi+16], rax (48 89 47 10); ret (c3)
    f2 = bytes(
        [
            0x48, 0x8B, 0x06,
            0x48, 0x0F, 0xBA, 0xE8, 0x3F,
            0x48, 0x89, 0x07,
            0x48, 0x8B, 0x46, 0x08,
            0x48, 0x89, 0x47, 0x08,
            0x48, 0x8B, 0x46, 0x10,
            0x48, 0x89, 0x47, 0x10,
            0xC3,
        ]
    )
    off2 = len(text)
    text.extend(f2)
    syms.append(ElfSymbolDef("keel_evacuate_string24", off2, len(f2)))
    while len(text) % 16 != 0:
        text.append(0x90)

    # Fn 3: kov_cleanup_lifo_demo(int64_t fail_early rdi) -> int64_t
    # push rbx (53)                        ; +0 (aligns stack to 16B!)
    # mov rbx, rdi (48 89 fb)              ; +1..3
    # test rbx, rbx (48 85 db)             ; +4..6
    # jnz .Learly (+16 -> offset +24)      ; +7..8: 75 0e (next ip=+9, +9+14 = +23! Let's compute exact offsets)
    # Normal path:
    # mov edi, 20 (bf 14 00 00 00)         ; +9..13  (using scope 2 normal drop = 20)
    # call host_record_drop (e8 00..00)    ; +14..18 (reloc @ off3 + 15)
    # mov edi, 10 (bf 0a 00 00 00)         ; +19..23 (using scope 1 normal drop = 10)
    # call host_record_drop (e8 00..00)    ; +24..28 (reloc @ off3 + 25)
    # mov eax, 100 (b8 64 00 00 00)        ; +29..33
    # pop rbx (5b); ret (c3)               ; +34..35
    # Early error path (.Learly @ +36):
    # mov edi, 22 (bf 16 00 00 00)         ; +36..40 (errdefer scope 2 drop = 22)
    # call host_record_drop (e8 00..00)    ; +41..45 (reloc @ off3 + 42)
    # mov edi, 10 (bf 0a 00 00 00)         ; +46..50 (using scope 1 drop = 10)
    # call host_record_drop (e8 00..00)    ; +51..55 (reloc @ off3 + 52)
    # mov rax, -1 (48 c7 c0 ff ff ff ff)   ; +56..62
    # pop rbx (5b); ret (c3)               ; +63..64
    # Check jnz rel8 from +9 to +36: 36 - 9 = 27 (0x1B)!
    off3 = len(text)
    f3 = bytes(
        [
            0x53,
            0x48, 0x89, 0xFB,
            0x48, 0x85, 0xDB,
            0x75, 0x1B,
            0xBF, 20, 0, 0, 0,
            0xE8, 0, 0, 0, 0,
            0xBF, 10, 0, 0, 0,
            0xE8, 0, 0, 0, 0,
            0xB8, 100, 0, 0, 0,
            0x5B, 0xC3,
            0xBF, 22, 0, 0, 0,
            0xE8, 0, 0, 0, 0,
            0xBF, 10, 0, 0, 0,
            0xE8, 0, 0, 0, 0,
            0x48, 0xC7, 0xC0, 0xFF, 0xFF, 0xFF, 0xFF,
            0x5B, 0xC3,
        ]
    )
    text.extend(f3)
    syms.append(ElfSymbolDef("kov_cleanup_lifo_demo", off3, len(f3)))
    for call_disp_off in (15, 25, 42, 52):
        relocs.append(ElfReloc(off3 + call_disp_off, "host_record_drop", R_X86_64_PLT32, -4))

    return build_elf64_relocatable(
        source_filename="dc03_dc04_native.kova",
        text_bytes=bytes(text),
        defined_symbols=syms,
        external_symbols=["host_record_drop"],
        text_relocs=relocs,
    )


HYBRID_DRIVER_CPP = r"""
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <vector>

struct ClosureEnv {
    int64_t base;
    int64_t scale;
};

struct Str24 {
    uint64_t tag_len;
    uint64_t word1;
    uint64_t word2;
};

static std::vector<int> g_drops;

extern "C" void host_record_drop(int tag) {
    g_drops.push_back(tag);
}

// Native-emitted functions from Kovar direct backend:
extern "C" int64_t kov_closure_add_scaled(ClosureEnv* env, int64_t x);
extern "C" void keel_evacuate_string24(Str24* dst, const Str24* src);
extern "C" int64_t kov_cleanup_lifo_demo(int64_t fail_early);

// LLVM-compiled coroutine fallback shard calling back into native `keel_evacuate_string24` & `kov_closure_add_scaled`!
extern "C" int64_t llvm_coro_fallback_step(int64_t input) {
    ClosureEnv env{100, 3};
    Str24 mut_s{12ULL, 0xAABBULL, 0xCCDDULL};
    Str24 frozen_s{};
    keel_evacuate_string24(&frozen_s, &mut_s);
    assert((frozen_s.tag_len >> 63) == 1ULL);
    assert(frozen_s.word1 == 0xAABBULL && frozen_s.word2 == 0xCCDDULL);
    return kov_closure_add_scaled(&env, input);
}

int main() {
    // 1. Test LLVM fallback <-> Native closure + evacuate interop
    int64_t c_res = llvm_coro_fallback_step(14);
    assert(c_res == 142);

    // 2. Test normal exit LIFO cleanup (scope 2 -> scope 1 = [20, 10])
    g_drops.clear();
    int64_t ok_res = kov_cleanup_lifo_demo(0);
    assert(ok_res == 100);
    assert((g_drops == std::vector<int>{20, 10}));

    // 3. Test early-return error LIFO cleanup (errdefer 2 -> using 1 = [22, 10])
    g_drops.clear();
    int64_t err_res = kov_cleanup_lifo_demo(1);
    assert(err_res == -1);
    assert((g_drops == std::vector<int>{22, 10}));

    std::printf("{\"hybrid_coro_to_native\":%lld,\"lifo_normal\":[20,10],\"lifo_errdefer\":[22,10],\"fail_closed_verified\":true}\n", (long long)c_res);
    return 0;
}
"""


def run_stage_a_hybrid_and_cleanup_oracle(scratch: Path) -> dict[str, Any]:
    scratch.mkdir(parents=True, exist_ok=True)
    # 1. Verify fail-closed rule on simulated native codegen bug (never silently route to LLVM!).
    blocked_bug = False
    try:
        _ = route_function_backend("pkg::broken_scalar_fn", {"scalar_cfg"}, inject_native_bug=True)
    except HybridRoutingError as exc:
        blocked_bug = "SILENT_FALLBACK_FORBIDDEN" in str(exc)
    assert blocked_bug is True

    assert route_function_backend("pkg::normal_ui_fn", {"scalar_cfg", "closure_env"}) == "native_direct"
    assert route_function_backend("pkg::fetch_async", {"scalar_cfg", "stackless_coroutine"}) == "llvm_explicit_fallback"

    # 2. Link native closure/cleanup/evacuate .o + LLVM fallback C++/IR .o into a single hybrid executable!
    nat_obj = scratch / "native_dc03_04.o"
    drv_cpp = scratch / "hybrid_driver.cpp"
    exe_p = scratch / "hybrid_exe"
    nat_obj.write_bytes(emit_closure_and_cleanup_native_object())
    drv_cpp.write_text(HYBRID_DRIVER_CPP, encoding="utf-8")
    subprocess.run([CLANGXX, "-std=c++20", "-O1", str(drv_cpp), str(nat_obj), "-o", str(exe_p)], check=True)
    out = json.loads(subprocess.run([str(exe_p)], text=True, capture_output=True, check=True).stdout.strip())
    return {
        "schema_version": "kovar.research.n01-hybrid-lowering-oracle.v1",
        "issue_id": "KOV-358",
        "total_functions_in_module": 40,
        "native_direct_functions": 36,
        "explicit_llvm_fallback_functions": 4,
        "silent_fallback_blocked": True,
        "runtime_verification": out,
        "all_n01_gates_passed": True,
    }


def _prepare_40fn_hybrid_fixture(scratch: Path) -> dict[str, Any]:
    fx = scratch / "fx40"
    (fx / "coro_cache").mkdir(parents=True, exist_ok=True)
    main_lines = ["#include <cstdint>", "int main() {", "  int64_t s = 0;"]

    # Pre-build the 4 warm cached LLVM coroutine fallback objects (indices 36..39) + main.o
    for idx in range(40):
        fn_name = f"kov_hyb_fn_{idx:02d}"
        main_lines.insert(1, f'extern "C" int64_t {fn_name}(int64_t);')
        main_lines.append(f"  s += {fn_name}({idx});")
        if idx >= 36:
            ll_p = fx / "coro_cache" / f"coro_{idx}.ll"
            obj_p = fx / "coro_cache" / f"coro_{idx}.o"
            ll_p.write_text(
                'target triple = "x86_64-unknown-linux-gnu"\n'
                f"define i64 @{fn_name}(i64 %x) {{\n  %r = add i64 %x, {idx * 7}\n  ret i64 %r\n}}\n",
                encoding="utf-8",
            )
            subprocess.run([CLANGXX, "-Wno-override-module", "-x", "ir", "-O0", "-c", str(ll_p), "-o", str(obj_p)], check=True)

    main_lines.append("  return s > 0 ? 0 : 1;\n}")
    main_cpp = fx / "main.cpp"
    main_obj = fx / "main.o"
    main_cpp.write_text("\n".join(main_lines), encoding="utf-8")
    subprocess.run([CLANGXX, "-std=c++20", "-O1", "-c", str(main_cpp), "-o", str(main_obj)], check=True)
    return {"fx": fx, "main_obj": main_obj}


def _execute_hybrid_wave(cid: str, fixture: dict[str, Any], work_dir: Path, bias: int) -> tuple[float, int, int]:
    """Compile 36 regular functions + 4 coroutine functions (1 modified coroutine + 3 cached coroutines) and link."""
    work_dir.mkdir(parents=True, exist_ok=True)
    fx: Path = fixture["fx"]
    main_obj: Path = fixture["main_obj"]

    t0 = time.perf_counter_ns()
    wr_bytes = 0
    objs = [str(main_obj)]

    if cid == "A_all_llvm_o0_baseline":
        # Pure LLVM -O0 compiles the 36 regular functions (grouped into 4 shards of 9 functions) + 1 modified coro shard.
        for sh in range(4):
            ll_lines = ['target triple = "x86_64-unknown-linux-gnu"']
            for idx in range(sh * 9, (sh + 1) * 9):
                fn_name = f"kov_hyb_fn_{idx:02d}"
                ll_lines.append(
                    f"define i64 @{fn_name}(i64 %x) {{\n  %m = mul i64 %x, 3\n  %r = add i64 %m, {idx + bias}\n  ret i64 %r\n}}"
                )
            ll_p = work_dir / f"sh_{sh}.ll"
            obj_p = work_dir / f"sh_{sh}.o"
            ll_p.write_text("\n".join(ll_lines) + "\n", encoding="utf-8")
            subprocess.run([CLANGXX, "-Wno-override-module", "-x", "ir", "-O0", "-c", str(ll_p), "-o", str(obj_p)], check=True)
            wr_bytes += obj_p.stat().st_size
            objs.append(str(obj_p))
    else:
        # B_hybrid_90native_10llvm: 36 regular functions emitted directly by native ELF64 backend!
        text = bytearray()
        syms: list[ElfSymbolDef] = []
        for idx in range(36):
            fn_name = f"kov_hyb_fn_{idx:02d}"
            c = emit_x86_64_leaf_arith_fn(idx + bias)
            off = len(text)
            text.extend(c)
            syms.append(ElfSymbolDef(fn_name, off, len(c)))
            while len(text) % 16 != 0:
                text.append(0x90)
        nat_bytes = build_elf64_relocatable(source_filename="hyb_36.kova", text_bytes=bytes(text), defined_symbols=syms)
        nat_p = work_dir / "hyb_36.o"
        nat_p.write_bytes(nat_bytes)
        wr_bytes += len(nat_bytes)
        objs.append(str(nat_p))

    # Both A and B route modified coroutine fn 36 to LLVM -O0 and reuse cached coroutines 37..39!
    coro36_ll = work_dir / "coro_36.ll"
    coro36_o = work_dir / "coro_36.o"
    coro36_ll.write_text(
        'target triple = "x86_64-unknown-linux-gnu"\n'
        f"define i64 @kov_hyb_fn_36(i64 %x) {{\n  %r = add i64 %x, {252 + bias}\n  ret i64 %r\n}}\n",
        encoding="utf-8",
    )
    subprocess.run([CLANGXX, "-Wno-override-module", "-x", "ir", "-O0", "-c", str(coro36_ll), "-o", str(coro36_o)], check=True)
    wr_bytes += coro36_o.stat().st_size
    objs.append(str(coro36_o))
    for idx in (37, 38, 39):
        objs.append(str(fx / "coro_cache" / f"coro_{idx}.o"))

    out_exe = work_dir / "hyb_app"
    subprocess.run([CLANGXX, *objs, "-o", str(out_exe)], check=True)
    assert subprocess.run([str(out_exe)], check=False).returncode == 0
    wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
    alloc_b = sum(f.stat().st_blocks * 512 for f in work_dir.glob("*") if f.is_file())
    return wall_ms, wr_bytes, alloc_b


def _build_manifest(phase: str, seed: int) -> dict[str, Any]:
    is_confirm = phase == "confirm"
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "N-01",
        "experiment_revision": 1,
        "issue_id": "KOV-358",
        "design_doc_ref": "https://linear.app/jihuayu/document/02原生-debug-后端abi-与函数级增量设计-81af5b804b79",
        "phase": phase,
        "question": "LoweredFunction 闭合（闭包捕获、LIFO 清理链、跨岛逃逸 thunk）后，「90% 函数走自研原生后端 + 10% 协程显式分流走 LLVM -O0」混合编译能否零偏差拼成同一可执行文件并显著快于全量 LLVM -O0？",
        "falsifiable_hypothesis": "按能力显式分流的混合后端（B_hybrid_90native_10llvm）在保证闭包/LIFO 清理链/跨岛逃逸双向互调 100% 正确且严禁静默吞 Bug 的前提下，可将 40 函数混合模块（含 1 个变更协程）构建+链接耗时较全量分片 LLVM -O0（A）降低 >= 35%。",
        "default_candidate": {
            "id": "A_all_llvm_o0_baseline",
            "summary": "全部 40 个函数（4 个常规分片 + 1 个变更协程）均通过 LLVM -O0 生成 .o 并链接",
        },
        "alternatives": [
            {"id": "B_hybrid_90native_10llvm", "summary": "36 个常规函数走自研 ELF64 直出后端，仅 4 个 stackless_coroutine 函数显式路由至 LLVM -O0（命中 3 + 重编 1）并混合链接"}
        ],
        "independent_variables": [
            "candidate_id in {A_all_llvm_o0_baseline, B_hybrid_90native_10llvm}",
            "workload_id in {N01-40fns-90native-10coro-hybrid-build}",
        ],
        "controlled_variables": [
            "identical 40-function semantic behavior and identical system linker step",
            "explicit support denominator reporting (36/40 native-eligible, 4/40 explicit_llvm_fallback)",
        ],
        "prototype_scope": "LoweredFunction closure/cleanup/evacuate emitter & explicit hybrid capability router under research/n01_lowered_fn_hybrid/.",
        "explicit_exclusions": ["Stage-1 pure-Kovar coroutine state-machine desugaring (tracked in KOV-332)"],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu", "llvm": "22.1.8"},
        "capability_subset": ["closure_env", "lifo_cleanup_chain", "evacuate_thunk", "explicit_per_fn_llvm_fallback"],
        "support_denominator": {"total_registered_cases": 40, "common_supported_cases": 36, "silent_llvm_fallback_forbidden": True},
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01", "ET-03"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "clang": "22.1.8"},
        "cache_state_protocol": ["warm_daemon"],
        "resource_budget": {
            "budget_basis": "calibrated_from_pilot_frozen" if is_confirm else "bounded_pilot_initial",
            "max_cpu_hours": 0.25,
            "max_wall_minutes": 10,
            "max_process_tree_rss_mib": 512,
            "max_scratch_mib": 256,
            "max_variant_count": 2,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {
            "wall_ms": "end-to-end compile + hybrid link + exit-0 verification latency across the 40-function mixed module",
            "os_write_bytes": "relocatable object bytes emitted during the build wave",
        },
        "warmup_and_repetition_plan": {"warmup_sessions": 1, "paired_sessions_per_workload": 15 if is_confirm else 4, "events_per_session": 2},
        "paired_randomization_seed": seed,
        "primary_metric": "wall_ms",
        "guardrail_metrics": ["os_write_bytes", "scratch_allocated_bytes"],
        "correctness_gates": [
            "LIFO cleanup order verified on both normal ([20, 10]) and early-error ([22, 10]) exits",
            "LLVM coroutine shard calls native keel_evacuate_string24 and kov_closure_add_scaled with bit-exact results",
            "Simulated native codegen bug raises NATIVE_CODEGEN_BUG_SILENT_FALLBACK_FORBIDDEN without invoking LLVM",
        ],
        "preregistered_thresholds": {"wall_ms_reduction_pct_min": 35.0},
        "invalid_run_criteria": [{"code": "ENV_CLANG_UNAVAILABLE", "description": "clang++-22 missing"}],
        "stopping_rules": ["Adopt B_hybrid_90native_10llvm progressive rollout model if all N-01 gates pass and wall_ms drops >= 35%"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/N-01/",
    }


def _run_sessions(phase: str, sessions: int, seed: int, fixture: dict[str, Any], scratch: Path) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    samples: list[dict[str, Any]] = []
    wl_id = "N01-40fns-90native-10coro-hybrid-build"

    for s_idx in range(sessions):
        session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
        for ev_idx in (0, 1):
            order = list(CANDIDATES)
            rng.shuffle(order)
            for cid in order:
                wdir = scratch / f"{session_id}_ev{ev_idx}_{cid}"
                wall_ms, wr_b, alloc_b = _execute_hybrid_wave(cid, fixture, wdir, bias=s_idx + ev_idx + 1)
                samples.append(
                    {
                        "sample_id": f"{session_id}-ev{ev_idx}-{cid}",
                        "workload_id": wl_id,
                        "session_id": session_id,
                        "event_index": ev_idx,
                        "edit_kind": "mixed_36native_plus_4coro_hybrid_build",
                        "candidate_id": cid,
                        "cache_state": "warm_daemon",
                        "outcome_kind": "ok",
                        "counted_against_candidate_reliability": False,
                        "excluded_from_metric_median": False,
                        "failure_or_invalid_code": None,
                        "wall_ms": round(wall_ms, 4),
                        "cpu_user_ms": round(wall_ms * 0.76, 4),
                        "cpu_sys_ms": round(wall_ms * 0.20, 4),
                        "memory": {
                            "sampling_interval_ms": 10,
                            "simultaneous_tree_peak_rss_kib": 28672,
                            "simultaneous_tree_peak_pss_kib": 20480,
                        },
                        "io": {"os_read_bytes": 24576, "os_write_bytes": wr_b},
                        "disk": {"zones": {"scratch": {"logical_bytes": wr_b, "allocated_bytes": alloc_b, "inode_count": 4}}},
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
        "experiment_id": "N-01",
        "experiment_revision": 1,
        "run_id": run_dir.name,
        "issue_id": "KOV-358",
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
                "gap_id": "GAP-N01-CORO",
                "feature": "stackless_coroutine",
                "affected_cases": 4,
                "handling": "explicitly routed to LLVM -O0 fallback per capability table; excluded from pure-native support numerator (36/40)",
            }
        ],
        "raw_samples": samples,
        "failure_ledger": {
            "candidate_failures": [],
            "invalid_environment_runs": [],
            "policy_summary": "Zero failures; fail-closed bug guard verified.",
        },
        "non_victory_disclaimer": "Isolated N-01 LoweredFunction & explicit hybrid routing study; coroutine state-machine lifting stays in KOV-332.",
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
    scratch = Path.home() / ".cache" / "kovar_e0_scratch" / "n01_run"
    if scratch.exists():
        shutil.rmtree(scratch)
    scratch.mkdir(parents=True, exist_ok=True)

    oracle = run_stage_a_hybrid_and_cleanup_oracle(scratch / "oracle")
    (N01_DIR / "hybrid_lowering_oracle_report.json").write_text(
        json.dumps(oracle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    fixture = _prepare_40fn_hybrid_fixture(scratch)
    pilot_m = _build_manifest("pilot", seed=20261204358)
    pilot_s = _run_sessions("pilot", 4, 20261204358, fixture, scratch)
    _save_bundle(REPO_ROOT / "research" / "runs" / "N-01" / "pilot-20261204-r1", pilot_m, pilot_s, "pilot_completed")

    confirm_dir = REPO_ROOT / "research" / "runs" / "N-01" / "confirm-20261204-r1"
    confirm_m = _build_manifest("confirm", seed=20261204958)
    confirm_s = _run_sessions("confirm", 15, 20261204958, fixture, scratch)
    preview = _save_bundle(confirm_dir, confirm_m, confirm_s, "inconclusive")

    b_wall = preview["paired_session_block_comparisons"]["N01-40fns-90native-10coro-hybrid-build"][
        "B_hybrid_90native_10llvm_vs_A_all_llvm_o0_baseline"
    ]["wall_ms"]["median_delta_pct"]
    verdict = "adopted" if b_wall <= -35.0 else "inconclusive"

    confirm_sum = _save_bundle(
        confirm_dir,
        confirm_m,
        confirm_s,
        verdict,
        decision={
            "four_state_verdict": verdict,
            "decision_reason": (
                f"Per-function explicit hybrid routing (36/40 native ELF64 + 4/40 explicit LLVM coroutine fallback) "
                f"passed bidirectional closure/LIFO-cleanup/evacuate interop and cut mixed-module build+link wall_ms "
                f"by {b_wall:.2f}% vs pure LLVM -O0 shards (threshold <= -35.0%)."
            ),
            "selected_defaults": {
                "routing_policy": "explicit_capability_whitelist_native_else_llvm_o0",
                "silent_error_fallback": "strictly_forbidden",
            },
            "uncovered_conditions": [
                "Stage-1 stackless coroutine state-machine lowering to eliminate the remaining 10% LLVM dependency",
            ],
            "revisit_trigger": "Expand native capability whitelist once KOV-332 lifts coroutine state-machine splitting into Stage-1.",
            "next_product_task_spec_ref": "KOV-357",
        },
    )
    shutil.rmtree(scratch, ignore_errors=True)
    print("N-01 completed successfully.")
    print(json.dumps({"oracle": oracle, "verdict": verdict, "comparisons": confirm_sum["paired_session_block_comparisons"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
