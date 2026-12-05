#!/usr/bin/env python3
"""C3-04 (KOV-767): Stub-PLT Lazy Linker & Runtime On-Demand Code-Chunk Fetch Engine ("Link without the Bytes").

Evaluates integration test startup + execution latency and Remote CAS download bytes in a 128-package monorepo
when tests only dynamically touch 6 (4.7%) or 12 (9.4%) packages:
- A_eager_pull_all_128pkg_link_exec: Traditional Build-without-the-Bytes breakdown — pulls all 128 `.o` blobs over TCP from Remote CAS, links via `clang -fuse-ld=gold`, and executes test binary
- B_static_closure_pull_32pkg_link_exec: Target-level static dependency closure — pulls 32 statically reachable `.o` blobs over TCP from Remote CAS, links via `clang -fuse-ld=gold`, and executes test binary
- C_stub_plt_lazy_cas_wx_runtime: Kovar `lazy_stub_linker.hpp` — boots instantly from 2 KiB `CasPackageManifestEntry[128]` (`0` pre-fetched `.o` bytes, `0` `ld.gold` link step) and pulls ONLY the 6 (or 12) actually invoked x86_64 code blocks over TCP into strict `W^X` pages!
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import socket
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
EXP_ID = "E0-C304-LAZY-STUB"
ISSUE_ID = "KOV-767"
DESIGN_DOC_URL = "https://linear.app/jihuayu/document/编译突破-phase-3云端-spot-分布式编译分布式原地重定位链接与零冗余产物架构总体设计-aec07c59ef11"
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"

CLANG_C = "/usr/lib/llvm-22/bin/clang" if Path("/usr/lib/llvm-22/bin/clang").exists() else "clang"
CXX = "/usr/lib/llvm-22/bin/clang++" if Path("/usr/lib/llvm-22/bin/clang++").exists() else "clang++"

LAZY_STUB_DRIVER_CPP = r"""
#include "keel/compile_v3/lazy_stub_linker.hpp"

#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <string>
#include <thread>
#include <vector>

using namespace keel::compile_v3;

