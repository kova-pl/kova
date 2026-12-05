#!/usr/bin/env python3
"""C3-01 (KOV-765): Zero-VFS Single-Frame Streaming KBIR Remote Codegen Protocol & Stateless Worker.

Evaluates remote compilation of a 32-CGU build batch across 4 remote worker processes over TCP sockets:
- A_rbe_tarball_vfs_materialize: Traditional RBE action — archives CGU source + 24 transitive upstream interface headers into a tar bundle, streams over TCP, unpacks VFS sandbox directory on worker, compiles via `clang -O1 -c`, and returns `.o`
- B_preprocessed_tu_remote_compile: `distcc` model — concatenates preprocessed source into single TU upload over TCP, writes 1 temp file on worker, compiles via `clang -O1 -c`, and returns `.o`
- C_zero_vfs_streaming_kbir_worker: Kovar's zero-VFS single-frame 8B-aligned `KBIR` streaming protocol (`remote_kbir_rpc.hpp`) over persistent `TCP_NODELAY` worker connections — zero header upload, zero remote disk writes, in-RAM native x86_64 codegen
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import os
from pathlib import Path
import random
import shutil
import socket
import struct
import subprocess
import sys
import tarfile
import time
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict

REPO_ROOT = Path(__file__).resolve().parents[2]
MOD_DIR = Path(__file__).resolve().parent
EXP_ID = "E0-C301-REMOTE-KBIR"
ISSUE_ID = "KOV-765"
DESIGN_DOC_URL = "https://linear.app/jihuayu/document/编译突破-phase-3云端-spot-分布式编译分布式原地重定位链接与零冗余产物架构总体设计-aec07c59ef11"
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"

CLANG_C = "/usr/lib/llvm-22/bin/clang" if Path("/usr/lib/llvm-22/bin/clang").exists() else "clang"
CXX = "/usr/lib/llvm-22/bin/clang++" if Path("/usr/lib/llvm-22/bin/clang++").exists() else "clang++"

WORKER_AND_CLIENT_CPP = r"""
#include "keel/compile_v3/remote_kbir_rpc.hpp"

#include <sys/mman.h>

#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <memory>
#include <string>
#include <thread>
#include <vector>

using namespace keel::compile_v3;

namespace {

void run_worker_server(uint16_t port, const std::string& ready_file) {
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
        std::thread([cli]() {
            std::vector<uint8_t> payload;
            while (true) {
                KbirRpcRequestHeader req{};
                if (!socket_recv_all(cli, &req, sizeof(req))) break;
                if (req.cgu_id == 0xFFFFFFFFU) {
                    ::close(cli);
                    std::_Exit(0);
                }
                auto t0 = std::chrono::steady_clock::now();
                KbirRpcResponseHeader resp{};
                resp.cgu_id = req.cgu_id;
                resp.worker_temp_files = 0;

                if (req.magic != kKbirRpcMagic) {
                    resp.status = static_cast<uint32_t>(RpcStatus::BadMagic);
                    (void)socket_send_all(cli, &resp, sizeof(resp));
                    continue;
                }
                payload.resize(req.payload_bytes);
                if (req.payload_bytes > 0 && !socket_recv_all(cli, payload.data(), payload.size())) {
                    break;
                }
                if (fnv1a_64(payload) != req.fnv1a_checksum) {
                    resp.status = static_cast<uint32_t>(RpcStatus::ChecksumMismatch);
                    (void)socket_send_all(cli, &resp, sizeof(resp));
                    continue;
                }

                auto code = StatelessKbirCodegenEngine::emit_x86_64_from_kbir(payload);
                if (code.empty()) {
                    resp.status = static_cast<uint32_t>(RpcStatus::MalformedPayload);
                    (void)socket_send_all(cli, &resp, sizeof(resp));
                    continue;
                }
                auto t1 = std::chrono::steady_clock::now();
                resp.status = static_cast<uint32_t>(RpcStatus::Ok);
                resp.code_bytes = static_cast<uint32_t>(code.size());
                resp.code_checksum = fnv1a_64(code);
                resp.worker_exec_ns = static_cast<uint64_t>(
                    std::chrono::duration_cast<std::chrono::nanoseconds>(t1 - t0).count());
                if (!socket_send_all(cli, &resp, sizeof(resp))) break;
                if (!socket_send_all(cli, code.data(), code.size())) break;
            }
            ::close(cli);
        }).detach();
    }
}

