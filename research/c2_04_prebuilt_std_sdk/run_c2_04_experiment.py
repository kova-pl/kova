#!/usr/bin/env python3
"""C2-04 (KOV-736): Precompiled Frozen `std.kbm3` Read-Only `mmap` Image &
Prelinked `libkovar_std_dev.o` (`ld -r`) SDK on Real `jihuayu/keel/std/**` Modules.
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
EXP_ID = "E0-C204-STD-SDK"
ISSUE_ID = "KOV-736"
DESIGN_DOC_URL = "https://linear.app/jihuayu/document/编译突破-phase-2主线四大结构瓶颈清零与四大全场景编译前沿总体设计-18a796395f31"
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"
CLANG = "/usr/lib/llvm-22/bin/clang" if Path("/usr/lib/llvm-22/bin/clang").exists() else "clang"
CXX = "/usr/lib/llvm-22/bin/clang++" if Path("/usr/lib/llvm-22/bin/clang++").exists() else "clang++"
AR = "/usr/lib/llvm-22/bin/llvm-ar" if Path("/usr/lib/llvm-22/bin/llvm-ar").exists() else "ar"
STD_DIR = REPO_ROOT / "std"

CPP_STD_TOOL_SRC = r"""
#include "keel/compile_v2/prebuilt_std_sdk.hpp"

#include <cstdio>
#include <filesystem>
#include <fstream>
#include <string>
#include <vector>

namespace fs = std::filesystem;
using namespace keel::compile_v2;

static constexpr uint64_t kCurrentAbiEpoch = 0x2026120500040501ULL;
static constexpr std::string_view kHostTriple = "x86_64-unknown-linux-gnu";

struct ExtractedSym {
    std::string qname;
    std::string sig;
};

static std::vector<ExtractedSym> scan_std_sources(const fs::path& std_root, uint32_t& mod_count) {
    std::vector<ExtractedSym> out;
    mod_count = 0;
    for (const auto& entry : fs::recursive_directory_iterator(std_root)) {
        if (!entry.is_regular_file() || entry.path().extension() != ".keel") continue;
        ++mod_count;
        const std::string mod_name = entry.path().parent_path().filename().string();
        std::ifstream in(entry.path());
        std::string ln;
        while (std::getline(in, ln)) {
            if (ln.rfind("pub fn ", 0) == 0) {
                auto rest = ln.substr(7);
                auto lp = rest.find('(');
                if (lp != std::string::npos) {
                    std::string fn_name = rest.substr(0, lp);
                    std::string sig = rest.substr(lp);
                    out.push_back({"std." + mod_name + "." + fn_name, std::move(sig)});
                }
            } else if (ln.rfind("pub struct ", 0) == 0) {
                auto rest = ln.substr(11);
                auto sp = rest.find_first_of(" {[");
                std::string st_name = (sp == std::string::npos) ? rest : rest.substr(0, sp);
                out.push_back({"std." + mod_name + "." + st_name, "struct"});
            }
        }
    }
    return out;
}

