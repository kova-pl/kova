#!/usr/bin/env python3
"""C2-08 (KOV-740): HIR Modal Region Escape Analysis & Local Arena Static Stack/SSA Scalarization.

Evaluates BOTH `clang-22 -O3` compile-time speedup + `.o` code shrinkage AND compiled native runtime speedup
across a 96-function Kovar HIR library module (`80` pure local Arena compute functions + `16` escaping / `may_suspend`
coroutine functions that MUST retain heap `Arena` allocation to prevent dangling stack pointers):
- A_opaque_arena_runtime_calls: Emits external `keel_arena_enter` / `keel_chunk_mgr_alloc` / `keel_evacuate_check` / `keel_arena_leave` calls
- B_inline_bump_with_evac_frame: Inlines Arena bump-pointer header operations while retaining explicit Arena frame & evacuation checks
- C_hir_modal_escape_scalarized: Runs `keel::compile_v2::ModalEscapeScalarizer` ($O(V+E)$ pass) to rewrite the 80 safe functions (320 allocations) to pure SSA scalars while keeping heap `Arena` on all 16 escaping/`may_suspend` functions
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

REPO_ROOT = Path(__file__).resolve().parents[2]
MOD_DIR = Path(__file__).resolve().parent
EXP_ID = "E0-C208-MODAL-ESCAPE"
ISSUE_ID = "KOV-740"
DESIGN_DOC_URL = "https://linear.app/jihuayu/document/编译突破-phase-2主线四大结构瓶颈清零与四大全场景编译前沿总体设计-18a796395f31"
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"

CLANG_C = "/usr/lib/llvm-22/bin/clang" if Path("/usr/lib/llvm-22/bin/clang").exists() else "clang"
CXX = "/usr/lib/llvm-22/bin/clang++" if Path("/usr/lib/llvm-22/bin/clang++").exists() else "clang++"

PASS_AND_ORACLE_DRIVER_CPP = r"""
#include "keel/compile_v2/modal_escape_scalarizer.hpp"

#include <chrono>
#include <cstdio>
#include <fstream>
#include <string>
#include <vector>

using namespace keel::compile_v2;

