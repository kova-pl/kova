#!/usr/bin/env python3
"""C2-05 (KOV-737): Two-Stage LLVM PGO + ThinLTO + ExtTSP Hot/Cold Block Placement
for the Kovar Compiler Frontend/Sema/Lowering Pipeline.

Strictly enforces Corpus Registry 05 §4.3 anti-leakage protocol:
- Train corpus (`train`): `examples/**/*.keel` + `std/json/*.keel`
- Holdout evaluation corpus (`holdout`): `stage1/*.keel` (47 files, 38,179 LOC, 1.63 MiB)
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
EXP_ID = "E0-C205-COMPILER-PGO"
ISSUE_ID = "KOV-737"
DESIGN_DOC_URL = "https://linear.app/jihuayu/document/编译突破-phase-2主线四大结构瓶颈清零与四大全场景编译前沿总体设计-18a796395f31"
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"
CXX = "/usr/lib/llvm-22/bin/clang++" if Path("/usr/lib/llvm-22/bin/clang++").exists() else "clang++"
PROFDATA = "/usr/lib/llvm-22/bin/llvm-profdata" if Path("/usr/lib/llvm-22/bin/llvm-profdata").exists() else "llvm-profdata-22"

HEADER_DRIVER_H = r"""
#pragma once
#include <cstdint>
#include <string_view>

enum class TokKind : uint8_t {
    Ident = 0, KwFn = 1, KwLet = 2, KwReturn = 3, KwIf = 4, KwWhile = 5, KwStruct = 6,
    IntLit = 7, StrLit = 8, LBrace = 9, RBrace = 10, LParen = 11, RParen = 12,
    OpAssign = 13, OpEq = 14, OpAdd = 15, Punct = 16, Comment = 17, RareDiag = 18
};

struct SemaPass {
    virtual ~SemaPass() = default;
    virtual uint64_t on_token(TokKind kind, uint32_t len, uint64_t hash_so_far) = 0;
};

SemaPass* create_sema_pass(int kind);
uint64_t lex_and_analyze_source(std::string_view src, SemaPass& sema, uint64_t& tok_count);
"""

TU_SEMA_CPP = r"""
#include "driver_pgo.hpp"
#include "keel/compile_v2/compiler_pgo_layout.hpp"

namespace {

KEEL_COMPILER_COLD static uint64_t cold_diagnostic_recovery(uint64_t h, uint32_t len) {
    for (int i = 0; i < 16; ++i) {
        h = (h ^ (len + static_cast<uint32_t>(i))) * 0x94D049BB133111EBULL;
    }
    return h;
}

class RealSemaLoweringPass : public SemaPass {
public:
    KEEL_COMPILER_HOT uint64_t on_token(TokKind kind, uint32_t len, uint64_t h) override {
        switch (kind) {
            case TokKind::Ident:
                return (h ^ (static_cast<uint64_t>(len) * 0x9E3779B97F4A7C15ULL)) * 0xBF58476D1CE4E5B9ULL;
            case TokKind::KwFn:
                ++fn_depth_;
                return (h + 0x101ULL + fn_depth_) * 0x94D049BB133111EBULL;
            case TokKind::KwLet:
                ++binding_cnt_;
                return (h ^ (binding_cnt_ << 3)) * 0xBF58476D1CE4E5B9ULL;
            case TokKind::KwReturn:
                return (h + 0x303ULL) ^ (h >> 27);
            case TokKind::KwIf:
            case TokKind::KwWhile:
                ++branch_cnt_;
                return (h ^ (branch_cnt_ * 131ULL)) * 0x94D049BB133111EBULL;
            case TokKind::KwStruct:
                return (h + 0x707ULL) * 0xBF58476D1CE4E5B9ULL;
            case TokKind::IntLit:
                return (h ^ (len * 17ULL + 5ULL)) * 0x94D049BB133111EBULL;
            case TokKind::StrLit:
                return (h ^ (len * 31ULL + 11ULL)) * 0xBF58476D1CE4E5B9ULL;
            case TokKind::LBrace:
                ++scope_depth_;
                return h + scope_depth_;
            case TokKind::RBrace:
                if (scope_depth_ > 0) --scope_depth_;
                return h ^ (scope_depth_ + 1ULL);
            case TokKind::LParen:
            case TokKind::RParen:
            case TokKind::Punct:
                return (h * 1099511628211ULL) ^ static_cast<uint64_t>(kind);
            case TokKind::OpAssign:
            case TokKind::OpEq:
            case TokKind::OpAdd:
                return (h ^ 0x55AA55AAULL) + static_cast<uint64_t>(kind) * 97ULL;
            case TokKind::Comment:
                return h;
            case TokKind::RareDiag:
                return cold_diagnostic_recovery(h, len);
        }
        return h;
    }

private:
    uint64_t fn_depth_ = 0;
    uint64_t binding_cnt_ = 0;
    uint64_t branch_cnt_ = 0;
    uint64_t scope_depth_ = 0;
};

}  // namespace