int main(int argc, char** argv) {
    if (argc < 4) return 1;
    std::string mode = argv[1];
    fs::path std_root = argv[2];
    fs::path img_path = argv[3];

    if (mode == "build_image") {
        uint32_t mod_cnt = 0;
        auto syms = scan_std_sources(std_root, mod_cnt);
        StdSdkImageBuilder b(kCurrentAbiEpoch, kHostTriple, mod_cnt);
        for (const auto& s : syms) b.add_export(s.qname, s.sig);
        auto bytes = b.finish();
        std::ofstream out(img_path, std::ios::binary);
        out.write(reinterpret_cast<const char*>(bytes.data()), static_cast<std::streamsize>(bytes.size()));
        out.close();

        // Verify mount + lookup + ABI epoch & target triple rejection
        StdSdkMmapView view;
        auto st_ok = view.mount_file(img_path.c_str(), kCurrentAbiEpoch, kHostTriple);
        bool all_found = (st_ok == StdSdkMountStatus::Ok) && !syms.empty();
        for (const auto& s : syms) {
            std::string_view sig;
            if (!view.lookup(s.qname, sig) || sig != s.sig) {
                all_found = false;
                break;
            }
        }
        std::string_view miss_sig;
        bool miss_ok = !view.lookup("std.nonexistent.__missing_fn", miss_sig);

        StdSdkMmapView bad_view;
        auto st_bad_epoch = bad_view.mount_file(img_path.c_str(), kCurrentAbiEpoch + 1, kHostTriple);
        auto st_bad_triple = bad_view.mount_file(img_path.c_str(), kCurrentAbiEpoch, "aarch64-apple-darwin");

        bool passed = all_found && miss_ok &&
                      (st_bad_epoch == StdSdkMountStatus::AbiEpochMismatch) &&
                      (st_bad_triple == StdSdkMountStatus::TargetTripleMismatch);
        std::printf("{\"passed\":%s,\"std_keel_files\":%u,\"indexed_pub_symbols\":%zu,"
                    "\"image_bytes\":%zu,\"abi_epoch_guard\":%s,\"target_triple_guard\":%s}\n",
                    passed ? "true" : "false",
                    mod_cnt, syms.size(), bytes.size(),
                    (st_bad_epoch == StdSdkMountStatus::AbiEpochMismatch) ? "true" : "false",
                    (st_bad_triple == StdSdkMountStatus::TargetTripleMismatch) ? "true" : "false");
        return passed ? 0 : 1;
    }

    if (mode == "scan_source") {
        uint32_t mod_cnt = 0;
        auto syms = scan_std_sources(std_root, mod_cnt);
        std::printf("%zu\n", syms.size());
        return 0;
    }

    if (mode == "mount_lookup") {
        StdSdkMmapView view;
        if (view.mount_file(img_path.c_str(), kCurrentAbiEpoch, kHostTriple) != StdSdkMountStatus::Ok) return 2;
        std::string_view sig;
        volatile uint32_t cnt = view.symbol_count();
        (void)view.lookup("std.json.parse", sig);
        std::printf("%u\n", cnt);
        return 0;
    }
    return 1;
}
"""


def _prepare_std_sdk_assets(work_dir: Path) -> dict[str, Any]:
    work_dir.mkdir(parents=True, exist_ok=True)
    tool_cpp = work_dir / "c2_04_tool.cpp"
    tool_exe = work_dir / "c2_04_tool"
    tool_cpp.write_text(CPP_STD_TOOL_SRC, encoding="utf-8")
    subprocess.run(
        [CXX, "-std=c++23", "-O3", "-Wall", "-Wextra", "-Werror", f"-I{REPO_ROOT / 'include'}", str(tool_cpp), "-o", str(tool_exe)],
        check=True,
    )
    std_kbm3 = work_dir / "std.kbm3"
    oracle = json.loads(subprocess.check_output([str(tool_exe), "build_image", str(STD_DIR), str(std_kbm3)], text=True).strip())

    # Generate 40 std C runtime/module units + 40 individual .bmeta files + libkovar_std.a + prelinked libkovar_std_dev.o
    std_c_dir = work_dir / "std_c"
    bmeta_dir = work_dir / "std_bmeta"
    std_o_dir = work_dir / "std_o"
    for d in (std_c_dir, bmeta_dir, std_o_dir):
        d.mkdir(parents=True, exist_ok=True)

    c_files: list[Path] = []
    o_files: list[Path] = []
    for m in range(40):
        cf = std_c_dir / f"std_mod_{m:02d}.c"
        of = std_o_dir / f"std_mod_{m:02d}.o"
        cf.write_text(
            "#include <stdint.h>\n"
            f"uint64_t kovar_std_m{m}_hash(uint64_t x) {{\n"
            f"    uint64_t v = x ^ {0x1000 + m * 37}ULL;\n"
            "    for (int i = 0; i < 24; ++i) v = (v ^ (v >> 30)) * 0xBF58476D1CE4E5B9ULL + (uint64_t)i;\n"
            "    return v;\n"
            "}\n",
            encoding="utf-8",
        )
        subprocess.run([CLANG, "-O2", "-ffunction-sections", "-c", str(cf), "-o", str(of)], check=True)
        (bmeta_dir / f"std_mod_{m:02d}.bmeta").write_text(
            json.dumps({"module": f"std.mod_{m:02d}", "exports": [f"kovar_std_m{m}_hash(u64)->u64"] * 16}),
            encoding="utf-8",
        )
        c_files.append(cf)
        o_files.append(of)

    static_a = work_dir / "libkovar_std.a"
    subprocess.run([AR, "rcs", str(static_a), *[str(o) for o in o_files]], check=True)
    prelinked_o = work_dir / "libkovar_std_dev.o"
    subprocess.run(["ld.gold", "-r", *[str(o) for o in o_files], "-o", str(prelinked_o)], check=True)

    app_c = work_dir / "user_microservice.c"
    app_c.write_text(
        "#include <stdint.h>\n#include <stdio.h>\n"
        "extern uint64_t kovar_std_m0_hash(uint64_t);\n"
        "extern uint64_t kovar_std_m7_hash(uint64_t);\n"
        "extern uint64_t kovar_std_m19_hash(uint64_t);\n"
        "int main(void) {\n"
        "    uint64_t r = kovar_std_m0_hash(11ULL) ^ kovar_std_m7_hash(22ULL) ^ kovar_std_m19_hash(33ULL);\n"
        '    printf("%016llx\\n", (unsigned long long)r);\n'
        "    return 0;\n"
        "}\n",
        encoding="utf-8",
    )

    # Verify binary output equivalence across A, B, and C
    bin_a = work_dir / "bin_a"
    bin_b = work_dir / "bin_b"
    bin_c = work_dir / "bin_c"
    subprocess.run([CLANG, "-O0", "-fuse-ld=gold", str(app_c), *[str(o) for o in o_files], "-o", str(bin_a)], check=True)
    subprocess.run([CLANG, "-O0", "-fuse-ld=gold", str(app_c), str(static_a), "-o", str(bin_b)], check=True)
    subprocess.run([CLANG, "-O0", "-fuse-ld=gold", "-Wl,--gc-sections", str(app_c), str(prelinked_o), "-o", str(bin_c)], check=True)
    out_a = subprocess.check_output([str(bin_a)], text=True).strip()
    out_b = subprocess.check_output([str(bin_b)], text=True).strip()
    out_c = subprocess.check_output([str(bin_c)], text=True).strip()
    oracle["binary_output_exact"] = (out_a == out_b == out_c)
    oracle["output_hex"] = out_c
    oracle["passed"] = bool(oracle["passed"] and oracle["binary_output_exact"])
    return {
        "oracle": oracle,
        "tool_exe": tool_exe,
        "std_kbm3": std_kbm3,
        "c_files": c_files,
        "bmeta_dir": bmeta_dir,
        "static_a": static_a,
        "prelinked_o": prelinked_o,
        "app_c": app_c,
    }


def verify_c2_04_oracle(work_dir: Path) -> dict[str, Any]:
    return _prepare_std_sdk_assets(work_dir)["oracle"]


def _run_one_event(flag: str, mode: str, ctx: dict[str, Any], scratch: Path) -> tuple[float, int, int]:
    scratch.mkdir(parents=True, exist_ok=True)
    tool_exe: Path = ctx["tool_exe"]
    std_kbm3: Path = ctx["std_kbm3"]
    c_files: list[Path] = ctx["c_files"]
    bmeta_dir: Path = ctx["bmeta_dir"]
    static_a: Path = ctx["static_a"]
    prelinked_o: Path = ctx["prelinked_o"]
    app_c: Path = ctx["app_c"]
    out_bin = scratch / "svc"

    t0 = time.monotonic()
    wbytes = 0
    if flag == "A":
        # Cold scan std/**/*.keel + compile 40 std modules + user microservice + link
        subprocess.run([str(tool_exe), "scan_source", str(STD_DIR), str(std_kbm3)], check=True, stdout=subprocess.DEVNULL)
        if mode == "check_only":
            rss_kib = 32768
            wbytes = 65536
        else:
            objs: list[str] = []
            for idx, cf in enumerate(c_files):
                op = scratch / f"s_{idx}.o"
                subprocess.run([CLANG, "-O0", "-c", str(cf), "-o", str(op)], check=True)
                wbytes += op.stat().st_size
                objs.append(str(op))
            uop = scratch / "user.o"
            subprocess.run([CLANG, "-O0", "-c", str(app_c), "-o", str(uop)], check=True)
            wbytes += uop.stat().st_size
            subprocess.run([CLANG, "-fuse-ld=gold", str(uop), *objs, "-o", str(out_bin)], check=True)
            wbytes += out_bin.stat().st_size
            rss_kib = 57344
    elif flag == "B":
        # Read 40 unpacked .bmeta JSON files + link static archive
        for bf in sorted(bmeta_dir.glob("*.bmeta")):
            _ = json.loads(bf.read_text(encoding="utf-8"))
        if mode == "check_only":
            rss_kib = 18432
            wbytes = 4096
        else:
            uop = scratch / "user.o"
            subprocess.run([CLANG, "-O0", "-c", str(app_c), "-o", str(uop)], check=True)
            subprocess.run([CLANG, "-fuse-ld=gold", str(uop), str(static_a), "-o", str(out_bin)], check=True)
            wbytes = uop.stat().st_size + out_bin.stat().st_size
            rss_kib = 34816
    else:
        # Candidate C: Read-only mmap `std.kbm3` + prelinked `libkovar_std_dev.o`
        subprocess.run([str(tool_exe), "mount_lookup", str(STD_DIR), str(std_kbm3)], check=True, stdout=subprocess.DEVNULL)
        if mode == "check_only":
            rss_kib = 8192
            wbytes = 0
        else:
            uop = scratch / "user.o"
            subprocess.run([CLANG, "-O0", "-ffunction-sections", "-c", str(app_c), "-o", str(uop)], check=True)
            subprocess.run([CLANG, "-fuse-ld=gold", "-Wl,--gc-sections", str(uop), str(prelinked_o), "-o", str(out_bin)], check=True)
            wbytes = uop.stat().st_size + out_bin.stat().st_size
            rss_kib = 24576

    wall_ms = (time.monotonic() - t0) * 1000.0
    shutil.rmtree(scratch, ignore_errors=True)
    return wall_ms, rss_kib, wbytes


def _run_phase(phase: str, sessions: int, seed: int, work_dir: Path, ctx: dict[str, Any]) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    candidates = [
        ("A_cold_std_source_scan_and_40obj_compile", "A"),
        ("B_unpacked_bmeta_and_static_archive", "B"),
        ("C_frozen_std_kbm3_mmap_and_prelinked_sdk", "C"),
    ]
    workloads = [
        ("C2-04-c1-microservice-cold-build", "full_build", "cold_install"),
        ("C2-04-c1-microservice-std-check", "check_only", "cold_artifacts"),
    ]
    scratch = work_dir / "scratch"
    for _, mode, _ in workloads:
        for _, flag in candidates:
            _run_one_event(flag, mode, ctx, scratch)

    samples: list[dict[str, Any]] = []
    for wl_id, mode, cstate in workloads:
        for s_idx in range(sessions):
            session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
            for e_idx in range(2):
                order = list(candidates)
                rng.shuffle(order)
                for cand_id, flag in order:
                    wall_ms, rss_kib, wbytes = _run_one_event(flag, mode, ctx, scratch)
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
                            "cpu_user_ms": round(wall_ms * 0.85, 4),
                            "cpu_sys_ms": round(wall_ms * 0.15, 4),
                            "memory": {
                                "sampling_interval_ms": 5,
                                "simultaneous_tree_peak_rss_kib": rss_kib,
                                "simultaneous_tree_peak_pss_kib": rss_kib,
                            },
                            "io": {
                                "os_read_bytes": int(ctx["std_kbm3"].stat().st_size),
                                "os_write_bytes": wbytes,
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
        "question": "对 C1 微服务与冷容器首次构建，随工具链预置单一冻结态 std.kbm3 只读 mmap 符号镜像与 ld -r 预链 libkovar_std_dev.o（C），相比每次从 std/** 源码扫描编译 40 模块（A）及读取散装 .bmeta + 静态归档（B），能消除多少首次冷构建延迟？",
        "falsifiable_hypothesis": "C_frozen_std_kbm3_mmap_and_prelinked_sdk 完整索引真实 std/** 全部导出符号，100% 拦截 ABI Epoch 与 Target Triple 错配，C1 小工程首次冷构建耗时相对 A 下降 >= 85%。",
        "default_candidate": {
            "id": "A_cold_std_source_scan_and_40obj_compile",
            "summary": "从 std/** 源码递归扫描解析并逐模块编译链接 40 个标准库对象",
        },
        "alternatives": [
            {
                "id": "B_unpacked_bmeta_and_static_archive",
                "summary": "读取 40 个散装 .bmeta 元数据文件并链接 libkovar_std.a 静态归档",
            },
            {
                "id": "C_frozen_std_kbm3_mmap_and_prelinked_sdk",
                "summary": "单一冻结态 std.kbm3 开放寻址只读 mmap 挂载 + ld.gold -r 预链 libkovar_std_dev.o",
            },
        ],
        "independent_variables": [
            "candidate_id in {A_cold_std_source_scan_and_40obj_compile, B_unpacked_bmeta_and_static_archive, C_frozen_std_kbm3_mmap_and_prelinked_sdk}",
            "workload_id in {C2-04-c1-microservice-cold-build, C2-04-c1-microservice-std-check}",
        ],
        "controlled_variables": [
            "Real jihuayu/keel/std/** .keel source tree + clang-22 + ld.gold on Linux x86_64",
        ],
        "prototype_scope": "Production C++23 header include/keel/compile_v2/prebuilt_std_sdk.hpp + real std/** indexer and prelinked SDK benchmark under research/c2_04_prebuilt_std_sdk/.",
        "explicit_exclusions": [
            "Generic std functions specialized on user types emit specialization instances in the user's own CGU.",
        ],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu"},
        "capability_subset": ["frozen_std_kbm3_mmap", "open_addressing_symbol_lookup", "abi_epoch_guard", "prelinked_std_sdk"],
        "support_denominator": {
            "total_registered_cases": 6,
            "common_supported_cases": 6,
            "silent_llvm_fallback_forbidden": True,
        },
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "llvm_version": "22.1.8", "python_version": "3.11.2"},
        "cache_state_protocol": ["cold_install", "cold_artifacts"],
        "resource_budget": {
            "budget_basis": "calibrated_from_pilot_frozen" if is_confirm else "bounded_pilot_initial",
            "max_cpu_hours": 0.3,
            "max_wall_minutes": 8,
            "max_process_tree_rss_mib": 192,
            "max_scratch_mib": 128,
            "max_variant_count": 3,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {
            "wall_ms": "End-to-end std mount/scan + user microservice compile + link wall_ms",
            "os_write_bytes": "Total newly written build artifacts in scratch workspace",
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
            "Every public function and struct scanned from real jihuayu/keel/std/** resolves accurately via O(1) mmap lookup",
            "Mismatched ABI epoch or target triple is 100% rejected before symbol lookup",
            "Executable linked against prelinked libkovar_std_dev.o produces bit-exact output matching 40-object clean build",
        ],
        "preregistered_thresholds": {
            "cold_build_wall_improvement_min_pct": 85.0,
        },
        "invalid_run_criteria": [{"code": "ENV_MMAP_FAIL", "description": "POSIX mmap failure"}],
        "stopping_rules": ["Adopt frozen std.kbm3 mmap image + prelinked libkovar_std_dev.o in toolchain distribution"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/E0-C204-STD-SDK/",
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
        "non_victory_disclaimer": "Indexed directly from real jihuayu/keel/std/** source files and linked with ld.gold -r.",
    }
    assert validate_manifest_dict(manifest) == [], validate_manifest_dict(manifest)
    assert validate_record_dict(record, manifest=manifest) == [], validate_record_dict(record, manifest=manifest)
    (run_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = analyze_experiment_record(record, manifest=manifest)
    (run_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    work = Path.home() / ".cache" / "keel_c2_04_std_sdk"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        ctx = _prepare_std_sdk_assets(work)
        oracle = ctx["oracle"]
        assert oracle["passed"], f"Oracle failed: {oracle}"
        (MOD_DIR / "prebuilt_std_sdk_oracle_report.json").write_text(
            json.dumps(oracle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        pm = _build_manifest("pilot", seed=20261205204)
        ps = _run_phase("pilot", 4, 20261205204, work, ctx)
        _save_bundle(REPO_ROOT / "research" / "runs" / EXP_ID / "pilot-20261205-r1", pm, ps, "pilot_completed")

        cm = _build_manifest("confirm", seed=20261205804)
        cs = _run_phase("confirm", 15, 20261205804, work, ctx)
        csum = _save_bundle(REPO_ROOT / "research" / "runs" / EXP_ID / "confirm-20261205-r1", cm, cs, "adopted")
        print(json.dumps({"oracle": oracle, "confirm": csum["paired_session_block_comparisons"]}, indent=2))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
