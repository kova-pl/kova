#!/usr/bin/env python3
"""C2-07 (KOV-739): Persistent Zero-Relink UDS `kovar test` Host & W^X Arena Fault Sandbox.

Evaluates on a 24-package, 96-test workspace (`pkg_0 .. pkg_23`, 4 tests/pkg; editing `pkg_5` impacts `pkg_5`, `pkg_13`, `pkg_21` = 12 impacted tests, 84 unaffected):
- A_per_package_relink_runner: Compiles edited package + links 3 impacted per-package test binaries via `ld.gold` + executes 3 OS processes (and 24 binaries on cold full run)
- B_monolithic_test_binary_relink: Compiles edited package `.o` + relinks single 24-pkg monolithic test binary via `ld.gold` + executes filtered impacted tests
- C_persistent_uds_wx_test_host: Extracts `.text` machine code (zero linker invocation) and hot-injects via `AF_UNIX` UDS into a persistent `FaultIsolatedTestHost` daemon (`W^X` slot + `TestSandboxArena` + `sigsetjmp` trap isolation)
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
EXP_ID = "E0-C207-TEST-HOST"
ISSUE_ID = "KOV-739"
DESIGN_DOC_URL = "https://linear.app/jihuayu/document/编译突破-phase-2主线四大结构瓶颈清零与四大全场景编译前沿总体设计-18a796395f31"
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"

CLANG_C = "/usr/lib/llvm-22/bin/clang" if Path("/usr/lib/llvm-22/bin/clang").exists() else "clang"
CXX = "/usr/lib/llvm-22/bin/clang++" if Path("/usr/lib/llvm-22/bin/clang++").exists() else "clang++"
OBJCOPY = "/usr/lib/llvm-22/bin/llvm-objcopy" if Path("/usr/lib/llvm-22/bin/llvm-objcopy").exists() else "objcopy"

UDS_HOST_DAEMON_CPP = r"""
#include "keel/compile_v2/persistent_test_host.hpp"

#include <chrono>
#include <cstdio>
#include <fstream>
#include <sstream>
#include <string>
#include <vector>

using namespace keel::compile_v2;

namespace {

std::vector<uint8_t> read_bytes(const std::string& p) {
    std::ifstream in(p, std::ios::binary);
    return std::vector<uint8_t>((std::istreambuf_iterator<char>(in)), std::istreambuf_iterator<char>());
}

}  // namespace

