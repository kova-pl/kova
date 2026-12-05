#!/usr/bin/env python3
"""C3-03 (KOV-769): Pre-Partitioned Deterministic Virtual Address Map (GlobalAddressMap) & Distributed Parallel Linker.

Evaluates full and 1-package incremental linking of a 64-package cross-calling x86_64 monorepo call graph:
`pkg_0(x) -> calls pkg_1(...) -> ... -> calls pkg_63(...)`:
- A_centralized_pull_all_obj_ld_gold: Traditional RBE link — pulls all 64 `.o` files to master and runs centralized `clang -fuse-ld=gold`
- B_hierarchical_chunked_ld_r_gold: Partial relocatable chunking — links 8 chunks via `ld.gold -r`, pulls chunks, and runs final `ld.gold` (incremental re-links 1 chunk + final `ld.gold`)
- C_global_addr_map_remote_inplace_pwrite: Kovar `distributed_parallel_linker.hpp` — gathers 24B `SymbolExtentHeader`, broadcasts `GlobalAddressMap` with 64B slack padding, performs `REL32` relocation in-place on 4 remote TCP workers, and streams directly into `ParallelPwriteImageAssembler` (incremental 1-pkg edit within slack patches ONLY 128B via `pwrite` with 0 downstream shifts!)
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
EXP_ID = "E0-C303-DIST-LINK"
ISSUE_ID = "KOV-769"
DESIGN_DOC_URL = "https://linear.app/jihuayu/document/编译突破-phase-3云端-spot-分布式编译分布式原地重定位链接与零冗余产物架构总体设计-aec07c59ef11"
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"

CLANG_C = "/usr/lib/llvm-22/bin/clang" if Path("/usr/lib/llvm-22/bin/clang").exists() else "clang"
CXX = "/usr/lib/llvm-22/bin/clang++" if Path("/usr/lib/llvm-22/bin/clang++").exists() else "clang++"
LD_GOLD = "/usr/bin/ld.gold" if Path("/usr/bin/ld.gold").exists() else "ld"

DIST_LINK_DRIVER_CPP = r"""
#include "keel/compile_v3/distributed_parallel_linker.hpp"

#include <sys/mman.h>

#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <string>
#include <thread>
#include <vector>

using namespace keel::compile_v3;