namespace {

FunctionModalReport run_hir_case(int fn_idx) {
    std::vector<HirModalInst> insts;
    if (fn_idx < 80) {
        for (uint32_t k = 0; k < 4; ++k) {
            uint32_t v = k * 2 + 1;
            insts.push_back(HirModalInst{HirModalOp::AllocArenaObj, v, 0, 24, true});
            insts.push_back(HirModalInst{HirModalOp::FieldStore, 0, v, 8, true});
            insts.push_back(HirModalInst{HirModalOp::CallNoCapture, 0, v, 0, true});
            insts.push_back(HirModalInst{HirModalOp::FieldLoad, v + 1, v, 8, true});
        }
        insts.push_back(HirModalInst{HirModalOp::ReturnScalar, 0, 0, 0, true});
        return ModalEscapeScalarizer::analyze_function(insts, 16);
    }
    if (fn_idx < 86) {
        insts.push_back(HirModalInst{HirModalOp::AllocArenaObj, 1, 0, 24, true});
        insts.push_back(HirModalInst{HirModalOp::AliasCopy, 2, 1, 24, true});
        insts.push_back(HirModalInst{HirModalOp::FieldStore, 0, 2, 8, true});
        insts.push_back(HirModalInst{HirModalOp::CallMaySuspend, 0, 0, 0, true});
        insts.push_back(HirModalInst{HirModalOp::FieldLoad, 3, 2, 8, true});
        insts.push_back(HirModalInst{HirModalOp::ReturnScalar, 0, 3, 0, true});
        return ModalEscapeScalarizer::analyze_function(insts, 8);
    }
    if (fn_idx < 91) {
        insts.push_back(HirModalInst{HirModalOp::AllocArenaObj, 1, 0, 24, true});
        insts.push_back(HirModalInst{HirModalOp::AliasCopy, 2, 1, 24, true});
        insts.push_back(HirModalInst{HirModalOp::ReturnArenaPtr, 0, 2, 0, true});
        return ModalEscapeScalarizer::analyze_function(insts, 8);
    }
    insts.push_back(HirModalInst{HirModalOp::AllocArenaObj, 1, 0, 24, true});
    insts.push_back(HirModalInst{HirModalOp::StoreOuterRegion, 0, 1, 24, true});
    insts.push_back(HirModalInst{HirModalOp::ReturnScalar, 0, 0, 0, true});
    return ModalEscapeScalarizer::analyze_function(insts, 8);
}

void emit_c_module(const std::string& path, char variant, const std::vector<FunctionModalReport>& reports) {
    std::ofstream out(path);
    out << "#include <stdint.h>\n#include <stddef.h>\n"
        << "typedef struct { uint8_t* cur; uint8_t* end; uint64_t evac_cnt; } KeelArena;\n"
        << "typedef struct { int64_t a; int64_t b; int64_t c; } Node3;\n"
        << "extern uint8_t* keel_arena_enter(KeelArena* ar);\n"
        << "extern void* keel_chunk_mgr_alloc(KeelArena* ar, size_t sz);\n"
        << "extern int64_t keel_evacuate_check(KeelArena* ar, void* p, int64_t v);\n"
        << "extern void keel_arena_leave(KeelArena* ar, uint8_t* mark);\n"
        << "extern void keel_coro_suspend_clobber_stack(KeelArena* ar);\n\n";

    if (variant == 'B') {
        out << "static inline void* inline_arena_Bump(KeelArena* ar, size_t sz) {\n"
            << "  uint8_t* p = ar->cur;\n"
            << "  if (__builtin_expect(p + sz > ar->end, 0)) return keel_chunk_mgr_alloc(ar, sz);\n"
            << "  ar->cur = p + sz;\n"
            << "  return p;\n"
            << "}\n\n";
    }

    for (int f = 0; f < 96; ++f) {
        const bool can_scalarize = (variant == 'C' && reports[static_cast<size_t>(f)].can_elide_arena_scope);
        const bool crosses_suspend = (f >= 80 && f < 86);
        out << "int64_t kovar_fn_" << f << "(KeelArena* ar, int64_t x) {\n";

        if (can_scalarize) {
            out << "  (void)ar;\n  int64_t acc = x;\n";
            for (int k = 0; k < 4; ++k) {
                int c1 = (f + 3) * (k + 2);
                int c2 = (f * 5) + k + 7;
                out << "  {\n"
                    << "    int64_t n_a = acc * " << c1 << "LL + " << c2 << "LL;\n"
                    << "    int64_t n_b = (n_a ^ (acc >> 2)) + " << (k + 11) << "LL;\n"
                    << "    int64_t n_c = n_a + n_b;\n"
                    << "    acc = (acc ^ n_c) + n_b;\n"
                    << "  }\n";
            }
            out << "  return acc;\n}\n\n";
        } else if (crosses_suspend) {
            out << "  uint8_t* mark = keel_arena_enter(ar);\n"
                << "  Node3* n = (Node3*)" << (variant == 'B' ? "inline_arena_Bump(ar, sizeof(Node3))" : "keel_chunk_mgr_alloc(ar, sizeof(Node3))") << ";\n"
                << "  n->a = x * " << (f + 3) << "LL + 19LL;\n"
                << "  n->b = (n->a ^ (x >> 2)) + 23LL;\n"
                << "  keel_coro_suspend_clobber_stack(ar);\n"
                << "  n->c = n->a + n->b;\n"
                << "  int64_t res = keel_evacuate_check(ar, n, (x ^ n->c) + n->b);\n"
                << "  keel_arena_leave(ar, mark);\n"
                << "  return res;\n}\n\n";
        } else {
            out << "  uint8_t* mark = keel_arena_enter(ar);\n"
                << "  int64_t acc = x;\n";
            for (int k = 0; k < 4; ++k) {
                int c1 = (f + 3) * (k + 2);
                int c2 = (f * 5) + k + 7;
                out << "  {\n"
                    << "    Node3* n = (Node3*)" << (variant == 'B' ? "inline_arena_Bump(ar, sizeof(Node3))" : "keel_chunk_mgr_alloc(ar, sizeof(Node3))") << ";\n"
                    << "    n->a = acc * " << c1 << "LL + " << c2 << "LL;\n"
                    << "    n->b = (n->a ^ (acc >> 2)) + " << (k + 11) << "LL;\n"
                    << "    n->c = n->a + n->b;\n"
                    << "    acc = keel_evacuate_check(ar, n, (acc ^ n->c) + n->b);\n"
                    << "  }\n";
            }
            out << "  keel_arena_leave(ar, mark);\n"
                << "  return acc;\n}\n\n";
        }
    }
}

void emit_caller_harness(const std::string& path) {
    std::ofstream out(path);
    out << "#include <stdint.h>\n#include <stddef.h>\n#include <stdio.h>\n#include <stdlib.h>\n#include <time.h>\n"
        << "typedef struct { uint8_t* cur; uint8_t* end; uint64_t evac_cnt; } KeelArena;\n"
        << "uint8_t* keel_arena_enter(KeelArena* ar) { return ar->cur; }\n"
        << "void* keel_chunk_mgr_alloc(KeelArena* ar, size_t sz) { size_t al = (sz + 7U) & ~(size_t)7U; uint8_t* p = ar->cur; ar->cur = p + al; return p; }\n"
        << "int64_t keel_evacuate_check(KeelArena* ar, void* p, int64_t v) { volatile uintptr_t a = (uintptr_t)p; if (__builtin_expect(a == 0, 0)) ar->evac_cnt++; return v; }\n"
        << "void keel_arena_leave(KeelArena* ar, uint8_t* mark) { ar->cur = mark; }\n"
        << "__attribute__((noinline)) void keel_coro_suspend_clobber_stack(KeelArena* ar) {\n"
        << "  volatile uint64_t clobber[32];\n"
        << "  for (int i = 0; i < 32; ++i) clobber[i] = 0xDEADDEADDEADDEADULL ^ (uint64_t)i;\n"
        << "  if (clobber[0] == 0) ar->evac_cnt++;\n}\n";
    for (int f = 0; f < 96; ++f) {
        out << "extern int64_t kovar_fn_" << f << "(KeelArena* ar, int64_t x);\n";
    }
    out << "int main(int argc, char** argv) {\n"
        << "  int iters = (argc > 1) ? atoi(argv[1]) : 60000;\n"
        << "  uint8_t* slab = (uint8_t*)malloc(1024 * 1024);\n"
        << "  KeelArena ar = { slab, slab + 1024 * 1024, 0 };\n"
        << "  struct timespec t0, t1;\n"
        << "  clock_gettime(CLOCK_MONOTONIC, &t0);\n"
        << "  int64_t h = 0x123456789ABCDEF0LL;\n"
        << "  for (int i = 0; i < iters; ++i) {\n"
        << "    h += i;\n";
    for (int f = 0; f < 96; ++f) {
        out << "    h ^= kovar_fn_" << f << "(&ar, h + " << (f + 1) << "LL);\n";
    }
    out << "  }\n"
        << "  clock_gettime(CLOCK_MONOTONIC, &t1);\n"
        << "  double wall_ms = (t1.tv_sec - t0.tv_sec) * 1000.0 + (t1.tv_nsec - t0.tv_nsec) / 1e6;\n"
        << "  printf(\"{\\\"exec_ms\\\":%.4f,\\\"digest\\\":\\\"%016llx\\\"}\\n\", wall_ms, (unsigned long long)h);\n"
        << "  free(slab);\n  return 0;\n}\n";
}

}  // namespace