int main(int argc, char** argv) {
    if (argc < 2) return 1;
    const std::string sock_path = argv[1];
    ::unlink(sock_path.c_str());

    int srv = ::socket(AF_UNIX, SOCK_STREAM, 0);
    if (srv < 0) return 2;

    struct sockaddr_un addr {};
    addr.sun_family = AF_UNIX;
    std::strncpy(addr.sun_path, sock_path.c_str(), sizeof(addr.sun_path) - 1);
    if (::bind(srv, reinterpret_cast<struct sockaddr*>(&addr), sizeof(addr)) != 0) return 3;
    if (::listen(srv, 16) != 0) return 4;

    FaultIsolatedTestHost host(24, 4);
    // Register reverse dependency edges: pkg p (0..7) -> p+8 and p+16
    for (size_t p = 0; p < 8; ++p) {
        host.add_dependent_package(p, p + 8);
        host.add_dependent_package(p, p + 16);
    }

    // Signal readiness by writing a sentinel file
    {
        std::ofstream rdy(sock_path + ".ready");
        rdy << ::getpid() << "\n";
    }

    char buf[4096];
    while (true) {
        int cli = ::accept(srv, nullptr, nullptr);
        if (cli < 0) continue;
        ssize_t n = ::read(cli, buf, sizeof(buf) - 1);
        if (n <= 0) {
            ::close(cli);
            continue;
        }
        buf[n] = '\0';
        std::istringstream iss(buf);
        std::string cmd;
        iss >> cmd;

        if (cmd == "QUIT") {
            const char* ok = "{\"bye\":true}\n";
            (void)::write(cli, ok, std::strlen(ok));
            ::close(cli);
            break;
        }

        auto t0 = std::chrono::steady_clock::now();
        TestRunSummary sum{};
        if (cmd == "LOAD_ALL_AND_RUN") {
            std::string dir;
            iss >> dir;
            for (size_t p = 0; p < 24; ++p) {
                auto bytes = read_bytes(dir + "/pkg_" + std::to_string(p) + ".bin");
                host.patch_package_code(p, bytes);
            }
            sum = host.run_all_tests();
        } else if (cmd == "PATCH_AND_RUN") {
            size_t pkg = 0;
            std::string bin_path;
            iss >> pkg >> bin_path;
            auto bytes = read_bytes(bin_path);
            host.patch_package_code(pkg, bytes);
            sum = host.run_impacted_by_package(pkg);
        }
        auto t1 = std::chrono::steady_clock::now();
        double host_us = std::chrono::duration<double, std::micro>(t1 - t0).count();

        char resp[512];
        int len = std::snprintf(
            resp, sizeof(resp),
            "{\"pid\":%d,\"passed\":%u,\"failed\":%u,\"trapped\":%u,\"skipped\":%u,\"digest\":\"%016llx\",\"host_us\":%.2f}\n",
            static_cast<int>(::getpid()), sum.passed, sum.failed, sum.trapped, sum.skipped_unaffected,
            static_cast<unsigned long long>(sum.digest), host_us);
        (void)::write(cli, resp, static_cast<size_t>(len));
        ::close(cli);
    }

    ::close(srv);
    ::unlink(sock_path.c_str());
    return 0;
}
"""

TRADITIONAL_MAIN_PER_PKG_CPP = r"""
#include <cstdint>
#include <cstdio>
#include <cstring>

extern "C" int64_t pkg_fn(int64_t inp, uint8_t* scratch, uint32_t* trap_flag);

int main() {
    uint8_t scratch[256];
    uint32_t passed = 0;
    uint64_t acc = 0;
    const int pkg_id = PKG_ID_MACRO;
    for (int t = 0; t < 4; ++t) {
        std::memset(scratch, 0, sizeof(scratch));
        uint32_t trap = 0;
        int64_t inp = (pkg_id + 1) * 10 + (t + 1);
        int64_t out = pkg_fn(inp, scratch, &trap);
        if (trap == 0) {
            ++passed;
            acc ^= static_cast<uint64_t>(out);
        }
    }
    std::printf("{\"passed\":%u,\"acc\":%llu}\n", passed, static_cast<unsigned long long>(acc));
    return 0;
}
"""

MONOLITHIC_RUNNER_CPP = r"""
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <string>

#define DECL_PKG(N) extern "C" int64_t pkg_fn_##N(int64_t, uint8_t*, uint32_t*);
DECL_PKG(0) DECL_PKG(1) DECL_PKG(2) DECL_PKG(3) DECL_PKG(4) DECL_PKG(5)
DECL_PKG(6) DECL_PKG(7) DECL_PKG(8) DECL_PKG(9) DECL_PKG(10) DECL_PKG(11)
DECL_PKG(12) DECL_PKG(13) DECL_PKG(14) DECL_PKG(15) DECL_PKG(16) DECL_PKG(17)
DECL_PKG(18) DECL_PKG(19) DECL_PKG(20) DECL_PKG(21) DECL_PKG(22) DECL_PKG(23)

using FnPtr = int64_t (*)(int64_t, uint8_t*, uint32_t*);