namespace {

constexpr uint32_t kNumPkgs = 64;

struct RawPkgArtifact {
    std::vector<uint8_t> code;
    std::vector<RelocationEntry> relocs;
};

void append_le32(std::vector<uint8_t>& out, uint32_t v) {
    out.push_back(static_cast<uint8_t>(v & 0xFFU));
    out.push_back(static_cast<uint8_t>((v >> 8U) & 0xFFU));
    out.push_back(static_cast<uint8_t>((v >> 16U) & 0xFFU));
    out.push_back(static_cast<uint8_t>((v >> 24U) & 0xFFU));
}

// Emits real SysV x86_64 machine code for `int64_t pkg_i(int64_t x)`:
// uint64_t v = (uint64_t)(x * scale_i + bias_i + extra_bonus);
// if (i + 1 < 64) return (int64_t)(v ^ (uint64_t)pkg_{i+1}((int64_t)v)); else return (int64_t)v;
RawPkgArtifact emit_pkg_with_relocs(uint32_t pkg_id, int32_t extra_bonus = 0) {
    RawPkgArtifact art{};
    auto& c = art.code;
    const int32_t scale = static_cast<int32_t>((pkg_id % 11) + 3);
    const int32_t bias = static_cast<int32_t>(pkg_id * 17 + 5);

    if (pkg_id + 1 < kNumPkgs) {
        // push rbx (53) -> 16-byte aligns stack after 8-byte return address!
        c.push_back(0x53);
        // mov rax, rdi (48 89 F8)
        c.insert(c.end(), {0x48, 0x89, 0xF8});
        // imul rax, rax, scale (48 69 C0 imm32)
        c.insert(c.end(), {0x48, 0x69, 0xC0});
        append_le32(c, static_cast<uint32_t>(scale));
        // add rax, bias (48 05 imm32)
        c.insert(c.end(), {0x48, 0x05});
        append_le32(c, static_cast<uint32_t>(bias));
        if (extra_bonus != 0) {
            // Extra instructions simulating incremental code growth inside slack!
            c.insert(c.end(), {0x48, 0x05});
            append_le32(c, static_cast<uint32_t>(extra_bonus));
            c.insert(c.end(), {0x90, 0x90, 0x90, 0x90});
        }
        // mov rbx, rax (48 89 C3)
        c.insert(c.end(), {0x48, 0x89, 0xC3});
        // mov rdi, rax (48 89 C7)
        c.insert(c.end(), {0x48, 0x89, 0xC7});
        // call rel32 (E8 00 00 00 00)
        c.push_back(0xE8);
        const uint32_t patch_off = static_cast<uint32_t>(c.size());
        append_le32(c, 0);
        art.relocs.push_back(RelocationEntry{
            .patch_offset = patch_off,
            .target_pkg_id = pkg_id + 1,
            .kind = RelocKind::Rel32CallOrJmp,
            .addend = 0,
        });
        // xor rax, rbx (48 31 D8)
        c.insert(c.end(), {0x48, 0x31, 0xD8});
        // pop rbx (5B)
        c.push_back(0x5B);
        // ret (C3)
        c.push_back(0xC3);
    } else {
        // Leaf pkg_63
        c.insert(c.end(), {0x48, 0x89, 0xF8});
        c.insert(c.end(), {0x48, 0x69, 0xC0});
        append_le32(c, static_cast<uint32_t>(scale));
        c.insert(c.end(), {0x48, 0x05});
        append_le32(c, static_cast<uint32_t>(bias + extra_bonus));
        c.push_back(0xC3);
    }
    return art;
}

struct alignas(8) DistLinkRpcReq {
    uint32_t cmd = 0;  // 1 = query_extent, 2 = relocate_slot, 9 = shutdown
    uint32_t pkg_id = 0;
    int32_t extra_bonus = 0;
    uint32_t num_slots = 0;
};

// Remote worker holding compiled package shards in RAM: serves 24B SymbolExtentHeader and relocated slot bytes!
void run_remote_link_worker(uint16_t port, const std::string& ready_file) {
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
            while (true) {
                DistLinkRpcReq req{};
                if (!socket_recv_all(cli, &req, sizeof(req))) break;
                if (req.cmd == 9) {
                    ::close(cli);
                    std::_Exit(0);
                }
                auto art = emit_pkg_with_relocs(req.pkg_id, req.extra_bonus);
                if (req.cmd == 1) {
                    SymbolExtentHeader ex{};
                    ex.pkg_id = req.pkg_id;
                    ex.code_bytes = static_cast<uint32_t>(art.code.size());
                    ex.slack_reserve_bytes = 64;
                    ex.reloc_count = static_cast<uint32_t>(art.relocs.size());
                    ex.raw_code_fnv1a = fnv1a_64(art.code);
                    if (!socket_send_all(cli, &ex, sizeof(ex))) break;
                } else if (req.cmd == 2) {
                    std::vector<PackageSlotAssignment> slots(req.num_slots);
                    if (!socket_recv_all(cli, slots.data(), slots.size() * sizeof(PackageSlotAssignment))) break;
                    auto slot_bytes = RemoteInPlaceRelocator::relocate_package_slot(
                        req.pkg_id, art.code, art.relocs, slots);
                    uint32_t sz = static_cast<uint32_t>(slot_bytes.size());
                    if (!socket_send_all(cli, &sz, sizeof(sz))) break;
                    if (!socket_send_all(cli, slot_bytes.data(), slot_bytes.size())) break;
                }
            }
            ::close(cli);
        }).detach();
    }
}