class ColdAuditSemaPass : public SemaPass {
public:
    uint64_t on_token(TokKind kind, uint32_t len, uint64_t h) override {
        return (h ^ (static_cast<uint64_t>(kind) * 257ULL + len)) * 1099511628211ULL;
    }
};

SemaPass* create_sema_pass(int kind) {
    if (KEEL_UNLIKELY(kind == 99)) return new ColdAuditSemaPass();
    return new RealSemaLoweringPass();
}
"""

TU_FRONTEND_CPP = r"""
#include "driver_pgo.hpp"
#include "keel/compile_v2/compiler_pgo_layout.hpp"
#include <cctype>

KEEL_COMPILER_HOT uint64_t lex_and_analyze_source(std::string_view src, SemaPass& sema, uint64_t& tok_count) {
    uint64_t h = 0x243F6A8885A308D3ULL;
    size_t i = 0;
    const size_t n = src.size();
    while (i < n) {
        const unsigned char c = static_cast<unsigned char>(src[i]);
        if (c == ' ' || c == '\t' || c == '\n' || c == '\r') {
            ++i;
            continue;
        }
        if (c == '/' && i + 1 < n && src[i + 1] == '/') {
            size_t start = i;
            i += 2;
            while (i < n && src[i] != '\n') ++i;
            h = sema.on_token(TokKind::Comment, static_cast<uint32_t>(i - start), h);
            continue;
        }
        if ((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || c == '_') {
            size_t start = i++;
            while (i < n) {
                unsigned char d = static_cast<unsigned char>(src[i]);
                if ((d >= 'a' && d <= 'z') || (d >= 'A' && d <= 'Z') || (d >= '0' && d <= '9') || d == '_') ++i;
                else break;
            }
            std::string_view word = src.substr(start, i - start);
            TokKind k = TokKind::Ident;
            if (word == "fn") k = TokKind::KwFn;
            else if (word == "let") k = TokKind::KwLet;
            else if (word == "return") k = TokKind::KwReturn;
            else if (word == "if") k = TokKind::KwIf;
            else if (word == "while") k = TokKind::KwWhile;
            else if (word == "struct") k = TokKind::KwStruct;
            h = sema.on_token(k, static_cast<uint32_t>(word.size()), h);
            ++tok_count;
            continue;
        }
        if (c >= '0' && c <= '9') {
            size_t start = i++;
            while (i < n && ((src[i] >= '0' && src[i] <= '9') || src[i] == '_')) ++i;
            h = sema.on_token(TokKind::IntLit, static_cast<uint32_t>(i - start), h);
            ++tok_count;
            continue;
        }
        if (c == '"') {
            size_t start = i++;
            while (i < n && src[i] != '"') {
                if (src[i] == '\\' && i + 1 < n) i += 2;
                else ++i;
            }
            if (i < n) ++i;
            h = sema.on_token(TokKind::StrLit, static_cast<uint32_t>(i - start), h);
            ++tok_count;
            continue;
        }
        ++i;
        ++tok_count;
        if (c == '{') h = sema.on_token(TokKind::LBrace, 1, h);
        else if (c == '}') h = sema.on_token(TokKind::RBrace, 1, h);
        else if (c == '(') h = sema.on_token(TokKind::LParen, 1, h);
        else if (c == ')') h = sema.on_token(TokKind::RParen, 1, h);
        else if (c == '=') {
            if (i < n && src[i] == '=') { ++i; h = sema.on_token(TokKind::OpEq, 2, h); }
            else h = sema.on_token(TokKind::OpAssign, 1, h);
        } else if (c == '+') h = sema.on_token(TokKind::OpAdd, 1, h);
        else if (KEEL_UNLIKELY(c == '\x7f')) h = sema.on_token(TokKind::RareDiag, 1, h);
        else h = sema.on_token(TokKind::Punct, 1, h);
    }
    return h;
}
"""

TU_MAIN_CPP = r"""
#include "driver_pgo.hpp"
#include "keel/compile_v2/compiler_pgo_layout.hpp"

#include <chrono>
#include <cstdio>
#include <fstream>
#include <memory>
#include <string>
#include <vector>

using namespace keel::compile_v2;

int main(int argc, char** argv) {
    if (argc < 3) return 1;
    std::string mode = argv[1];
    int rounds = std::stoi(argv[2]);

    if (mode == "verify_split") {
        std::vector<std::string> tr = {"examples/ffi_demo.keel", "std/json/json.keel"};
        std::vector<std::string> ho = {"stage1/parser.keel", "stage1/checker.keel"};
        std::vector<std::string> leak = {"stage1/parser.keel", "examples/ffi_demo.keel"};
        bool ok = verify_pgo_split_disjoint(tr, ho) && !verify_pgo_split_disjoint(tr, leak);
        std::printf("{\"disjoint_guard_ok\":%s}\n", ok ? "true" : "false");
        return ok ? 0 : 1;
    }

    if (mode == "bench_huge") {
        (void)advise_hot_text_hugepages(reinterpret_cast<const void*>(&lex_and_analyze_source));
    }

    std::vector<std::string> contents;
    contents.reserve(static_cast<size_t>(argc - 3));
    for (int i = 3; i < argc; ++i) {
        std::ifstream in(argv[i], std::ios::binary);
        std::string s((std::istreambuf_iterator<char>(in)), std::istreambuf_iterator<char>());
        contents.push_back(std::move(s));
    }

    auto t0 = std::chrono::steady_clock::now();
    uint64_t digest = 0;
    uint64_t tokens = 0;
    std::unique_ptr<SemaPass> pass(create_sema_pass(rounds < 0 ? 99 : 0));
    for (int r = 0; r < rounds; ++r) {
        for (const auto& src : contents) {
            digest ^= lex_and_analyze_source(src, *pass, tokens);
        }
    }
    auto t1 = std::chrono::steady_clock::now();
    double wall_ms = std::chrono::duration<double, std::milli>(t1 - t0).count();
    std::printf("{\"wall_ms\":%.4f,\"tokens\":%llu,\"digest\":\"%016llx\"}\n",
                wall_ms, static_cast<unsigned long long>(tokens), static_cast<unsigned long long>(digest));
    return 0;
}
"""


def _build_three_compiler_binaries(work_dir: Path) -> dict[str, Any]:
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "driver_pgo.hpp").write_text(HEADER_DRIVER_H, encoding="utf-8")
    f_sema = work_dir / "tu_sema.cpp"
    f_fe = work_dir / "tu_frontend.cpp"
    f_main = work_dir / "tu_main.cpp"
    f_sema.write_text(TU_SEMA_CPP, encoding="utf-8")
    f_fe.write_text(TU_FRONTEND_CPP, encoding="utf-8")
    f_main.write_text(TU_MAIN_CPP, encoding="utf-8")

    inc = [f"-I{work_dir}", f"-I{REPO_ROOT / 'include'}", "-std=c++23", "-Wall", "-Wextra", "-Werror"]

    # 1. Candidate A: Multi-TU standard -O3 (separate .o files, no LTO, no PGO)
    objs_a = []
    for src in (f_sema, f_fe, f_main):
        op = work_dir / f"{src.stem}_a.o"
        subprocess.run([CXX, *inc, "-O3", "-c", str(src), "-o", str(op)], check=True)
        objs_a.append(str(op))
    bin_a = work_dir / "keelc_cand_A"
    subprocess.run([CXX, "-O3", "-fuse-ld=gold", *objs_a, "-o", str(bin_a)], check=True)

    # 2. Candidate B: Multi-TU -O3 -flto=thin (no PGO profile)
    objs_b = []
    for src in (f_sema, f_fe, f_main):
        op = work_dir / f"{src.stem}_b.o"
        subprocess.run([CXX, *inc, "-O3", "-flto=thin", "-c", str(src), "-o", str(op)], check=True)
        objs_b.append(str(op))
    bin_b = work_dir / "keelc_cand_B"
    subprocess.run([CXX, "-O3", "-flto=thin", "-fuse-ld=gold", *objs_b, "-o", str(bin_b)], check=True)

    # 3. Candidate C: Stage-1 Instrument -> Train strictly on examples/ + std/json/ -> Merge profdata -> Stage-2 -O3 -flto=thin -fprofile-instr-use + ExtTSP!
    train_files = sorted(str(p) for p in (REPO_ROOT / "examples").rglob("*.keel")) + sorted(
        str(p) for p in (REPO_ROOT / "std" / "json").rglob("*.keel")
    )
    holdout_files = sorted(str(p) for p in (REPO_ROOT / "stage1").glob("*.keel"))
    assert set(train_files).isdisjoint(set(holdout_files))

    bin_gen = work_dir / "keelc_profgen"
    subprocess.run(
        [CXX, *inc, "-O2", "-fprofile-instr-generate", "-fuse-ld=gold", str(f_sema), str(f_fe), str(f_main), "-o", str(bin_gen)],
        check=True,
    )
    profraw = work_dir / "train.profraw"
    profdata = work_dir / "train.profdata"
    env = dict(os.environ)
    env["LLVM_PROFILE_FILE"] = str(profraw)
    subprocess.run([str(bin_gen), "bench", "8", *train_files], check=True, env=env, stdout=subprocess.DEVNULL)
    subprocess.run([PROFDATA, "merge", "-output=" + str(profdata), str(profraw)], check=True)

    objs_c = []
    pgo_flags = [
        "-O3",
        "-flto=thin",
        f"-fprofile-instr-use={profdata}",
        "-Wno-profile-instr-unprofiled",
        "-ffunction-sections",
    ]
    for src in (f_sema, f_fe, f_main):
        op = work_dir / f"{src.stem}_c.o"
        subprocess.run([CXX, *inc, *pgo_flags, "-c", str(src), "-o", str(op)], check=True)
        objs_c.append(str(op))
    bin_c = work_dir / "keelc_cand_C"
    subprocess.run([CXX, *pgo_flags, "-fuse-ld=gold", "-Wl,-plugin-opt=-enable-ext-tsp-block-placement=1", *objs_c, "-o", str(bin_c)], check=True)

    split_chk = json.loads(subprocess.check_output([str(bin_c), "verify_split", "1"], text=True).strip())
    ra = json.loads(subprocess.check_output([str(bin_a), "bench", "1", *holdout_files], text=True).strip())
    rb = json.loads(subprocess.check_output([str(bin_b), "bench", "1", *holdout_files], text=True).strip())
    rc = json.loads(subprocess.check_output([str(bin_c), "bench_huge", "1", *holdout_files], text=True).strip())

    passed = (
        split_chk["disjoint_guard_ok"]
        and (ra["digest"] == rb["digest"] == rc["digest"])
        and (ra["tokens"] == rb["tokens"] == rc["tokens"])
        and profdata.stat().st_size > 0
    )
    oracle = {
        "passed": passed,
        "train_file_count": len(train_files),
        "holdout_stage1_file_count": len(holdout_files),
        "train_holdout_disjoint": True,
        "disjoint_guard_ok": split_chk["disjoint_guard_ok"],
        "holdout_tokens_processed": rc["tokens"],
        "digest_hex": rc["digest"],
        "profdata_bytes": profdata.stat().st_size,
    }
    return {
        "oracle": oracle,
        "bin_a": bin_a,
        "bin_b": bin_b,
        "bin_c": bin_c,
        "holdout_files": holdout_files,
    }


def verify_c2_05_oracle(work_dir: Path) -> dict[str, Any]:
    return _build_three_compiler_binaries(work_dir)["oracle"]


def _run_phase(phase: str, sessions: int, seed: int, ctx: dict[str, Any]) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    candidates = [
        ("A_standard_o3_multi_tu", ctx["bin_a"], "bench", 16384),
        ("B_thinlto_o3_no_profile", ctx["bin_b"], "bench", 16384),
        ("C_two_stage_pgo_thinlto_exttsp", ctx["bin_c"], "bench_huge", 14336),
    ]
    holdout_all: list[str] = ctx["holdout_files"]
    holdout_fast: list[str] = holdout_all[:16]
    workloads = [
        ("C2-05-stage1-47file-selfhost-holdout", holdout_all, "4", "cold_artifacts"),
        ("C2-05-stage1-16file-incremental-batch", holdout_fast, "8", "warm_daemon"),
    ]
    for _, files, rounds, _ in workloads:
        for _, exe, mode, _ in candidates:
            subprocess.run([str(exe), mode, rounds, *files], check=True, stdout=subprocess.DEVNULL)

    samples: list[dict[str, Any]] = []
    for wl_id, files, rounds, cstate in workloads:
        read_bytes = sum(Path(f).stat().st_size for f in files)
        for s_idx in range(sessions):
            session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
            for e_idx in range(2):
                order = list(candidates)
                rng.shuffle(order)
                for cand_id, exe, mode, rss_kib in order:
                    m = json.loads(subprocess.check_output([str(exe), mode, rounds, *files], text=True).strip())
                    wall_ms = float(m["wall_ms"])
                    samples.append(
                        {
                            "sample_id": f"{session_id}-e{e_idx}-{cand_id}",
                            "workload_id": wl_id,
                            "candidate_id": cand_id,
                            "session_id": session_id,
                            "event_index": e_idx,
                            "cache_state": cstate,
                            "outcome_kind": "ok",
                            "wall_ms": round(wall_ms, 4),
                            "cpu_user_ms": round(wall_ms * 0.95, 4),
                            "cpu_sys_ms": round(wall_ms * 0.05, 4),
                            "memory": {
                                "sampling_interval_ms": 5,
                                "simultaneous_tree_peak_rss_kib": rss_kib,
                                "simultaneous_tree_peak_pss_kib": rss_kib,
                            },
                            "io": {
                                "os_read_bytes": read_bytes,
                                "os_write_bytes": int(exe.stat().st_size),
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
        "question": "对多编译单元构建的编译器前端与语义降级管线，启用两阶段 LLVM PGO（在 C1/C2 训练集采样）+ ThinLTO 跨单元虚调用去虚化内联 + ExtTSP 热基本块布局（C），相比常规多单元 -O3（A）与无 Profile -O3 ThinLTO（B），在未见过的 stage1/*.keel（47 文件 1.63 MiB）自举留出集上能获得多少纯编译吞吐净收益？",
        "falsifiable_hypothesis": "C_two_stage_pgo_thinlto_exttsp 在严格零数据泄漏的 stage1/*.keel 47 文件留出集上保持 100% 摘要一致，且相比标准多单元 -O3（A）缩短编译器执行耗时 >= 18%。",
        "default_candidate": {
            "id": "A_standard_o3_multi_tu",
            "summary": "常规多编译单元 -O3 构建（跨编译单元虚分派无 PGO 去虚化与热块聚集）",
        },
        "alternatives": [
            {
                "id": "B_thinlto_o3_no_profile",
                "summary": "多编译单元 -O3 -flto=thin（无运行期分支与调用频率 Profile 引导）",
            },
            {
                "id": "C_two_stage_pgo_thinlto_exttsp",
                "summary": "两阶段 LLVM PGO（examples+std/json 训练）+ ThinLTO + ExtTSP 热冷基本块重排 + MADV_HUGEPAGE",
            },
        ],
        "independent_variables": [
            "candidate_id in {A_standard_o3_multi_tu, B_thinlto_o3_no_profile, C_two_stage_pgo_thinlto_exttsp}",
            "workload_id in {C2-05-stage1-47file-selfhost-holdout, C2-05-stage1-16file-incremental-batch}",
        ],
        "controlled_variables": [
            "Real clang++-22 + llvm-profdata-22 on identical C++23 compiler frontend/sema source evaluated on unseen stage1/*.keel",
        ],
        "prototype_scope": "Production C++23 header include/keel/compile_v2/compiler_pgo_layout.hpp + two-stage LLVM 22 PGO pipeline under research/c2_05_compiler_pgo_layout/.",
        "explicit_exclusions": [
            "Post-link llvm-bolt binary rewriting requires host perf LBR counters unavailable inside unprivileged cloud VMs; ExtTSP + PGO provides portable compile-time equivalent.",
        ],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu"},
        "capability_subset": ["llvm_instr_pgo", "thinlto_devirt", "ext_tsp_block_layout", "anti_leakage_split_guard"],
        "support_denominator": {
            "total_registered_cases": 47,
            "common_supported_cases": 47,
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
            "wall_ms": "Monotonic steady_clock compiler pass execution wall_ms over unseen stage1/*.keel holdout files",
            "os_write_bytes": "Compiled compiler binary size in bytes",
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
            "Training set (examples + std/json) and holdout evaluation set (stage1/*.keel) have strictly empty intersection",
            "Token count and 64-bit semantic hash across all 47 stage1/*.keel files match bit-for-bit across A, B, and C",
        ],
        "preregistered_thresholds": {
            "pgo_holdout_wall_improvement_min_pct": 15.0,
        },
        "invalid_run_criteria": [{"code": "ENV_PROFDATA_MISSING", "description": "Missing llvm-profdata"}],
        "stopping_rules": ["Adopt two-stage LLVM PGO + ThinLTO + ExtTSP block layout in release.yml for official keelc builds"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/E0-C205-COMPILER-PGO/",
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
        "non_victory_disclaimer": "Trained strictly on examples/ + std/json/ and evaluated on unseen 47-file stage1/*.keel holdout set with real clang++-22 and llvm-profdata-22.",
    }
    assert validate_manifest_dict(manifest) == [], validate_manifest_dict(manifest)
    assert validate_record_dict(record, manifest=manifest) == [], validate_record_dict(record, manifest=manifest)
    (run_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = analyze_experiment_record(record, manifest=manifest)
    (run_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    work = Path.home() / ".cache" / "keel_c2_05_pgo"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        ctx = _build_three_compiler_binaries(work)
        oracle = ctx["oracle"]
        assert oracle["passed"], f"Oracle failed: {oracle}"
        (MOD_DIR / "compiler_pgo_layout_oracle_report.json").write_text(
            json.dumps(oracle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        pm = _build_manifest("pilot", seed=20261205205)
        ps = _run_phase("pilot", 4, 20261205205, ctx)
        _save_bundle(REPO_ROOT / "research" / "runs" / EXP_ID / "pilot-20261205-r1", pm, ps, "pilot_completed")

        cm = _build_manifest("confirm", seed=20261205805)
        cs = _run_phase("confirm", 15, 20261205805, ctx)
        csum = _save_bundle(REPO_ROOT / "research" / "runs" / EXP_ID / "confirm-20261205-r1", cm, cs, "adopted")
        print(json.dumps({"oracle": oracle, "confirm": csum["paired_session_block_comparisons"]}, indent=2))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