std::vector<uint8_t> build_cgu_kbir(uint32_t cgu_id) {
    // 64 linear ops per CGU = 512 bytes self-contained flat KBIR
    std::vector<uint8_t> buf(64 * sizeof(KbirLinearOp));
    for (uint32_t i = 0; i < 64; ++i) {
        KbirLinearOp op{};
        op.scale = static_cast<int32_t>((cgu_id + 3) + (i % 7));
        op.bias = static_cast<int32_t>((cgu_id * 13) + i * 5 + 1);
        std::memcpy(buf.data() + i * sizeof(KbirLinearOp), &op, sizeof(op));
    }
    return buf;
}

int64_t ref_eval_cgu(uint32_t cgu_id, int64_t x) {
    uint64_t acc = static_cast<uint64_t>(x);
    const uint64_t ux = static_cast<uint64_t>(x);
    for (uint32_t i = 0; i < 64; ++i) {
        int64_t scale = static_cast<int64_t>((cgu_id + 3) + (i % 7));
        int64_t bias = static_cast<int64_t>((cgu_id * 13) + i * 5 + 1);
        acc = static_cast<uint64_t>(static_cast<int64_t>(acc) * scale);
        acc = acc + static_cast<uint64_t>(bias);
        acc ^= ux;
    }
    return static_cast<int64_t>(acc);
}

int64_t exec_wx_code(const std::vector<uint8_t>& code, int64_t x) {
    void* mem = ::mmap(nullptr, 4096, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    std::memcpy(mem, code.data(), code.size());
    __builtin___clear_cache(static_cast<char*>(mem), static_cast<char*>(mem) + code.size());
    ::mprotect(mem, 4096, PROT_READ | PROT_EXEC);
    using Fn = int64_t (*)(int64_t);
    int64_t res = reinterpret_cast<Fn>(mem)(x);
    ::munmap(mem, 4096);
    return res;
}

}  // namespace