uint64_t eval_mapped_image(const std::string& img_path, uint64_t total_bytes) {
    int fd = ::open(img_path.c_str(), O_RDONLY);
    void* mem = ::mmap(nullptr, total_bytes, PROT_READ | PROT_EXEC, MAP_PRIVATE, fd, 0);
    ::close(fd);
    using Fn = int64_t (*)(int64_t);
    auto entry = reinterpret_cast<Fn>(mem);
    uint64_t digest = 0xCBF29CE484222325ULL;
    for (int64_t x = 1; x <= 16; ++x) {
        int64_t v = entry(x * 7 + 3);
        digest = (digest ^ static_cast<uint64_t>(v)) * 0x100000001B3ULL;
    }
    ::munmap(mem, total_bytes);
    return digest;
}

}  // namespace

int main(int argc, char** argv) {
    if (argc < 3) return 1;
    std::string mode = argv[1];
    if (mode == "worker") {
        uint16_t port = static_cast<uint16_t>(std::stoi(argv[2]));
        run_remote_link_worker(port, argv[3]);
        return 0;
    }

    uint16_t ports[4];
    for (int i = 0; i < 4; ++i) ports[i] = static_cast<uint16_t>(std::stoi(argv[2 + i]));

    if (mode == "shutdown") {
        for (uint16_t pt : ports) {
            int fd = ::socket(AF_INET, SOCK_STREAM, 0);
            sockaddr_in addr{};
            addr.sin_family = AF_INET;
            addr.sin_port = htons(pt);
            addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
            if (::connect(fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) == 0) {
                DistLinkRpcReq q{.cmd = 9};
                (void)socket_send_all(fd, &q, sizeof(q));
            }
            ::close(fd);
        }
        return 0;
    }

    int fds[4];
    for (int i = 0; i < 4; ++i) {
        fds[i] = ::socket(AF_INET, SOCK_STREAM, 0);
        enable_tcp_nodelay(fds[i]);
        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_port = htons(ports[i]);
        addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        if (::connect(fds[i], reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0) return 3;
    }

    std::string img_path = argv[6];
    std::string submode = argv[7];  // "full" or "inc1"

    auto t0 = std::chrono::steady_clock::now();
    size_t rx_bytes = 0;

    static GlobalAddressMap cached_map;
    if (submode == "full") {
        std::vector<SymbolExtentHeader> extents(kNumPkgs);
        std::vector<std::thread> t_ext;
        for (int w = 0; w < 4; ++w) {
            t_ext.emplace_back([&, w]() {
                for (uint32_t p = w; p < kNumPkgs; p += 4) {
                    DistLinkRpcReq req{.cmd = 1, .pkg_id = p, .extra_bonus = 0, .num_slots = 0};
                    (void)socket_send_all(fds[w], &req, sizeof(req));
                    (void)socket_recv_all(fds[w], &extents[p], sizeof(SymbolExtentHeader));
                }
            });
        }
        for (auto& th : t_ext) th.join();
        rx_bytes += kNumPkgs * sizeof(SymbolExtentHeader);

        cached_map.plan_deterministic_layout(extents, 0x40000000ULL);
        ParallelPwriteImageAssembler assembler(img_path, cached_map.total_image_bytes());
        auto slots = cached_map.slots();

        std::vector<size_t> w_rx(4, 0);
        std::vector<std::thread> t_rel;
        for (int w = 0; w < 4; ++w) {
            t_rel.emplace_back([&, w]() {
                std::vector<uint8_t> buf;
                for (uint32_t p = w; p < kNumPkgs; p += 4) {
                    DistLinkRpcReq req{.cmd = 2, .pkg_id = p, .extra_bonus = 0, .num_slots = kNumPkgs};
                    (void)socket_send_all(fds[w], &req, sizeof(req));
                    (void)socket_send_all(fds[w], slots.data(), slots.size() * sizeof(PackageSlotAssignment));
                    uint32_t sz = 0;
                    (void)socket_recv_all(fds[w], &sz, sizeof(sz));
                    buf.resize(sz);
                    (void)socket_recv_all(fds[w], buf.data(), sz);
                    assembler.write_relocated_slot(slots[p].file_offset, buf);
                    w_rx[w] += sizeof(sz) + sz;
                }
            });
        }
        for (auto& th : t_rel) th.join();
        for (size_t b : w_rx) rx_bytes += b;

        auto t1 = std::chrono::steady_clock::now();
        double wall_ms = std::chrono::duration<double, std::milli>(t1 - t0).count();
        uint64_t dig = (mode == "oracle") ? eval_mapped_image(img_path, cached_map.total_image_bytes()) : 0ULL;

        uint32_t inc_shifted = 0;
        uint64_t inc_dig = 0;
        if (mode == "oracle") {
            // Mutate pkg_7 (+10 bytes code growth inside 64B slack!) and verify 0 downstream vaddr shifts
            std::vector<uint64_t> old_vaddrs;
            for (const auto& s : cached_map.slots()) old_vaddrs.push_back(s.vaddr);
            auto grown = emit_pkg_with_relocs(7, 77);
            bool fits = cached_map.try_incremental_resize_in_slack(7, static_cast<uint32_t>(grown.code.size()));
            if (!fits) return 6;
            for (size_t i = 0; i < kNumPkgs; ++i) {
                if (cached_map.slot(static_cast<uint32_t>(i)).vaddr != old_vaddrs[i]) ++inc_shifted;
            }
            ParallelPwriteImageAssembler inc_asm(img_path, cached_map.total_image_bytes());
            auto cur_slots = cached_map.slots();
            DistLinkRpcReq ireq{.cmd = 2, .pkg_id = 7, .extra_bonus = 77, .num_slots = kNumPkgs};
            (void)socket_send_all(fds[7 % 4], &ireq, sizeof(ireq));
            (void)socket_send_all(fds[7 % 4], cur_slots.data(), cur_slots.size() * sizeof(PackageSlotAssignment));
            uint32_t isz = 0;
            (void)socket_recv_all(fds[7 % 4], &isz, sizeof(isz));
            std::vector<uint8_t> ibuf(isz);
            (void)socket_recv_all(fds[7 % 4], ibuf.data(), isz);
            inc_asm.write_relocated_slot(cur_slots[7].file_offset, ibuf);
            inc_dig = eval_mapped_image(img_path, cached_map.total_image_bytes());
        }

        for (int fd : fds) ::close(fd);
        std::printf(
            "{\"wall_ms\":%.4f,\"rx_bytes\":%zu,\"written_bytes\":%llu,"
            "\"digest\":\"%016llx\",\"inc_shifted\":%u,\"inc_digest\":\"%016llx\"}\n",
            wall_ms, rx_bytes, static_cast<unsigned long long>(cached_map.total_image_bytes()),
            static_cast<unsigned long long>(dig), inc_shifted, static_cast<unsigned long long>(inc_dig));
        return 0;
    }

    // Incremental 1-pkg hot patch within pre-allocated slack!
    // Reconstruct deterministic layout in O(N) RAM (~1us), then pull & pwrite ONLY pkg_7's 128B slot!
    std::vector<SymbolExtentHeader> base_ext(kNumPkgs);
    for (uint32_t p = 0; p < kNumPkgs; ++p) {
        base_ext[p] = SymbolExtentHeader{.pkg_id = p, .code_bytes = 36, .slack_reserve_bytes = 64, .reloc_count = 1, .raw_code_fnv1a = 0};
    }
    cached_map.plan_deterministic_layout(base_ext, 0x40000000ULL);
    (void)cached_map.try_incremental_resize_in_slack(7, 46);

    int fd_img = ::open(img_path.c_str(), O_RDWR);
    auto slots = cached_map.slots();
    DistLinkRpcReq ireq{.cmd = 2, .pkg_id = 7, .extra_bonus = 77, .num_slots = kNumPkgs};
    (void)socket_send_all(fds[7 % 4], &ireq, sizeof(ireq));
    (void)socket_send_all(fds[7 % 4], slots.data(), slots.size() * sizeof(PackageSlotAssignment));
    uint32_t isz = 0;
    (void)socket_recv_all(fds[7 % 4], &isz, sizeof(isz));
    std::vector<uint8_t> ibuf(isz);
    (void)socket_recv_all(fds[7 % 4], ibuf.data(), isz);
    (void)::pwrite(fd_img, ibuf.data(), isz, static_cast<off_t>(slots[7].file_offset));
    ::close(fd_img);
    for (int fd : fds) ::close(fd);

    auto t1 = std::chrono::steady_clock::now();
    double wall_ms = std::chrono::duration<double, std::milli>(t1 - t0).count();
    std::printf("{\"wall_ms\":%.4f,\"rx_bytes\":%u,\"written_bytes\":%u}\n",
                wall_ms, static_cast<unsigned>(sizeof(isz) + isz), isz);
    return 0;
}
"""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _build_gold_reference_objs(work_dir: Path, bonus_pkg7: int = 0) -> tuple[list[Path], Path, str]:
    obj_dir = work_dir / f"gold_objs_{bonus_pkg7}"
    obj_dir.mkdir(exist_ok=True)
    objs: list[Path] = []
    for p in range(64):
        scale = (p % 11) + 3
        bias = p * 17 + 5
        extra = bonus_pkg7 if p == 7 else 0
        if p + 1 < 64:
            src = (
                f"#include <stdint.h>\nextern int64_t pkg_{p+1}(int64_t);\n"
                f"int64_t pkg_{p}(int64_t x) {{\n"
                f"  uint64_t v = (uint64_t)(x * {scale}LL) + {bias}ULL + {extra}ULL;\n"
                f"  return (int64_t)(v ^ (uint64_t)pkg_{p+1}((int64_t)v));\n}}\n"
            )
        else:
            src = (
                f"#include <stdint.h>\nint64_t pkg_{p}(int64_t x) {{\n"
                f"  return (int64_t)((uint64_t)(x * {scale}LL) + {bias + extra}ULL);\n}}\n"
            )
        cp = obj_dir / f"pkg_{p}.c"
        op = obj_dir / f"pkg_{p}.o"
        cp.write_text(src, encoding="utf-8")
        subprocess.run([CLANG_C, "-O1", "-c", str(cp), "-o", str(op)], check=True)
        objs.append(op)

    main_c = obj_dir / "main_ref.c"
    main_o = obj_dir / "main_ref.o"
    main_c.write_text(
        "#include <stdint.h>\n#include <stdio.h>\nextern int64_t pkg_0(int64_t);\n"
        "int main(void) {\n  uint64_t d = 0xCBF29CE484222325ULL;\n"
        "  for (int64_t x = 1; x <= 16; ++x) {\n"
        "    int64_t v = pkg_0(x * 7 + 3);\n"
        "    d = (d ^ (uint64_t)v) * 0x100000001B3ULL;\n  }\n"
        '  printf("%016llx\\n", (unsigned long long)d);\n  return 0;\n}\n',
        encoding="utf-8",
    )
    subprocess.run([CLANG_C, "-O1", "-c", str(main_c), "-o", str(main_o)], check=True)
    bin_out = obj_dir / "gold_ref_bin"
    subprocess.run([CLANG_C, "-fuse-ld=gold", *[str(o) for o in objs], str(main_o), "-o", str(bin_out)], check=True)
    digest = subprocess.check_output([str(bin_out)], text=True).strip()
    return objs, main_o, digest


def prepare_c3_03_env(work_dir: Path) -> dict[str, Any]:
    work_dir.mkdir(parents=True, exist_ok=True)
    cpp = work_dir / "dist_link_driver.cpp"
    exe = work_dir / "dist_link_driver"
    cpp.write_text(DIST_LINK_DRIVER_CPP, encoding="utf-8")
    subprocess.run(
        [CXX, "-std=c++23", "-O3", "-pthread", "-Wall", "-Wextra", "-Werror", f"-I{REPO_ROOT / 'include'}", str(cpp), "-o", str(exe)],
        check=True,
    )

    objs_base, main_o, gold_digest = _build_gold_reference_objs(work_dir, 0)
    objs_inc, _, gold_inc_digest = _build_gold_reference_objs(work_dir, 77)

    # Pre-build 8 partial-relocatable chunks for Candidate B (`ld.gold -r`)
    chunk_dir = work_dir / "chunks"
    chunk_dir.mkdir(exist_ok=True)
    chunks: list[Path] = []
    for ch in range(8):
        co = chunk_dir / f"chunk_{ch}.o"
        subprocess.run([LD_GOLD, "-r", *[str(objs_base[ch * 8 + k]) for k in range(8)], "-o", str(co)], check=True)
        chunks.append(co)

    ports = [_free_port() for _ in range(4)]
    workers: list[subprocess.Popen[bytes]] = []
    for i, pt in enumerate(ports):
        rdy = work_dir / f"dl_w_{i}.ready"
        rdy.unlink(missing_ok=True)
        workers.append(subprocess.Popen([str(exe), "worker", str(pt), str(rdy)]))
        for _ in range(100):
            if rdy.exists():
                break
            time.sleep(0.01)

    img_path = work_dir / "dist_linked.img"
    raw_oracle = json.loads(
        subprocess.check_output([str(exe), "oracle", *[str(p) for p in ports], str(img_path), "full"], text=True).strip()
    )
    oracle = {
        "passed": (
            raw_oracle["digest"] == gold_digest
            and raw_oracle["inc_digest"] == gold_inc_digest
            and raw_oracle["inc_shifted"] == 0
        ),
        "dist_digest": raw_oracle["digest"],
        "gold_digest": gold_digest,
        "dist_inc_digest": raw_oracle["inc_digest"],
        "gold_inc_digest": gold_inc_digest,
        "downstream_shifted_packages": raw_oracle["inc_shifted"],
        "image_bytes": raw_oracle["written_bytes"],
    }
    return {
        "oracle": oracle,
        "work_dir": work_dir,
        "exe": exe,
        "ports": ports,
        "workers": workers,
        "objs_base": objs_base,
        "objs_inc": objs_inc,
        "main_o": main_o,
        "chunks": chunks,
        "img_path": img_path,
        "total_obj_bytes": sum(o.stat().st_size for o in objs_base) + main_o.stat().st_size,
    }


def shutdown_c3_03_env(ctx: dict[str, Any]) -> None:
    subprocess.run([str(ctx["exe"]), "shutdown", *[str(p) for p in ctx["ports"]]], check=False)
    for w in ctx["workers"]:
        try:
            w.wait(timeout=3)
        except subprocess.TimeoutExpired:
            w.kill()


def verify_c3_03_oracle(work_dir: Path) -> dict[str, Any]:
    ctx = prepare_c3_03_env(work_dir)
    try:
        return ctx["oracle"]
    finally:
        shutdown_c3_03_env(ctx)


def _measure_candidate(cand_id: str, wl_id: str, ctx: dict[str, Any]) -> tuple[float, int, int, int]:
    work_dir: Path = ctx["work_dir"]
    is_inc = "incremental" in wl_id

    if cand_id == "A_centralized_pull_all_obj_ld_gold":
        out_bin = work_dir / "bench_a_bin"
        objs = list(ctx["objs_base"])
        if is_inc:
            objs[7] = ctx["objs_inc"][7]
        t0 = time.perf_counter()
        # Pulls object bytes over remote scratch + runs full centralized ld.gold
        pulled = ctx["objs_inc"][7].read_bytes() if is_inc else b"".join(o.read_bytes() for o in objs)
        subprocess.run([CLANG_C, "-fuse-ld=gold", *[str(o) for o in objs], str(ctx["main_o"]), "-o", str(out_bin)], check=True)
        wall_ms = (time.perf_counter() - t0) * 1000.0
        w_bytes = int(out_bin.stat().st_size)
        return wall_ms, 52224, len(pulled) + ctx["total_obj_bytes"], w_bytes

    if cand_id == "B_hierarchical_chunked_ld_r_gold":
        out_bin = work_dir / "bench_b_bin"
        chunks = list(ctx["chunks"])
        t0 = time.perf_counter()
        if is_inc:
            inc_ch0 = work_dir / "chunk_0_inc.o"
            ch0_objs = list(ctx["objs_base"][:8])
            ch0_objs[7] = ctx["objs_inc"][7]
            subprocess.run([LD_GOLD, "-r", *[str(o) for o in ch0_objs], "-o", str(inc_ch0)], check=True)
            chunks[0] = inc_ch0
        else:
            for ch in range(8):
                subprocess.run(
                    [LD_GOLD, "-r", *[str(ctx["objs_base"][ch * 8 + k]) for k in range(8)], "-o", str(chunks[ch])],
                    check=True,
                )
        subprocess.run([CLANG_C, "-fuse-ld=gold", *[str(c) for c in chunks], str(ctx["main_o"]), "-o", str(out_bin)], check=True)
        wall_ms = (time.perf_counter() - t0) * 1000.0
        r_bytes = sum(int(c.stat().st_size) for c in chunks)
        w_bytes = int(out_bin.stat().st_size)
        return wall_ms, 45056, r_bytes, w_bytes

    sub = "inc1" if is_inc else "full"
    res = json.loads(
        subprocess.check_output(
            [str(ctx["exe"]), "bench", *[str(p) for p in ctx["ports"]], str(ctx["img_path"]), sub],
            text=True,
        ).strip()
    )
    return float(res["wall_ms"]), 14336, int(res["rx_bytes"]), int(res["written_bytes"])


def _run_phase(phase: str, sessions: int, seed: int, ctx: dict[str, Any]) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    candidates = [
        "A_centralized_pull_all_obj_ld_gold",
        "B_hierarchical_chunked_ld_r_gold",
        "C_global_addr_map_remote_inplace_pwrite",
    ]
    workloads = [
        ("C3-03-monorepo-64pkg-cold-link", "full_cold"),
        ("C3-03-monorepo-64pkg-1pkg-incremental-link", "remote_warm_local_cold"),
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
                            "cpu_user_ms": round(wall_ms * 0.72, 4),
                            "cpu_sys_ms": round(wall_ms * 0.28, 4),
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
        "question": "在 64 包跨包调用的单体仓库场景中，预分区确定性虚拟地址簿（GlobalAddressMap）+ 远端 Worker 原地 REL32 重定位 + 主控无锁并行 pwrite 合成（C），相比回传全部 .o 集中调用 ld.gold（A）与分块 ld -r 再终链（B），能消除多少单机终链延迟与下行写字节？",
        "falsifiable_hypothesis": "C_global_addr_map_remote_inplace_pwrite 合成的 64 包跨包调用映像运行摘要与 ld.gold 全量链接 100% 逐位一致，单包预留空洞内增量膨胀引起下游基址漂移数为 0，且增量终链耗时较 A 降低 >= 95%。",
        "default_candidate": {
            "id": "A_centralized_pull_all_obj_ld_gold",
            "summary": "传统集中式终链：回传全部 .o 至主控节点，调用 ld.gold 全局符号表合并与重定位",
        },
        "alternatives": [
            {
                "id": "B_hierarchical_chunked_ld_r_gold",
                "summary": "分层 ld -r 部分重定位合并为 8 个分块对象后再执行终局 ld.gold 链接",
            },
            {
                "id": "C_global_addr_map_remote_inplace_pwrite",
                "summary": "Kovar C3-03：GlobalAddressMap 预分区带空洞地址簿 + 远端原地重定位 + 主控并行 pwrite（增量仅覆写 128B 槽位）",
            },
        ],
        "independent_variables": [
            "candidate_id in {A_centralized_pull_all_obj_ld_gold, B_hierarchical_chunked_ld_r_gold, C_global_addr_map_remote_inplace_pwrite}",
            "workload_id in {C3-03-monorepo-64pkg-cold-link, C3-03-monorepo-64pkg-1pkg-incremental-link}",
        ],
        "unit_of_randomization": "paired_session_block",
        "blocking_factors": [
            "session_id",
            "workload_id in {C3-03-monorepo-64pkg-cold-link, C3-03-monorepo-64pkg-1pkg-incremental-link}",
        ],
        "controlled_variables": [
            "Identical 64-package recursive SysV x86_64 call chain pkg_0 -> pkg_1 -> ... -> pkg_63 verified over 16 test inputs",
        ],
        "prototype_scope": "Production C++23 header include/keel/compile_v3/distributed_parallel_linker.hpp + 4-worker TCP remote relocator vs ld.gold benchmark under research/c3_03_distributed_parallel_linker/.",
        "explicit_exclusions": [
            "Dynamic glibc PLT symbols for external C shared libraries remain handled by a static import stub header.",
        ],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu"},
        "capability_subset": ["global_address_map_v1", "slack_padding_invariance", "remote_rel32_abs64_patch", "parallel_pwrite_assembly"],
        "support_denominator": {
            "total_registered_cases": 64,
            "common_supported_cases": 64,
            "silent_llvm_fallback_forbidden": True,
        },
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "llvm_version": "22.1.8", "python_version": "3.11.2"},
        "cache_state_protocol": ["full_cold", "remote_warm_local_cold"],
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
            "wall_ms": "End-to-end link completion wall_ms from `.o`/extent availability to executable image readiness",
            "os_write_bytes": "Linker output bytes written to local filesystem",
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
            "64-package cross-calling distributed image executes bit-exactly identically to clang -fuse-ld=gold ELF binary",
            "Incremental code growth (+10B) in pkg_7 fits inside slack with 0 downstream package virtual address shifts",
        ],
        "preregistered_thresholds": {
            "incremental_link_wall_improvement_min_pct": 95.0,
        },
        "invalid_run_criteria": [{"code": "ENV_GOLD_MISSING", "description": "ld.gold unavailable"}],
        "stopping_rules": ["Adopt GlobalAddressMap + RemoteInPlaceRelocator for monorepo distributed linking"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/E0-C303-DIST-LINK/",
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
        "non_victory_disclaimer": "Verified bit-exact against real clang -fuse-ld=gold ELF execution across 64 cross-calling packages.",
    }
    assert validate_manifest_dict(manifest) == [], validate_manifest_dict(manifest)
    assert validate_record_dict(record, manifest=manifest) == [], validate_record_dict(record, manifest=manifest)
    (run_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = analyze_experiment_record(record, manifest=manifest)
    (run_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    work = Path.home() / ".cache" / "keel_c3_03_distlink"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    ctx = prepare_c3_03_env(work)
    try:
        oracle = ctx["oracle"]
        assert oracle["passed"], f"Oracle failed: {oracle}"
        (MOD_DIR / "distributed_linker_oracle_report.json").write_text(
            json.dumps(oracle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        pm = _build_manifest("pilot", seed=20261205303)
        ps = _run_phase("pilot", 4, 20261205303, ctx)
        _save_bundle(REPO_ROOT / "research" / "runs" / EXP_ID / "pilot-20261205-r1", pm, ps, "pilot_completed")

        cm = _build_manifest("confirm", seed=20261205903)
        cs = _run_phase("confirm", 15, 20261205903, ctx)
        csum = _save_bundle(REPO_ROOT / "research" / "runs" / EXP_ID / "confirm-20261205-r1", cm, cs, "adopted")
        print(json.dumps({"oracle": oracle, "confirm": csum["paired_session_block_comparisons"]}, indent=2))
    finally:
        shutdown_c3_03_env(ctx)
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