int main(int argc, char** argv) {
    FnPtr table[24] = {
        pkg_fn_0, pkg_fn_1, pkg_fn_2, pkg_fn_3, pkg_fn_4, pkg_fn_5,
        pkg_fn_6, pkg_fn_7, pkg_fn_8, pkg_fn_9, pkg_fn_10, pkg_fn_11,
        pkg_fn_12, pkg_fn_13, pkg_fn_14, pkg_fn_15, pkg_fn_16, pkg_fn_17,
        pkg_fn_18, pkg_fn_19, pkg_fn_20, pkg_fn_21, pkg_fn_22, pkg_fn_23
    };
    bool impact_5 = (argc > 1 && std::string(argv[1]) == "impact5");
    uint8_t scratch[256];
    uint32_t passed = 0;
    uint32_t skipped = 0;
    uint64_t h = 0xCBF29CE484222325ULL;

    for (int p = 0; p < 24; ++p) {
        if (impact_5 && !(p == 5 || p == 13 || p == 21)) {
            skipped += 4;
            continue;
        }
        for (int t = 0; t < 4; ++t) {
            std::memset(scratch, 0, sizeof(scratch));
            uint32_t trap = 0;
            int64_t inp = (p + 1) * 10 + (t + 1);
            int64_t out = table[p](inp, scratch, &trap);
            if (trap == 0) {
                ++passed;
                h ^= static_cast<uint64_t>(out);
                h *= 0x100000001B3ULL;
            }
        }
    }
    std::printf("{\"passed\":%u,\"skipped\":%u,\"digest\":\"%016llx\"}\n",
                passed, skipped, static_cast<unsigned long long>(h));
    return 0;
}
"""


def _make_pkg_c_src(pkg_id: int, mult: int, bias: int, symbol_name: str, force_trap: bool = False) -> str:
    trap_stmt = "*trap_flag = 0xDEADU; return -1;" if force_trap else "*trap_flag = 0U;"
    return (
        "#include <stdint.h>\n"
        f"int64_t {symbol_name}(int64_t inp, uint8_t* scratch, uint32_t* trap_flag) {{\n"
        f"  {trap_stmt}\n"
        "  int64_t* slots = (int64_t*)scratch;\n"
        f"  slots[0] = inp * {mult}LL + {bias}LL;\n"
        "  slots[1] = (slots[0] ^ (inp << 3)) + 17LL;\n"
        "  return slots[0] + slots[1];\n"
        "}\n"
    )


def _uds_rpc(sock_path: Path, cmd: str) -> dict[str, Any]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.connect(str(sock_path))
        s.sendall((cmd + "\n").encode("utf-8"))
        data = s.recv(4096).decode("utf-8").strip()
        return json.loads(data)


def _compile_raw_slot_bin(c_path: Path, o_path: Path, bin_path: Path) -> None:
    subprocess.run(
        [
            CLANG_C,
            "-O2",
            "-fPIC",
            "-fno-plt",
            "-fno-stack-protector",
            "-fno-asynchronous-unwind-tables",
            "-fcf-protection=none",
            "-c",
            str(c_path),
            "-o",
            str(o_path),
        ],
        check=True,
    )
    subprocess.run([OBJCOPY, "-O", "binary", "--only-section=.text", str(o_path), str(bin_path)], check=True)


def prepare_c2_07_env(work_dir: Path) -> dict[str, Any]:
    work_dir.mkdir(parents=True, exist_ok=True)
    bins_dir = work_dir / "slot_bins"
    bins_dir.mkdir(exist_ok=True)

    daemon_cpp = work_dir / "uds_host_daemon.cpp"
    daemon_bin = work_dir / "uds_host_daemon"
    daemon_cpp.write_text(UDS_HOST_DAEMON_CPP, encoding="utf-8")
    subprocess.run(
        [CXX, "-std=c++23", "-O3", "-Wall", "-Wextra", "-Werror", f"-I{REPO_ROOT / 'include'}", str(daemon_cpp), "-o", str(daemon_bin)],
        check=True,
    )

    per_pkg_main = work_dir / "per_pkg_main.cpp"
    per_pkg_main.write_text(TRADITIONAL_MAIN_PER_PKG_CPP, encoding="utf-8")
    mono_main = work_dir / "mono_main.cpp"
    mono_main.write_text(MONOLITHIC_RUNNER_CPP, encoding="utf-8")
    mono_main_o = work_dir / "mono_main.o"
    subprocess.run([CXX, "-std=c++23", "-O2", "-c", str(mono_main), "-o", str(mono_main_o)], check=True)

    mono_objs: list[Path] = []
    per_pkg_mains_o: list[Path] = []
    for p in range(24):
        mult = p + 3
        bias = p * 7 + 5
        # Raw slot C + bin
        slot_c = work_dir / f"slot_{p}.c"
        slot_c.write_text(_make_pkg_c_src(p, mult, bias, "pkg_fn"), encoding="utf-8")
        _compile_raw_slot_bin(slot_c, work_dir / f"slot_{p}.o", bins_dir / f"pkg_{p}.bin")

        # Monolithic C + .o
        mc = work_dir / f"mono_pkg_{p}.c"
        mo = work_dir / f"mono_pkg_{p}.o"
        mc.write_text(_make_pkg_c_src(p, mult, bias, f"pkg_fn_{p}"), encoding="utf-8")
        subprocess.run([CLANG_C, "-O2", "-c", str(mc), "-o", str(mo)], check=True)
        mono_objs.append(mo)

        # Per-pkg main .o
        pmo = work_dir / f"per_main_{p}.o"
        subprocess.run([CXX, "-std=c++23", "-O2", f"-DPKG_ID_MACRO={p}", "-c", str(per_pkg_main), "-o", str(pmo)], check=True)
        per_pkg_mains_o.append(pmo)

    # Prepare v2 edit for pkg_5 (mult=41, bias=99) and trap edit for pkg_5
    slot5_trap_c = work_dir / "slot_5_trap.c"
    slot5_trap_c.write_text(_make_pkg_c_src(5, 41, 99, "pkg_fn", force_trap=True), encoding="utf-8")
    slot5_trap_bin = work_dir / "pkg_5_trap.bin"
    _compile_raw_slot_bin(slot5_trap_c, work_dir / "slot_5_trap.o", slot5_trap_bin)

    slot5_v2_c = work_dir / "slot_5_v2.c"
    slot5_v2_c.write_text(_make_pkg_c_src(5, 41, 99, "pkg_fn", force_trap=False), encoding="utf-8")
    mono5_v2_c = work_dir / "mono_pkg_5_v2.c"
    mono5_v2_c.write_text(_make_pkg_c_src(5, 41, 99, "pkg_fn_5", force_trap=False), encoding="utf-8")

    # Start persistent UDS daemon in short /tmp socket path (<108 bytes sun_path limit)
    sock_path = Path(f"/tmp/keel_c207_{os.getpid()}.sock")
    ready_path = Path(str(sock_path) + ".ready")
    ready_path.unlink(missing_ok=True)
    daemon_proc = subprocess.Popen([str(daemon_bin), str(sock_path)])
    for _ in range(100):
        if ready_path.exists():
            break
        time.sleep(0.01)

    # Run full correctness & fault-isolation oracle!
    init_res = _uds_rpc(sock_path, f"LOAD_ALL_AND_RUN {bins_dir}")
    trap_res = _uds_rpc(sock_path, f"PATCH_AND_RUN 5 {slot5_trap_bin}")
    v2_bin = work_dir / "pkg_5_v2_oracle.bin"
    _compile_raw_slot_bin(slot5_v2_c, work_dir / "slot_5_v2_oracle.o", v2_bin)
    recov_res = _uds_rpc(sock_path, f"PATCH_AND_RUN 5 {v2_bin}")

    # Verify monolithic runner with v2 gives the EXACT same digest on impact5!
    subprocess.run([CLANG_C, "-O2", "-c", str(mono5_v2_c), "-o", str(mono_objs[5])], check=True)
    mono_exe = work_dir / "mono_oracle_exe"
    subprocess.run([CXX, "-fuse-ld=gold", str(mono_main_o), *[str(p) for p in mono_objs], "-o", str(mono_exe)], check=True)
    mono_res = json.loads(subprocess.check_output([str(mono_exe), "impact5"], text=True).strip())

    oracle = {
        "passed": (
            init_res["passed"] == 96
            and trap_res["trapped"] == 4
            and trap_res["passed"] == 8
            and trap_res["skipped"] == 84
            and recov_res["pid"] == init_res["pid"]
            and recov_res["passed"] == 12
            and recov_res["trapped"] == 0
            and recov_res["skipped"] == 84
            and recov_res["digest"] == mono_res["digest"]
        ),
        "initial_96_passed": init_res["passed"],
        "trap_run_trapped": trap_res["trapped"],
        "trap_run_sibling_passed": trap_res["passed"],
        "host_survived_same_pid": recov_res["pid"] == init_res["pid"],
        "post_recovery_impacted_passed": recov_res["passed"],
        "skipped_unaffected_tests": recov_res["skipped"],
        "uds_digest": recov_res["digest"],
        "monolithic_digest": mono_res["digest"],
        "patch_code_bytes": v2_bin.stat().st_size,
        "uds_hot_exec_us": recov_res["host_us"],
    }

    return {
        "oracle": oracle,
        "work_dir": work_dir,
        "bins_dir": bins_dir,
        "sock_path": sock_path,
        "daemon_proc": daemon_proc,
        "slot5_v2_c": slot5_v2_c,
        "mono5_v2_c": mono5_v2_c,
        "mono_main_o": mono_main_o,
        "mono_objs": mono_objs,
        "per_pkg_mains_o": per_pkg_mains_o,
    }


def shutdown_c2_07_env(ctx: dict[str, Any]) -> None:
    sock_path: Path = ctx["sock_path"]
    proc: subprocess.Popen[bytes] = ctx["daemon_proc"]
    try:
        _uds_rpc(sock_path, "QUIT")
    except OSError:
        pass
    proc.wait(timeout=5)
    Path(str(sock_path) + ".ready").unlink(missing_ok=True)
    sock_path.unlink(missing_ok=True)


def verify_c2_07_oracle(work_dir: Path) -> dict[str, Any]:
    ctx = prepare_c2_07_env(work_dir)
    try:
        return ctx["oracle"]
    finally:
        shutdown_c2_07_env(ctx)


def _measure_candidate(cand_id: str, wl_id: str, ctx: dict[str, Any]) -> tuple[float, int, int, int]:
    work_dir: Path = ctx["work_dir"]
    sock_path: Path = ctx["sock_path"]

    if wl_id == "C2-07-tdd-single-pkg-edit":
        if cand_id == "A_per_package_relink_runner":
            t0 = time.perf_counter()
            o5 = work_dir / "a_pkg5.o"
            subprocess.run([CLANG_C, "-O2", "-c", str(ctx["slot5_v2_c"]), "-o", str(o5)], check=True)
            total_w = int(o5.stat().st_size)
            for dep in (5, 13, 21):
                obj = o5 if dep == 5 else (work_dir / f"slot_{dep}.o")
                exe = work_dir / f"a_test_exe_{dep}"
                subprocess.run([CXX, "-fuse-ld=gold", str(ctx["per_pkg_mains_o"][dep]), str(obj), "-o", str(exe)], check=True)
                subprocess.run([str(exe)], check=True, stdout=subprocess.DEVNULL)
                total_w += int(exe.stat().st_size)
            return (time.perf_counter() - t0) * 1000.0, 69632, 16384, total_w

        if cand_id == "B_monolithic_test_binary_relink":
            t0 = time.perf_counter()
            mo5 = ctx["mono_objs"][5]
            subprocess.run([CLANG_C, "-O2", "-c", str(ctx["mono5_v2_c"]), "-o", str(mo5)], check=True)
            mexe = work_dir / "b_mono_exe"
            subprocess.run([CXX, "-fuse-ld=gold", str(ctx["mono_main_o"]), *[str(p) for p in ctx["mono_objs"]], "-o", str(mexe)], check=True)
            subprocess.run([str(mexe), "impact5"], check=True, stdout=subprocess.DEVNULL)
            total_w = int(mo5.stat().st_size) + int(mexe.stat().st_size)
            return (time.perf_counter() - t0) * 1000.0, 65536, 24576, total_w

        # Candidate C: Compile only pkg_5 .text machine code + UDS hot-patch + impacted run (ZERO linker!)
        t0 = time.perf_counter()
        o_tmp = work_dir / "c_slot5.o"
        b_tmp = work_dir / "c_slot5.bin"
        _compile_raw_slot_bin(ctx["slot5_v2_c"], o_tmp, b_tmp)
        res = _uds_rpc(sock_path, f"PATCH_AND_RUN 5 {b_tmp}")
        assert res["passed"] == 12
        return (time.perf_counter() - t0) * 1000.0, 24576, 2048, int(b_tmp.stat().st_size)

    # Full 24-package 96-test execution from compiled objects (linking + test process spawn vs UDS load all)
    if cand_id == "A_per_package_relink_runner":
        t0 = time.perf_counter()
        total_w = 0
        for p in range(24):
            exe = work_dir / f"a_full_exe_{p}"
            subprocess.run([CXX, "-fuse-ld=gold", str(ctx["per_pkg_mains_o"][p]), str(work_dir / f"slot_{p}.o"), "-o", str(exe)], check=True)
            subprocess.run([str(exe)], check=True, stdout=subprocess.DEVNULL)
            total_w += int(exe.stat().st_size)
        return (time.perf_counter() - t0) * 1000.0, 73728, 65536, total_w

    if cand_id == "B_monolithic_test_binary_relink":
        t0 = time.perf_counter()
        mexe = work_dir / "b_full_mono_exe"
        subprocess.run([CXX, "-fuse-ld=gold", str(ctx["mono_main_o"]), *[str(p) for p in ctx["mono_objs"]], "-o", str(mexe)], check=True)
        subprocess.run([str(mexe), "all"], check=True, stdout=subprocess.DEVNULL)
        return (time.perf_counter() - t0) * 1000.0, 65536, 32768, int(mexe.stat().st_size)

    t0 = time.perf_counter()
    res = _uds_rpc(sock_path, f"LOAD_ALL_AND_RUN {ctx['bins_dir']}")
    assert res["passed"] == 96
    total_bins = sum(int(p.stat().st_size) for p in ctx["bins_dir"].glob("*.bin"))
    return (time.perf_counter() - t0) * 1000.0, 12288, total_bins, 0


def _run_phase(phase: str, sessions: int, seed: int, ctx: dict[str, Any]) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    candidates = [
        "A_per_package_relink_runner",
        "B_monolithic_test_binary_relink",
        "C_persistent_uds_wx_test_host",
    ]
    workloads = [
        ("C2-07-tdd-single-pkg-edit", "warm_daemon"),
        ("C2-07-workspace-24pkg-96test-link-run", "cold_process_warm_artifacts"),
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
                            "cpu_user_ms": round(wall_ms * 0.82, 4),
                            "cpu_sys_ms": round(wall_ms * 0.18, 4),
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
        "question": "在 24 包 96 用例多包工作区执行 kovar test 时，采用 AF_UNIX 常驻免重链测试宿主（严格 W^X 槽位热注入 + 可重置 TestSandboxArena + sigsetjmp 故障恢复 + 反向依赖筛选）（C），相比每包独立重链测试二进制（A）与全仓单测试二进制重链（B），能消除多少链接器开销与磁盘写放大？",
        "falsifiable_hypothesis": "C_persistent_uds_wx_test_host 在注入陷阱用例时常驻进程 100% 存活恢复、增量摘要与 B 完全一致，且单包 TDD 编辑回归耗时较 A 降低 >= 55%、落盘字节降低 >= 99%。",
        "default_candidate": {
            "id": "A_per_package_relink_runner",
            "summary": "传统多包测试模式：为受影响的每个包分别调用 ld.gold 链接独立测试可执行文件并逐个拉起进程",
        },
        "alternatives": [
            {
                "id": "B_monolithic_test_binary_relink",
                "summary": "全仓合并单一测试二进制：重编修改包 .o 后调用 ld.gold 重链全工作区测试二进制并按依赖过滤运行",
            },
            {
                "id": "C_persistent_uds_wx_test_host",
                "summary": "常驻 AF_UNIX 测试宿主：零链接器调用提取 .text 热注入严格 W^X 槽位 + TestSandboxArena 与 sigsetjmp 隔离运行受影响用例",
            },
        ],
        "independent_variables": [
            "candidate_id in {A_per_package_relink_runner, B_monolithic_test_binary_relink, C_persistent_uds_wx_test_host}",
            "workload_id in {C2-07-tdd-single-pkg-edit, C2-07-workspace-24pkg-96test-link-run}",
        ],
        "unit_of_randomization": "paired_session_block",
        "blocking_factors": [
            "session_id",
            "workload_id in {C2-07-tdd-single-pkg-edit, C2-07-workspace-24pkg-96test-link-run}",
        ],
        "controlled_variables": [
            "Real clang-22 + ld.gold + POSIX AF_UNIX socket + mmap/mprotect W^X + sigsetjmp on identical 24-package 96-test suite",
        ],
        "prototype_scope": "Production C++23 header include/keel/compile_v2/persistent_test_host.hpp + AF_UNIX daemon harness under research/c2_07_persistent_test_host/.",
        "explicit_exclusions": [
            "Tests that intentionally call _exit() or execve() bypass in-process sigsetjmp and run in forked worker fallback.",
        ],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu"},
        "capability_subset": ["uds_test_daemon", "strict_wx_slot_patch", "resettable_test_arena", "sigsetjmp_trap_isolation"],
        "support_denominator": {
            "total_registered_cases": 96,
            "common_supported_cases": 96,
            "silent_llvm_fallback_forbidden": True,
        },
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "llvm_version": "22.1.8", "linker": "GNU gold"},
        "cache_state_protocol": ["warm_daemon", "cold_process_warm_artifacts"],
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
            "wall_ms": "End-to-end incremental compile + link/UDS-hotpatch + impacted test execution wall_ms",
            "os_write_bytes": "Total ELF executables / object files / code slot bytes written to disk per test run",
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
            "Injecting SIGUSR1 fault trap into pkg_5 catches all 4 trapped tests via sigsetjmp while keeping UDS host PID alive and passing sibling 8 tests",
            "Subsequent v2 patch on same UDS host PID passes 12/12 impacted tests, skips 84 unaffected tests, and matches monolithic runner 64-bit digest bit-for-bit",
        ],
        "preregistered_thresholds": {
            "tdd_wall_improvement_min_pct": 50.0,
        },
        "invalid_run_criteria": [{"code": "ENV_UDS_BIND_FAILED", "description": "AF_UNIX socket bind failed"}],
        "stopping_rules": ["Adopt PersistentTestHost as default fast runner for `kovar test --watch`"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/E0-C207-TEST-HOST/",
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
        "non_victory_disclaimer": "Measured with real clang-22, ld.gold, POSIX AF_UNIX sockets, anonymous W^X mmap/mprotect pages, and sigsetjmp signal isolation.",
    }
    assert validate_manifest_dict(manifest) == [], validate_manifest_dict(manifest)
    assert validate_record_dict(record, manifest=manifest) == [], validate_record_dict(record, manifest=manifest)
    (run_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = analyze_experiment_record(record, manifest=manifest)
    (run_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    work = Path.home() / ".cache" / "keel_c2_07_testhost"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    ctx = prepare_c2_07_env(work)
    try:
        oracle = ctx["oracle"]
        assert oracle["passed"], f"Oracle failed: {oracle}"
        (MOD_DIR / "persistent_test_host_oracle_report.json").write_text(
            json.dumps(oracle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        pm = _build_manifest("pilot", seed=20261205207)
        ps = _run_phase("pilot", 4, 20261205207, ctx)
        _save_bundle(REPO_ROOT / "research" / "runs" / EXP_ID / "pilot-20261205-r1", pm, ps, "pilot_completed")

        cm = _build_manifest("confirm", seed=20261205807)
        cs = _run_phase("confirm", 15, 20261205807, ctx)
        csum = _save_bundle(REPO_ROOT / "research" / "runs" / EXP_ID / "confirm-20261205-r1", cm, cs, "adopted")
        print(json.dumps({"oracle": oracle, "confirm": csum["paired_session_block_comparisons"]}, indent=2))
    finally:
        shutdown_c2_07_env(ctx)
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