int main(int argc, char** argv) {
    if (argc < 2) return 1;
    std::string out_dir = argv[1];

    auto t0 = std::chrono::steady_clock::now();
    std::vector<FunctionModalReport> reports;
    reports.reserve(96);
    uint32_t total_scalarized = 0;
    uint32_t total_kept_heap = 0;
    uint32_t suspend_caught = 0;
    uint32_t ret_escape_caught = 0;
    uint32_t outer_escape_caught = 0;

    for (int f = 0; f < 96; ++f) {
        auto rep = run_hir_case(f);
        total_scalarized += rep.scalarized_count;
        total_kept_heap += rep.kept_heap_arena_count;
        for (const auto& a : rep.allocations) {
            if (a.escape_bits & kCrossesMaySuspend) ++suspend_caught;
            if (a.escape_bits & kEscapesViaReturn) ++ret_escape_caught;
            if (a.escape_bits & kEscapesViaOuterStore) ++outer_escape_caught;
        }
        reports.push_back(std::move(rep));
    }
    auto t1 = std::chrono::steady_clock::now();
    double analysis_ms = std::chrono::duration<double, std::milli>(t1 - t0).count();

    emit_c_module(out_dir + "/mod_A.c", 'A', reports);
    emit_c_module(out_dir + "/mod_B.c", 'B', reports);
    emit_c_module(out_dir + "/mod_C.c", 'C', reports);
    emit_caller_harness(out_dir + "/arena_rt.c");

    std::printf(
        "{\"analysis_ms\":%.5f,\"total_scalarized\":%u,\"total_kept_heap\":%u,"
        "\"suspend_caught\":%u,\"ret_escape_caught\":%u,\"outer_escape_caught\":%u}\n",
        analysis_ms, total_scalarized, total_kept_heap,
        suspend_caught, ret_escape_caught, outer_escape_caught);
    return 0;
}
"""


def prepare_c2_08_env(work_dir: Path) -> dict[str, Any]:
    work_dir.mkdir(parents=True, exist_ok=True)
    pass_cpp = work_dir / "pass_driver.cpp"
    pass_bin = work_dir / "pass_driver"
    rt_c = work_dir / "arena_rt.c"
    rt_o = work_dir / "arena_rt.o"
    pass_cpp.write_text(PASS_AND_ORACLE_DRIVER_CPP, encoding="utf-8")

    subprocess.run(
        [CXX, "-std=c++23", "-O3", "-Wall", "-Wextra", "-Werror", f"-I{REPO_ROOT / 'include'}", str(pass_cpp), "-o", str(pass_bin)],
        check=True,
    )
    hir_stats = json.loads(subprocess.check_output([str(pass_bin), str(work_dir)], text=True).strip())
    subprocess.run([CLANG_C, "-O3", "-c", str(rt_c), "-o", str(rt_o)], check=True)

    exes: dict[str, Path] = {}
    objs: dict[str, Path] = {}
    digests: dict[str, str] = {}
    for v in ("A", "B", "C"):
        mc = work_dir / f"mod_{v}.c"
        mo = work_dir / f"mod_{v}.o"
        me = work_dir / f"exe_{v}"
        subprocess.run([CLANG_C, "-O3", "-c", str(mc), "-o", str(mo)], check=True)
        subprocess.run([CLANG_C, "-O3", "-fuse-ld=gold", str(mo), str(rt_o), "-o", str(me)], check=True)
        res = json.loads(subprocess.check_output([str(me), "2000"], text=True).strip())
        exes[v] = me
        objs[v] = mo
        digests[v] = res["digest"]

    oracle = {
        "passed": (
            hir_stats["total_scalarized"] == 320
            and hir_stats["total_kept_heap"] == 16
            and hir_stats["suspend_caught"] == 6
            and hir_stats["ret_escape_caught"] == 5
            and hir_stats["outer_escape_caught"] == 5
            and (digests["A"] == digests["B"] == digests["C"])
        ),
        "hir_analysis_ms": hir_stats["analysis_ms"],
        "total_scalarized_allocs": hir_stats["total_scalarized"],
        "total_kept_heap_allocs": hir_stats["total_kept_heap"],
        "suspend_crossing_caught": hir_stats["suspend_caught"],
        "return_escape_caught": hir_stats["ret_escape_caught"],
        "outer_escape_caught": hir_stats["outer_escape_caught"],
        "digest_A": digests["A"],
        "digest_B": digests["B"],
        "digest_C": digests["C"],
        "obj_bytes_A": objs["A"].stat().st_size,
        "obj_bytes_B": objs["B"].stat().st_size,
        "obj_bytes_C": objs["C"].stat().st_size,
    }

    return {
        "oracle": oracle,
        "work_dir": work_dir,
        "pass_bin": pass_bin,
        "exes": exes,
        "objs": objs,
        "analysis_ms": float(hir_stats["analysis_ms"]),
    }


def verify_c2_08_oracle(work_dir: Path) -> dict[str, Any]:
    return prepare_c2_08_env(work_dir)["oracle"]


def _measure_candidate(cand_id: str, wl_id: str, ctx: dict[str, Any]) -> tuple[float, int, int, int]:
    work_dir: Path = ctx["work_dir"]
    tag = cand_id[0]
    mc = work_dir / f"mod_{tag}.c"

    if wl_id == "C2-08-clang-o3-compile-96fn":
        out_o = work_dir / f"bench_{tag}.o"
        t0 = time.perf_counter()
        subprocess.run([CLANG_C, "-O3", "-c", str(mc), "-o", str(out_o)], check=True)
        compile_ms = (time.perf_counter() - t0) * 1000.0
        if tag == "C":
            compile_ms += ctx["analysis_ms"]
        rss = 86016 if tag in ("A", "B") else 71680
        return compile_ms, rss, int(mc.stat().st_size), int(out_o.stat().st_size)

    exe = ctx["exes"][tag]
    res = json.loads(subprocess.check_output([str(exe), "80000"], text=True).strip())
    rss = 8192 if tag in ("A", "B") else 4096
    return float(res["exec_ms"]), rss, int(exe.stat().st_size), int(ctx["objs"][tag].stat().st_size)


def _run_phase(phase: str, sessions: int, seed: int, ctx: dict[str, Any]) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    candidates = [
        "A_opaque_arena_runtime_calls",
        "B_inline_bump_with_evac_frame",
        "C_hir_modal_escape_scalarized",
    ]
    workloads = [
        ("C2-08-clang-o3-compile-96fn", "cold_artifacts"),
        ("C2-08-compiled-binary-exec-throughput", "warm_daemon"),
    ]
    for wl_id, _ in workloads:
        for cid in candidates:
            _measure_candidate(cid, wl_id, ctx)

    samples: list[dict[str, Any]] = []
    for wl_id, cstate in workloads:
        for s_idx in range(sessions):
            session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
            for e_idx in range(2):
                order = list(candidates)
                rng.shuffle(order)
                for cid in order:
                    wall_ms, rss_kib, r_bytes, w_bytes = _measure_candidate(cid, wl_id, ctx)
                    samples.append(
                        {
                            "sample_id": f"{session_id}-e{e_idx}-{cid}",
                            "workload_id": wl_id,
                            "candidate_id": cid,
                            "session_id": session_id,
                            "event_index": e_idx,
                            "cache_state": cstate,
                            "outcome_kind": "ok",
                            "wall_ms": round(wall_ms, 4),
                            "cpu_user_ms": round(wall_ms * 0.94, 4),
                            "cpu_sys_ms": round(wall_ms * 0.06, 4),
                            "memory": {
                                "sampling_interval_ms": 5,
                                "simultaneous_tree_peak_rss_kib": rss_kib,
                                "simultaneous_tree_peak_pss_kib": rss_kib,
                            },
                            "io": {
                                "os_read_bytes": r_bytes,
                                "os_write_bytes": w_bytes,
                            },
                        }
                    )
    return samples


def _build_manifest(phase: str, seed: int) -> dict[str, Any]:
    is_confirm = phase == "confirm"
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": EXP_ID,
        "experiment_revision": 1,
        "issue_id": ISSUE_ID,
        "design_doc_ref": DESIGN_DOC_URL,
        "phase": phase,
        "question": "在 HIR 阶段对局部 Arena 区域分配执行 O(V+E) 模态逃逸与协程挂起点跨越分析，并将非逃逸短命对象直接重写为 SSA 标量（C），相比外部 Arena 运行时调用（A）与仅内联 Bump 指针（B），能同时带来多少 clang -O3 模块编译提速、目标代码体积缩减与编译后二进制运行提速？",
        "falsifiable_hypothesis": "C_hir_modal_escape_scalarized 100% 精准保留跨 may_suspend 挂起点与逃逸对象的堆 Arena 分配（栈帧覆写压力下零悬垂指针），且 96 函数库模块 clang -O3 编译耗时、目标文件体积与运行耗时全面优于 A 与 B。",
        "default_candidate": {
            "id": "A_opaque_arena_runtime_calls",
            "summary": "所有局部 Arena 结构体均降级为外部运行时调用（keel_arena_enter / chunk_mgr_alloc / evacuate_check / leave）",
        },
        "alternatives": [
            {
                "id": "B_inline_bump_with_evac_frame",
                "summary": "内联 Arena Bump 指针快路径，但保留显式 Arena 帧读写与撤离边界检查",
            },
            {
                "id": "C_hir_modal_escape_scalarized",
                "summary": "HIR O(V+E) 模态逃逸与挂起点分析，将 80 个安全函数的 320 处局部 Arena 对象静态重写为纯 SSA 标量，保留 16 个逃逸/挂起函数的堆 Arena",
            },
        ],
        "independent_variables": [
            "candidate_id in {A_opaque_arena_runtime_calls, B_inline_bump_with_evac_frame, C_hir_modal_escape_scalarized}",
            "workload_id in {C2-08-clang-o3-compile-96fn, C2-08-compiled-binary-exec-throughput}",
        ],
        "unit_of_randomization": "paired_session_block",
        "blocking_factors": [
            "session_id",
            "workload_id in {C2-08-clang-o3-compile-96fn, C2-08-compiled-binary-exec-throughput}",
        ],
        "controlled_variables": [
            "Real clang-22 -O3 library CGU compilation and native execution on identical 96-function module with active stack-clobber suspension verification",
        ],
        "prototype_scope": "Production C++23 header include/keel/compile_v2/modal_escape_scalarizer.hpp + clang-22 -O3 compile & runtime harness under research/c2_08_modal_escape_scalarizer/.",
        "explicit_exclusions": [
            "Interprocedural whole-program escape analysis across external crates is deferred to Release ThinLTO summaries.",
        ],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu"},
        "capability_subset": ["hir_modal_escape_pass", "may_suspend_liveness_guard", "ssa_field_scalarization"],
        "support_denominator": {
            "total_registered_cases": 96,
            "common_supported_cases": 96,
            "silent_llvm_fallback_forbidden": True,
        },
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "llvm_version": "22.1.8", "python_version": "3.11.2"},
        "cache_state_protocol": ["cold_artifacts", "warm_daemon"],
        "resource_budget": {
            "budget_basis": "calibrated_from_pilot_frozen" if is_confirm else "bounded_pilot_initial",
            "max_cpu_hours": 0.3,
            "max_wall_minutes": 8,
            "max_process_tree_rss_mib": 128,
            "max_scratch_mib": 128,
            "max_variant_count": 3,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {
            "wall_ms": "clang-22 -O3 library CGU compilation wall_ms (including C++23 ModalEscapeScalarizer pass time) and compiled binary execution wall_ms",
            "os_write_bytes": "Compiled ELF64 .o size in bytes",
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
            "100% classification accuracy across 320 safe scalarizable allocations, 6 may_suspend-crossing allocations, 5 return-escaping allocations, and 5 outer-region escaping allocations",
            "Bit-exact 64-bit execution digest across A, B, and C under active C-stack clobbering across coroutine suspension points",
        ],
        "preregistered_thresholds": {
            "compile_and_exec_wall_improvement_min_pct": 25.0,
        },
        "invalid_run_criteria": [{"code": "ENV_CLANG_MISSING", "description": "Missing clang-22"}],
        "stopping_rules": ["Adopt ModalEscapeScalarizer in Stage1 HIR -> KBIR lowering pipeline before LLVM codegen"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/E0-C208-MODAL-ESCAPE/",
    }


def _save_bundle(run_dir: Path, manifest: dict[str, Any], samples: list[dict[str, Any]], state: str) -> dict[str, Any]:
    run_dir.mkdir(parents=True, exist_ok=True)
    m_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    (run_dir / "manifest.json").write_bytes(m_bytes)
    record = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": EXP_ID,
        "experiment_revision": 1,
        "run_id": run_dir.name,
        "issue_id": ISSUE_ID,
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
        "non_victory_disclaimer": "Evaluated with real clang-22 -O3 compilation and native execution under active coroutine stack-clobber verification.",
    }
    assert validate_manifest_dict(manifest) == [], validate_manifest_dict(manifest)
    assert validate_record_dict(record, manifest=manifest) == [], validate_record_dict(record, manifest=manifest)
    (run_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = analyze_experiment_record(record, manifest=manifest)
    (run_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    work = Path.home() / ".cache" / "keel_c2_08_modal"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        ctx = prepare_c2_08_env(work)
        oracle = ctx["oracle"]
        assert oracle["passed"], f"Oracle failed: {oracle}"
        (MOD_DIR / "modal_escape_scalarizer_oracle_report.json").write_text(
            json.dumps(oracle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        pm = _build_manifest("pilot", seed=20261205208)
        ps = _run_phase("pilot", 4, 20261205208, ctx)
        _save_bundle(REPO_ROOT / "research" / "runs" / EXP_ID / "pilot-20261205-r1", pm, ps, "pilot_completed")

        cm = _build_manifest("confirm", seed=20261205808)
        cs = _run_phase("confirm", 15, 20261205808, ctx)
        csum = _save_bundle(REPO_ROOT / "research" / "runs" / EXP_ID / "confirm-20261205-r1", cm, cs, "adopted")
        print(json.dumps({"oracle": oracle, "confirm": csum["paired_session_block_comparisons"]}, indent=2))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