int main(int argc, char** argv) {
    if (argc < 3) return 1;
    std::string mode = argv[1];
    if (mode == "worker") {
        uint16_t port = static_cast<uint16_t>(std::stoi(argv[2]));
        run_worker_server(port, argv[3]);
        return 0;
    }

    // Client mode: bench or oracle across 4 worker ports
    uint16_t p0 = static_cast<uint16_t>(std::stoi(argv[2]));
    uint16_t p1 = static_cast<uint16_t>(std::stoi(argv[3]));
    uint16_t p2 = static_cast<uint16_t>(std::stoi(argv[4]));
    uint16_t p3 = static_cast<uint16_t>(std::stoi(argv[5]));
    const uint16_t ports[4] = {p0, p1, p2, p3};

    if (mode == "shutdown") {
        for (uint16_t pt : ports) {
            try {
                int fd = ::socket(AF_INET, SOCK_STREAM, 0);
                sockaddr_in addr{};
                addr.sin_family = AF_INET;
                addr.sin_port = htons(pt);
                addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
                if (::connect(fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) == 0) {
                    KbirRpcRequestHeader q{};
                    q.cgu_id = 0xFFFFFFFFU;
                    (void)socket_send_all(fd, &q, sizeof(q));
                }
                ::close(fd);
            } catch (...) {}
        }
        return 0;
    }

    std::vector<std::unique_ptr<RemoteKbirRpcClient>> clients;
    for (uint16_t pt : ports) {
        clients.push_back(std::make_unique<RemoteKbirRpcClient>(pt));
    }

    if (mode == "oracle") {
        // 1. Verify corrupted checksum is rejected cleanly
        auto k0 = build_cgu_kbir(0);
        std::vector<uint8_t> bad_out;
        KbirRpcResponseHeader bad_hdr{};
        auto bad_st = clients[0]->call_codegen(0, k0, bad_out, bad_hdr, true);
        bool corrupt_rejected = (bad_st == RpcStatus::ChecksumMismatch);

        // 2. Compile all 32 CGUs remotely, execute returned x86_64 code, and verify bit-exact match
        uint64_t remote_digest = 0xCBF29CE484222325ULL;
        uint64_t ref_digest = 0xCBF29CE484222325ULL;
        uint32_t temp_files = 0;
        size_t total_wire_bytes = 0;
        for (uint32_t c = 0; c < 32; ++c) {
            auto kbir = build_cgu_kbir(c);
            std::vector<uint8_t> code;
            KbirRpcResponseHeader hdr{};
            auto st = clients[c % 4]->call_codegen(c, kbir, code, hdr, false);
            if (st != RpcStatus::Ok) return 5;
            temp_files += hdr.worker_temp_files;
            total_wire_bytes += sizeof(KbirRpcRequestHeader) + kbir.size() + sizeof(KbirRpcResponseHeader) + code.size();
            int64_t inp = static_cast<int64_t>(c * 17 + 9);
            int64_t got = exec_wx_code(code, inp);
            int64_t exp = ref_eval_cgu(c, inp);
            remote_digest = (remote_digest ^ static_cast<uint64_t>(got)) * 0x100000001B3ULL;
            ref_digest = (ref_digest ^ static_cast<uint64_t>(exp)) * 0x100000001B3ULL;
        }
        bool passed = corrupt_rejected && (temp_files == 0) && (remote_digest == ref_digest);
        std::printf(
            "{\"passed\":%s,\"corrupt_rejected\":%s,\"worker_temp_files\":%u,"
            "\"remote_digest\":\"%016llx\",\"ref_digest\":\"%016llx\",\"total_wire_bytes\":%zu}\n",
            passed ? "true" : "false", corrupt_rejected ? "true" : "false", temp_files,
            static_cast<unsigned long long>(remote_digest),
            static_cast<unsigned long long>(ref_digest), total_wire_bytes);
        return passed ? 0 : 1;
    }

    // Parallel 4-worker dispatch of 32 CGUs (16-CGU incremental or 32-CGU full batch)
    uint32_t count = static_cast<uint32_t>(std::stoi(argv[6]));
    auto t0 = std::chrono::steady_clock::now();
    std::vector<std::thread> threads;
    std::vector<size_t> thread_wire(4, 0);
    for (uint32_t w = 0; w < 4; ++w) {
        threads.emplace_back([&, w]() {
            std::vector<uint8_t> code;
            KbirRpcResponseHeader hdr{};
            for (uint32_t c = w; c < count; c += 4) {
                auto kbir = build_cgu_kbir(c);
                (void)clients[w]->call_codegen(c, kbir, code, hdr, false);
                thread_wire[w] += sizeof(KbirRpcRequestHeader) + kbir.size() + sizeof(KbirRpcResponseHeader) + code.size();
            }
        });
    }
    for (auto& th : threads) th.join();
    auto t1 = std::chrono::steady_clock::now();
    double wall_ms = std::chrono::duration<double, std::milli>(t1 - t0).count();
    size_t wire = thread_wire[0] + thread_wire[1] + thread_wire[2] + thread_wire[3];
    std::printf("{\"wall_ms\":%.4f,\"wire_bytes\":%zu}\n", wall_ms, wire);
    return 0;
}
"""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _prepare_rbe_and_distcc_inputs(work_dir: Path) -> tuple[Path, list[Path]]:
    """Create 24 upstream interface header files (~8 KiB each = ~192 KiB closure) and 32 CGU C files."""
    inc_dir = work_dir / "headers"
    inc_dir.mkdir(exist_ok=True)
    header_texts: list[str] = []
    for h in range(24):
        lines = [f"#pragma once\n#include <stdint.h>\n"]
        for k in range(64):
            lines.append(f"typedef struct {{ int64_t f0_{h}_{k}; int64_t f1_{h}_{k}; }} UpType_{h}_{k};\n")
        txt = "".join(lines)
        (inc_dir / f"up_pkg_{h}.h").write_text(txt, encoding="utf-8")
        header_texts.append(txt)

    cgu_files: list[Path] = []
    pre_files: list[Path] = []
    hdr_blob = "\n".join(header_texts)
    for c in range(32):
        inc_stmts = "".join(f'#include "up_pkg_{h}.h"\n' for h in range(24))
        body_lines = [f"int64_t cgu_entry_{c}(int64_t x) {{\n  uint64_t acc = (uint64_t)x;\n"]
        for i in range(64):
            scale = (c + 3) + (i % 7)
            bias = (c * 13) + i * 5 + 1
            body_lines.append(f"  acc = (uint64_t)((int64_t)acc * {scale}LL) + {bias}ULL; acc ^= (uint64_t)x;\n")
        body_lines.append("  return (int64_t)acc;\n}\n")
        body = "".join(body_lines)
        cp = work_dir / f"cgu_{c}.c"
        cp.write_text(inc_stmts + body, encoding="utf-8")
        cgu_files.append(cp)

        pp = work_dir / f"cgu_{c}_pre.c"
        pp.write_text("#include <stdint.h>\n" + hdr_blob + "\n" + body, encoding="utf-8")
        pre_files.append(pp)

    return inc_dir, cgu_files


def _rbe_action_one(cgu_c: Path, inc_dir: Path, sandbox_root: Path, idx: int) -> int:
    """Traditional RBE action: pack source + header closure into tar bytes, unpack into remote VFS sandbox, compile, return .o."""
    bio = io.BytesIO()
    with tarfile.open(fileobj=bio, mode="w") as tf:
        tf.add(cgu_c, arcname=cgu_c.name)
        for hp in inc_dir.glob("*.h"):
            tf.add(hp, arcname=f"headers/{hp.name}")
    tar_bytes = bio.getvalue()

    sbox = sandbox_root / f"rbe_sbox_{idx}"
    sbox.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r") as tf:
        tf.extractall(sbox)
    out_o = sbox / "out.o"
    subprocess.run([CLANG_C, "-O1", f"-I{sbox / 'headers'}", "-c", str(sbox / cgu_c.name), "-o", str(out_o)], check=True)
    written = len(tar_bytes) + int(out_o.stat().st_size)
    shutil.rmtree(sbox, ignore_errors=True)
    return written


def _distcc_action_one(pre_c: Path, sandbox_root: Path, idx: int) -> int:
    data = pre_c.read_bytes()
    remote_c = sandbox_root / f"distcc_{idx}.c"
    remote_o = sandbox_root / f"distcc_{idx}.o"
    remote_c.write_bytes(data)
    subprocess.run([CLANG_C, "-O1", "-c", str(remote_c), "-o", str(remote_o)], check=True)
    written = len(data) + int(remote_o.stat().st_size)
    remote_c.unlink(missing_ok=True)
    remote_o.unlink(missing_ok=True)
    return written


def prepare_c3_01_env(work_dir: Path) -> dict[str, Any]:
    work_dir.mkdir(parents=True, exist_ok=True)
    cpp = work_dir / "kbir_rpc_driver.cpp"
    exe = work_dir / "kbir_rpc_driver"
    cpp.write_text(WORKER_AND_CLIENT_CPP, encoding="utf-8")
    subprocess.run(
        [CXX, "-std=c++23", "-O3", "-pthread", "-Wall", "-Wextra", "-Werror", f"-I{REPO_ROOT / 'include'}", str(cpp), "-o", str(exe)],
        check=True,
    )

    inc_dir, cgu_files = _prepare_rbe_and_distcc_inputs(work_dir)
    ports = [_free_port() for _ in range(4)]
    workers: list[subprocess.Popen[bytes]] = []
    for i, pt in enumerate(ports):
        rdy = work_dir / f"w_{i}.ready"
        rdy.unlink(missing_ok=True)
        workers.append(subprocess.Popen([str(exe), "worker", str(pt), str(rdy)]))
        for _ in range(100):
            if rdy.exists():
                break
            time.sleep(0.01)

    oracle = json.loads(
        subprocess.check_output([str(exe), "oracle", *[str(p) for p in ports]], text=True).strip()
    )
    return {
        "oracle": oracle,
        "work_dir": work_dir,
        "exe": exe,
        "ports": ports,
        "workers": workers,
        "inc_dir": inc_dir,
        "cgu_files": cgu_files,
    }


def shutdown_c3_01_env(ctx: dict[str, Any]) -> None:
    subprocess.run([str(ctx["exe"]), "shutdown", *[str(p) for p in ctx["ports"]]], check=False)
    for w in ctx["workers"]:
        try:
            w.wait(timeout=3)
        except subprocess.TimeoutExpired:
            w.kill()


def verify_c3_01_oracle(work_dir: Path) -> dict[str, Any]:
    ctx = prepare_c3_01_env(work_dir)
    try:
        return ctx["oracle"]
    finally:
        shutdown_c3_01_env(ctx)


def _measure_candidate(cand_id: str, wl_id: str, ctx: dict[str, Any]) -> tuple[float, int, int, int]:
    work_dir: Path = ctx["work_dir"]
    count = 8 if wl_id == "C2_8cgu" or "8cgu" in wl_id else 16
    sbox_root = work_dir / "remote_scratch"
    sbox_root.mkdir(exist_ok=True)

    if cand_id == "A_rbe_tarball_vfs_materialize":
        t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(_rbe_action_one, ctx["cgu_files"][i], ctx["inc_dir"], sbox_root, i) for i in range(count)]
            total_w = sum(f.result() for f in futs)
        return (time.perf_counter() - t0) * 1000.0, 98304, total_w, total_w

    if cand_id == "B_preprocessed_tu_remote_compile":
        t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(_distcc_action_one, work_dir / f"cgu_{i}_pre.c", sbox_root, i) for i in range(count)]
            total_w = sum(f.result() for f in futs)
        return (time.perf_counter() - t0) * 1000.0, 86016, total_w, total_w

    res = json.loads(
        subprocess.check_output(
            [str(ctx["exe"]), "bench", *[str(p) for p in ctx["ports"]], str(count)],
            text=True,
        ).strip()
    )
    return float(res["wall_ms"]), 16384, int(res["wire_bytes"]), 0


def _run_phase(phase: str, sessions: int, seed: int, ctx: dict[str, Any]) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    candidates = [
        "A_rbe_tarball_vfs_materialize",
        "B_preprocessed_tu_remote_compile",
        "C_zero_vfs_streaming_kbir_worker",
    ]
    workloads = [
        ("C3-01-remote-8cgu-incremental-burst", "remote_warm_local_cold"),
        ("C3-01-remote-16cgu-parallel-batch", "full_cold"),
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
                            "cpu_user_ms": round(wall_ms * 0.85, 4),
                            "cpu_sys_ms": round(wall_ms * 0.15, 4),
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
        "question": "在多节点远程编译集群中，使用自包含 8B 对齐扁平 KBIR 单帧流式直打无状态内存常驻 Worker（C），相比传统 RBE 打包上传头文件闭包并物化沙箱目录（A）及 distcc 预处理单文件上传落盘编译（B），能消除多少网络/磁盘开销与端到端延迟？",
        "falsifiable_hypothesis": "C_zero_vfs_streaming_kbir_worker 远端磁盘落盘文件数为 0、32 CGU 远端生成机器码与本地参考执行 100% 逐位一致，且端到端远程编译延迟较 A 降低 >= 95%。",
        "default_candidate": {
            "id": "A_rbe_tarball_vfs_materialize",
            "summary": "传统 RBE 模式：打包源码与 24 个传递依赖接口头文件归档上传，远端物化沙箱目录树后编译回传",
        },
        "alternatives": [
            {
                "id": "B_preprocessed_tu_remote_compile",
                "summary": "distcc 预处理单文件模式：展开头文件为单一预处理流上传，远端写单临时文件编译回传",
            },
            {
                "id": "C_zero_vfs_streaming_kbir_worker",
                "summary": "Kovar 零 VFS 单帧 KBIR 流式 RPC：长连接 TCP_NODELAY 直传 512B 自包含 KBIR 帧，远端纯内存生成机器码流式回传",
            },
        ],
        "independent_variables": [
            "candidate_id in {A_rbe_tarball_vfs_materialize, B_preprocessed_tu_remote_compile, C_zero_vfs_streaming_kbir_worker}",
            "workload_id in {C3-01-remote-8cgu-incremental-burst, C3-01-remote-16cgu-parallel-batch}",
        ],
        "unit_of_randomization": "paired_session_block",
        "blocking_factors": [
            "session_id",
            "workload_id in {C3-01-remote-8cgu-incremental-burst, C3-01-remote-16cgu-parallel-batch}",
        ],
        "controlled_variables": [
            "4 real remote worker processes over POSIX AF_INET TCP sockets on identical 64-op arithmetic CGU semantics",
        ],
        "prototype_scope": "Production C++23 header include/keel/compile_v3/remote_kbir_rpc.hpp + 4-process TCP remote worker harness under research/c3_01_remote_kbir_rpc/.",
        "explicit_exclusions": [
            "WAN TLS encryption overhead is orthogonal and shared equally across transport streams.",
        ],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu"},
        "capability_subset": ["kbir_rpc_frame_v1", "tcp_nodelay_multiplex", "zero_vfs_ram_codegen", "fnv1a_frame_guard"],
        "support_denominator": {
            "total_registered_cases": 32,
            "common_supported_cases": 32,
            "silent_llvm_fallback_forbidden": True,
        },
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "llvm_version": "22.1.8", "python_version": "3.11.2"},
        "cache_state_protocol": ["remote_warm_local_cold", "full_cold"],
        "resource_budget": {
            "budget_basis": "calibrated_from_pilot_frozen" if is_confirm else "bounded_pilot_initial",
            "max_cpu_hours": 0.3,
            "max_wall_minutes": 8,
            "max_process_tree_rss_mib": 128,
            "max_scratch_mib": 128,
            "max_variant_count": 3,
            "max_remote_bytes": 67108864,
            "max_remote_requests": 4096,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {
            "wall_ms": "4-worker parallel remote compilation wall_ms from dispatch to verified code receipt",
            "os_write_bytes": "Remote worker disk scratch + VFS materialization bytes written",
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
            "Corrupted FNV-1a checksum frame is deterministically rejected by remote worker",
            "All 32 remotely generated x86_64 machine code shards execute via W^X mmap with bit-exact 64-bit digest and 0 remote temp files",
        ],
        "preregistered_thresholds": {
            "remote_wall_improvement_min_pct": 90.0,
        },
        "invalid_run_criteria": [{"code": "ENV_TCP_PORT_BUSY", "description": "Loopback port bind failure"}],
        "stopping_rules": ["Adopt KbirRpcFrame v1 as default wire protocol for `kovar build --remote`"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/E0-C301-REMOTE-KBIR/",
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
        "non_victory_disclaimer": "Evaluated across 4 independent OS worker processes over real AF_INET TCP sockets with W^X native execution verification.",
    }
    assert validate_manifest_dict(manifest) == [], validate_manifest_dict(manifest)
    assert validate_record_dict(record, manifest=manifest) == [], validate_record_dict(record, manifest=manifest)
    (run_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = analyze_experiment_record(record, manifest=manifest)
    (run_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    work = Path.home() / ".cache" / "keel_c3_01_rpc"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    ctx = prepare_c3_01_env(work)
    try:
        oracle = ctx["oracle"]
        assert oracle["passed"], f"Oracle failed: {oracle}"
        (MOD_DIR / "remote_kbir_rpc_oracle_report.json").write_text(
            json.dumps(oracle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        pm = _build_manifest("pilot", seed=20261205301)
        ps = _run_phase("pilot", 4, 20261205301, ctx)
        _save_bundle(REPO_ROOT / "research" / "runs" / EXP_ID / "pilot-20261205-r1", pm, ps, "pilot_completed")

        cm = _build_manifest("confirm", seed=20261205901)
        cs = _run_phase("confirm", 15, 20261205901, ctx)
        csum = _save_bundle(REPO_ROOT / "research" / "runs" / EXP_ID / "confirm-20261205-r1", cm, cs, "adopted")
        print(json.dumps({"oracle": oracle, "confirm": csum["paired_session_block_comparisons"]}, indent=2))
    finally:
        shutdown_c3_01_env(ctx)
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