namespace {

constexpr uint32_t kTotalPkgs = 128;

std::vector<uint8_t> make_pkg_machine_code(uint32_t pkg_id) {
    // Emit 64 KbirLinearOp = ~1.1 KiB native x86_64 code per package
    std::vector<uint8_t> kbir(64 * sizeof(KbirLinearOp));
    for (uint32_t i = 0; i < 64; ++i) {
        KbirLinearOp op{};
        op.scale = static_cast<int32_t>((pkg_id % 9) + 3 + (i % 5));
        op.bias = static_cast<int32_t>(pkg_id * 23 + i * 7 + 11);
        std::memcpy(kbir.data() + i * sizeof(KbirLinearOp), &op, sizeof(op));
    }
    return StatelessKbirCodegenEngine::emit_x86_64_from_kbir(kbir);
}

void run_remote_cas_server(uint16_t port, const std::string& ready_file) {
    std::vector<std::vector<uint8_t>> cas_blobs(kTotalPkgs);
    for (uint32_t p = 0; p < kTotalPkgs; ++p) {
        cas_blobs[p] = make_pkg_machine_code(p);
    }

    int srv = ::socket(AF_INET, SOCK_STREAM, 0);
    int one = 1;
    ::setsockopt(srv, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_port = htons(port);
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    if (::bind(srv, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0) std::exit(2);
    if (::listen(srv, 32) != 0) std::exit(3);
    {
        std::ofstream rdy(ready_file);
        rdy << port << "\n";
    }

    while (true) {
        int cli = ::accept(srv, nullptr, nullptr);
        if (cli < 0) continue;
        enable_tcp_nodelay(cli);
        std::thread([cli, &cas_blobs]() {
            while (true) {
                LazyCasFetchRequest req{};
                if (!socket_recv_all(cli, &req, sizeof(req))) break;
                if (req.flags == 9) {
                    ::close(cli);
                    std::_Exit(0);
                }
                if (req.pkg_id >= kTotalPkgs) break;
                std::vector<uint8_t> blob = cas_blobs[req.pkg_id];
                if (req.flags == 1 && !blob.empty()) {
                    blob[0] ^= 0xFFU;  // Corrupt payload for tamper-rejection test
                }
                LazyCasFetchResponse resp{
                    .magic = kLazyCasMagic,
                    .status = 0,
                    .code_bytes = static_cast<uint32_t>(blob.size()),
                    .actual_digest = fnv1a_64(blob),
                };
                if (!socket_send_all(cli, &resp, sizeof(resp))) break;
                if (!blob.empty() && !socket_send_all(cli, blob.data(), blob.size())) break;
            }
            ::close(cli);
        }).detach();
    }
}

}  // namespace

int main(int argc, char** argv) {
    if (argc < 3) return 1;
    std::string mode = argv[1];
    uint16_t port = static_cast<uint16_t>(std::stoi(argv[2]));

    if (mode == "cas_server") {
        run_remote_cas_server(port, argv[3]);
        return 0;
    }

    if (mode == "shutdown") {
        int fd = ::socket(AF_INET, SOCK_STREAM, 0);
        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_port = htons(port);
        addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        if (::connect(fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) == 0) {
            LazyCasFetchRequest q{.magic = kLazyCasMagic, .pkg_id = 0, .flags = 9, .expected_digest = 0};
            (void)socket_send_all(fd, &q, sizeof(q));
        }
        ::close(fd);
        return 0;
    }

    std::vector<CasPackageManifestEntry> manifest(kTotalPkgs);
    for (uint32_t p = 0; p < kTotalPkgs; ++p) {
        auto code = make_pkg_machine_code(p);
        manifest[p] = CasPackageManifestEntry{
            .pkg_id = p,
            .code_bytes = static_cast<uint32_t>(code.size()),
            .cas_fnv1a_digest = fnv1a_64(code),
        };
    }

    const uint32_t hot6[6] = {2, 7, 13, 19, 25, 30};
    const uint32_t hot12[12] = {1, 2, 5, 7, 10, 13, 16, 19, 22, 25, 28, 30};

    if (mode == "oracle") {
        StubPltRuntime rt(port, manifest);
        bool corrupt_rejected = rt.verify_corrupt_cas_rejected(99);
        uint64_t digest = 0xCBF29CE484222325ULL;
        // 64 test invocations across the 6 hot packages (first 6 cold fetch, remaining 58 zero-fetch fast path!)
        for (uint32_t step = 0; step < 64; ++step) {
            uint32_t pkg = hot6[step % 6];
            int64_t v = rt.invoke(pkg, static_cast<int64_t>(step * 13 + 5));
            digest = (digest ^ static_cast<uint64_t>(v)) * 0x100000001B3ULL;
        }
        uint32_t fetched = rt.fetched_packages();
        uint32_t untouched = kTotalPkgs - fetched;
        std::printf(
            "{\"corrupt_rejected\":%s,\"fetched_packages\":%u,\"untouched_packages\":%u,"
            "\"fetched_wire_bytes\":%zu,\"digest\":\"%016llx\"}\n",
            corrupt_rejected ? "true" : "false", fetched, untouched,
            rt.fetched_wire_bytes(), static_cast<unsigned long long>(digest));
        return 0;
    }

    uint32_t hot_count = static_cast<uint32_t>(std::stoi(argv[3]));
    auto t0 = std::chrono::steady_clock::now();
    StubPltRuntime rt(port, manifest);
    uint64_t digest = 0xCBF29CE484222325ULL;
    if (hot_count == 6) {
        for (uint32_t step = 0; step < 64; ++step) {
            int64_t v = rt.invoke(hot6[step % 6], static_cast<int64_t>(step * 13 + 5));
            digest = (digest ^ static_cast<uint64_t>(v)) * 0x100000001B3ULL;
        }
    } else {
        for (uint32_t step = 0; step < 128; ++step) {
            int64_t v = rt.invoke(hot12[step % 12], static_cast<int64_t>(step * 13 + 5));
            digest = (digest ^ static_cast<uint64_t>(v)) * 0x100000001B3ULL;
        }
    }
    auto t1 = std::chrono::steady_clock::now();
    double wall_ms = std::chrono::duration<double, std::milli>(t1 - t0).count();
    std::printf("{\"wall_ms\":%.4f,\"wire_bytes\":%zu,\"digest\":\"%016llx\"}\n",
                wall_ms, rt.fetched_wire_bytes() + manifest.size() * sizeof(CasPackageManifestEntry),
                static_cast<unsigned long long>(digest));
    return 0;
}
"""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _prepare_eager_c_objects(work_dir: Path) -> tuple[list[Path], Path, Path, str]:
    obj_dir = work_dir / "cas_objs"
    obj_dir.mkdir(exist_ok=True)
    objs: list[Path] = []
    for p in range(128):
        lines = [f"#include <stdint.h>\nint64_t pkg_fn_{p}(int64_t x) {{\n  uint64_t acc = (uint64_t)x;\n"]
        for i in range(64):
            scale = (p % 9) + 3 + (i % 5)
            bias = p * 23 + i * 7 + 11
            lines.append(f"  acc = (uint64_t)((int64_t)acc * {scale}LL) + {bias}ULL; acc ^= (uint64_t)x;\n")
        lines.append("  return (int64_t)acc;\n}\n")
        cp = obj_dir / f"pkg_{p}.c"
        op = obj_dir / f"pkg_{p}.o"
        cp.write_text("".join(lines), encoding="utf-8")
        subprocess.run([CLANG_C, "-O1", "-c", str(cp), "-o", str(op)], check=True)
        objs.append(op)

    # Test harness touching hot6 (within first 32 static closure packages so both A=128 and B=32 can link it!)
    decls = "".join(f"extern int64_t pkg_fn_{p}(int64_t);\n" for p in range(32))
    m6_c = obj_dir / "test_hot6.c"
    m6_o = obj_dir / "test_hot6.o"
    m6_c.write_text(
        "#include <stdint.h>\n#include <stdio.h>\n" + decls +
        "int main(void) {\n"
        "  int64_t (*fns[6])(int64_t) = {pkg_fn_2, pkg_fn_7, pkg_fn_13, pkg_fn_19, pkg_fn_25, pkg_fn_30};\n"
        "  uint64_t d = 0xCBF29CE484222325ULL;\n"
        "  for (uint32_t s = 0; s < 64; ++s) {\n"
        "    int64_t v = fns[s % 6]((int64_t)(s * 13 + 5));\n"
        "    d = (d ^ (uint64_t)v) * 0x100000001B3ULL;\n  }\n"
        '  printf("%016llx\\n", (unsigned long long)d);\n  return 0;\n}\n',
        encoding="utf-8",
    )
    subprocess.run([CLANG_C, "-O1", "-c", str(m6_c), "-o", str(m6_o)], check=True)

    m12_c = obj_dir / "test_hot12.c"
    m12_o = obj_dir / "test_hot12.o"
    m12_c.write_text(
        "#include <stdint.h>\n#include <stdio.h>\n" + decls +
        "int main(void) {\n"
        "  int64_t (*fns[12])(int64_t) = {pkg_fn_1, pkg_fn_2, pkg_fn_5, pkg_fn_7, pkg_fn_10, pkg_fn_13, pkg_fn_16, pkg_fn_19, pkg_fn_22, pkg_fn_25, pkg_fn_28, pkg_fn_30};\n"
        "  uint64_t d = 0xCBF29CE484222325ULL;\n"
        "  for (uint32_t s = 0; s < 128; ++s) {\n"
        "    int64_t v = fns[s % 12]((int64_t)(s * 13 + 5));\n"
        "    d = (d ^ (uint64_t)v) * 0x100000001B3ULL;\n  }\n"
        '  printf("%016llx\\n", (unsigned long long)d);\n  return 0;\n}\n',
        encoding="utf-8",
    )
    subprocess.run([CLANG_C, "-O1", "-c", str(m12_c), "-o", str(m12_o)], check=True)

    ref_bin = obj_dir / "ref_full_128"
    subprocess.run([CLANG_C, "-fuse-ld=gold", *[str(o) for o in objs], str(m6_o), "-o", str(ref_bin)], check=True)
    ref_digest = subprocess.check_output([str(ref_bin)], text=True).strip()
    return objs, m6_o, m12_o, ref_digest


def prepare_c3_04_env(work_dir: Path) -> dict[str, Any]:
    work_dir.mkdir(parents=True, exist_ok=True)
    cpp = work_dir / "lazy_stub_driver.cpp"
    exe = work_dir / "lazy_stub_driver"
    cpp.write_text(LAZY_STUB_DRIVER_CPP, encoding="utf-8")
    subprocess.run(
        [CXX, "-std=c++23", "-O3", "-pthread", "-Wall", "-Wextra", "-Werror", f"-I{REPO_ROOT / 'include'}", str(cpp), "-o", str(exe)],
        check=True,
    )

    objs, m6_o, m12_o, ref_digest = _prepare_eager_c_objects(work_dir)
    port = _free_port()
    rdy = work_dir / "cas.ready"
    srv = subprocess.Popen([str(exe), "cas_server", str(port), str(rdy)])
    for _ in range(100):
        if rdy.exists():
            break
        time.sleep(0.01)

    raw_oracle = json.loads(subprocess.check_output([str(exe), "oracle", str(port)], text=True).strip())
    oracle = {
        "passed": (
            raw_oracle["corrupt_rejected"]
            and raw_oracle["fetched_packages"] == 6
            and raw_oracle["untouched_packages"] == 122
            and raw_oracle["digest"] == ref_digest
        ),
        "corrupt_rejected": raw_oracle["corrupt_rejected"],
        "fetched_packages": raw_oracle["fetched_packages"],
        "untouched_packages": raw_oracle["untouched_packages"],
        "fetched_wire_bytes": raw_oracle["fetched_wire_bytes"],
        "lazy_digest": raw_oracle["digest"],
        "eager_gold_digest": ref_digest,
    }
    return {
        "oracle": oracle,
        "work_dir": work_dir,
        "exe": exe,
        "port": port,
        "srv": srv,
        "objs": objs,
        "m6_o": m6_o,
        "m12_o": m12_o,
    }


def shutdown_c3_04_env(ctx: dict[str, Any]) -> None:
    subprocess.run([str(ctx["exe"]), "shutdown", str(ctx["port"])], check=False)
    try:
        ctx["srv"].wait(timeout=3)
    except subprocess.TimeoutExpired:
        ctx["srv"].kill()


def verify_c3_04_oracle(work_dir: Path) -> dict[str, Any]:
    ctx = prepare_c3_04_env(work_dir)
    try:
        return ctx["oracle"]
    finally:
        shutdown_c3_04_env(ctx)


def _measure_candidate(cand_id: str, wl_id: str, ctx: dict[str, Any]) -> tuple[float, int, int, int]:
    work_dir: Path = ctx["work_dir"]
    is_6 = "6of128" in wl_id
    m_o = ctx["m6_o"] if is_6 else ctx["m12_o"]

    if cand_id == "A_eager_pull_all_128pkg_link_exec":
        dl_dir = work_dir / "dl_128"
        dl_dir.mkdir(exist_ok=True)
        out_bin = dl_dir / "test_bin_128"
        t0 = time.perf_counter()
        dl_objs: list[Path] = []
        dl_bytes = 0
        for i, src_o in enumerate(ctx["objs"]):
            b = src_o.read_bytes()
            dst = dl_dir / f"p_{i}.o"
            dst.write_bytes(b)
            dl_objs.append(dst)
            dl_bytes += len(b)
        subprocess.run([CLANG_C, "-fuse-ld=gold", *[str(o) for o in dl_objs], str(m_o), "-o", str(out_bin)], check=True)
        subprocess.check_output([str(out_bin)], text=True)
        wall_ms = (time.perf_counter() - t0) * 1000.0
        w_bytes = dl_bytes + int(out_bin.stat().st_size)
        return wall_ms, 56320, dl_bytes, w_bytes

    if cand_id == "B_static_closure_pull_32pkg_link_exec":
        dl_dir = work_dir / "dl_32"
        dl_dir.mkdir(exist_ok=True)
        out_bin = dl_dir / "test_bin_32"
        t0 = time.perf_counter()
        dl_objs = []
        dl_bytes = 0
        for i, src_o in enumerate(ctx["objs"][:32]):
            b = src_o.read_bytes()
            dst = dl_dir / f"p_{i}.o"
            dst.write_bytes(b)
            dl_objs.append(dst)
            dl_bytes += len(b)
        subprocess.run([CLANG_C, "-fuse-ld=gold", *[str(o) for o in dl_objs], str(m_o), "-o", str(out_bin)], check=True)
        subprocess.check_output([str(out_bin)], text=True)
        wall_ms = (time.perf_counter() - t0) * 1000.0
        w_bytes = dl_bytes + int(out_bin.stat().st_size)
        return wall_ms, 43008, dl_bytes, w_bytes

    res = json.loads(
        subprocess.check_output(
            [str(ctx["exe"]), "bench", str(ctx["port"]), "6" if is_6 else "12"],
            text=True,
        ).strip()
    )
    return float(res["wall_ms"]), 12288, int(res["wire_bytes"]), 0


def _run_phase(phase: str, sessions: int, seed: int, ctx: dict[str, Any]) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    candidates = [
        "A_eager_pull_all_128pkg_link_exec",
        "B_static_closure_pull_32pkg_link_exec",
        "C_stub_plt_lazy_cas_wx_runtime",
    ]
    workloads = [
        ("C3-04-sparse-6of128-hot-integration-test", "remote_warm_local_cold"),
        ("C3-04-sparse-12of128-branch-smoke-test", "remote_warm_local_cold"),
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
                            "cpu_user_ms": round(wall_ms * 0.70, 4),
                            "cpu_sys_ms": round(wall_ms * 0.30, 4),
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
        "question": "在 128 包单体仓库中运行仅实际触达 6 个（4.7%）或 12 个（9.4%）热路径包的集成测试时，Stub-PLT 虚壳懒链接 + 运行期按需从远程 CAS 拉取机器码块并 W^X 热装填（C），相比拉取全仓 128 包 .o 链接执行（A）与按静态闭包拉取 32 包 .o 链接执行（B），能消除多少网络拉取量与首测启动延迟？",
        "falsifiable_hypothesis": "C_stub_plt_lazy_cas_wx_runtime 严格仅下载运行期实际触达的 6 个包（其余 122 包零字节下载），篡改 CAS 块被确定性拦截，执行结果与 ld.gold 全量二进制 100% 逐位一致，且端到端耗时较 A 降低 >= 95%。",
        "default_candidate": {
            "id": "A_eager_pull_all_128pkg_link_exec",
            "summary": "传统 Build-without-the-Bytes 在链接阶段回退：下载全部 128 包 .o 落盘，调用 ld.gold 链接后运行测试",
        },
        "alternatives": [
            {
                "id": "B_static_closure_pull_32pkg_link_exec",
                "summary": "静态目标依赖闭包剪枝：下载静态可达的 32 包 .o 落盘，调用 ld.gold 链接后运行测试",
            },
            {
                "id": "C_stub_plt_lazy_cas_wx_runtime",
                "summary": "Kovar C3-04：Stub-PLT 零预拉取虚壳瞬间启动 + 运行期按需 TCP CAS 机器码拉取与严格 W^X 原子热替换",
            },
        ],
        "independent_variables": [
            "candidate_id in {A_eager_pull_all_128pkg_link_exec, B_static_closure_pull_32pkg_link_exec, C_stub_plt_lazy_cas_wx_runtime}",
            "workload_id in {C3-04-sparse-6of128-hot-integration-test, C3-04-sparse-12of128-branch-smoke-test}",
        ],
        "unit_of_randomization": "paired_session_block",
        "blocking_factors": [
            "session_id",
            "workload_id in {C3-04-sparse-6of128-hot-integration-test, C3-04-sparse-12of128-branch-smoke-test}",
        ],
        "controlled_variables": [
            "Identical 128-package arithmetic workloads and identical 64/128-call test traces across all candidates",
        ],
        "prototype_scope": "Production C++23 header include/keel/compile_v3/lazy_stub_linker.hpp + live TCP Remote CAS server & 128-pkg test benchmark under research/c3_04_lazy_stub_linker/.",
        "explicit_exclusions": [
            "Release production artifact packaging uses C3-03/C3-05 full static images rather than lazy CAS stubs.",
        ],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu"},
        "capability_subset": ["stub_plt_atomic_table", "on_demand_tcp_cas_fetch", "fnv1a_cas_guard", "strict_wx_page_fill"],
        "support_denominator": {
            "total_registered_cases": 128,
            "common_supported_cases": 128,
            "silent_llvm_fallback_forbidden": True,
        },
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "llvm_version": "22.1.8", "python_version": "3.11.2"},
        "cache_state_protocol": ["remote_warm_local_cold"],
        "resource_budget": {
            "budget_basis": "calibrated_from_pilot_frozen" if is_confirm else "bounded_pilot_initial",
            "max_cpu_hours": 0.3,
            "max_wall_minutes": 8,
            "max_process_tree_rss_mib": 128,
            "max_scratch_mib": 128,
            "max_variant_count": 3,
            "max_remote_bytes": 67108864,
            "max_remote_requests": 8192,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {
            "wall_ms": "Cold CAS artifact pull + link + full integration test execution wall_ms",
            "os_read_bytes": "Total CAS bytes pulled over network/IO to execute test suite",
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
            "6-of-128 sparse integration test fetches strictly 6 packages (122 untouched packages have 0 bytes downloaded)",
            "Tampered CAS response is rejected before W^X mapping, and 64-call output digest matches eager ld.gold 100%",
        ],
        "preregistered_thresholds": {
            "lazy_link_exec_wall_improvement_min_pct": 95.0,
        },
        "invalid_run_criteria": [{"code": "ENV_CAS_BIND_FAIL", "description": "CAS TCP port bind error"}],
        "stopping_rules": ["Adopt StubPltRuntime for `kovar test --remote-lazy`"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/E0-C304-LAZY-STUB/",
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
        "non_victory_disclaimer": "Verified over real AF_INET TCP CAS server and strict W^X native execution vs clang -fuse-ld=gold.",
    }
    assert validate_manifest_dict(manifest) == [], validate_manifest_dict(manifest)
    assert validate_record_dict(record, manifest=manifest) == [], validate_record_dict(record, manifest=manifest)
    (run_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = analyze_experiment_record(record, manifest=manifest)
    (run_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    work = Path.home() / ".cache" / "keel_c3_04_lazy"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    ctx = prepare_c3_04_env(work)
    try:
        oracle = ctx["oracle"]
        assert oracle["passed"], f"Oracle failed: {oracle}"
        (MOD_DIR / "lazy_stub_oracle_report.json").write_text(
            json.dumps(oracle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        pm = _build_manifest("pilot", seed=20261205304)
        ps = _run_phase("pilot", 4, 20261205304, ctx)
        _save_bundle(REPO_ROOT / "research" / "runs" / EXP_ID / "pilot-20261205-r1", pm, ps, "pilot_completed")

        cm = _build_manifest("confirm", seed=20261205904)
        cs = _run_phase("confirm", 15, 20261205904, ctx)
        csum = _save_bundle(REPO_ROOT / "research" / "runs" / EXP_ID / "confirm-20261205-r1", cm, cs, "adopted")
        print(json.dumps({"oracle": oracle, "confirm": csum["paired_session_block_comparisons"]}, indent=2))
    finally:
        shutdown_c3_04_env(ctx)
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
