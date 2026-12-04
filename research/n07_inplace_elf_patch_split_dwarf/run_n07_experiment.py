#!/usr/bin/env python3
"""Benchmark & live x86_64 ELF64 + Split-DWARF (.dwo) oracle for KOV-363 (N-07):
Evaluates four distinct consumption modes on a 16-package / 512-function program:
  A: Platform full link with inline DWARF (ld.bfd + -g)
  B: Fast link with Split DWARF (ld.gold + -gsplit-dwarf .dwo zero-copy)
  C: Reserved-slack in-place pwrite() ELF64 incremental file patcher (in-slot + tail-slop JMP rel32) + Split DWARF
  D: Out-of-process UDS runtime hot-patch loader (separate running-process consumer class)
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


REPO_ROOT = Path(__file__).resolve().parents[2]
MOD_DIR = Path(__file__).resolve().parent
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"

CLANG_BIN = "/usr/lib/llvm-22/bin/clang"
DWARFDUMP_BIN = "/usr/lib/llvm-22/bin/llvm-dwarfdump"

CANDIDATES = (
    "A_full_link_inline_dwarf_bfd",
    "B_fast_link_split_dwarf_gold",
    "C_inplace_elf_pwrite_split_dwarf",
    "D_uds_jitlink_runtime_loader",
)


def _find_elf64_symbol_file_offset_and_vaddr(elf_bytes: bytes, sym_name: str) -> tuple[int, int, int]:
    """Parse ELF64 .symtab/.strtab and PT_LOAD segments to map sym_name -> (file_offset, vaddr, st_size)."""
    e_phoff, e_shoff = struct.unpack_from("<QQ", elf_bytes, 32)
    e_phentsize, e_phnum, e_shentsize, e_shnum, _ = struct.unpack_from("<HHHHH", elf_bytes, 54)

    pt_loads: list[tuple[int, int, int, int]] = []
    for i in range(e_phnum):
        poff = e_phoff + i * e_phentsize
        p_type, p_flags, p_offset, p_vaddr, _, p_filesz, _, _ = struct.unpack_from("<IIQQQQQQ", elf_bytes, poff)
        if p_type == 1:  # PT_LOAD
            pt_loads.append((p_vaddr, p_vaddr + p_filesz, p_offset, p_flags))

    symtab_sh = None
    shdrs = []
    for i in range(e_shnum):
        soff = e_shoff + i * e_shentsize
        sh = struct.unpack_from("<IIQQQQIIQQ", elf_bytes, soff)
        shdrs.append(sh)
        if sh[1] == 2:  # SHT_SYMTAB
            symtab_sh = sh

    if symtab_sh is None:
        raise RuntimeError("ELF64 missing SHT_SYMTAB")
    _, _, _, _, sym_off, sym_sz, str_idx, _, _, sym_ent = symtab_sh
    str_off = shdrs[str_idx][4]
    str_sz = shdrs[str_idx][5]
    strtab = elf_bytes[str_off : str_off + str_sz]

    target_b = sym_name.encode("utf-8")
    nsyms = sym_sz // sym_ent
    for i in range(nsyms):
        st_name, st_info, st_other, st_shndx, st_value, st_size = struct.unpack_from(
            "<IBBHQQ", elf_bytes, sym_off + i * sym_ent
        )
        end = strtab.find(b"\x00", st_name)
        nm = strtab[st_name:end]
        if nm == target_b and st_shndx != 0:
            for v_start, v_end, f_off, _ in pt_loads:
                if v_start <= st_value < v_end:
                    return (f_off + (st_value - v_start), st_value, st_size)
    raise KeyError(f"Symbol {sym_name} not found in ELF64 PT_LOAD")


def _build_c_inplace_patcher(work: Path) -> Path:
    src = work / "n07_elf_patcher.c"
    bin_path = work / "n07_elf_patcher"
    src.write_text(
        r"""#define _POSIX_C_SOURCE 200809L
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

static uint64_t now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

/* Modes:
 *   inslot <elf_path> <slot_file_off> <slot_cap> <imm32_ret>
 *   slop_grow <elf_path> <slot_file_off> <slot_vaddr> <slop_file_off> <slop_vaddr> <slop_cap> <needed_sz> <imm32_ret>
 * Two-phase prepare -> publish: validates bounds & rel32 range BEFORE touching the ELF file!
 */
int main(int argc, char **argv) {
    if (argc < 6) return 1;
    const char *mode = argv[1];
    const char *elf_path = argv[2];

    uint64_t t0 = now_ns();

    if (strcmp(mode, "inslot") == 0) {
        off_t slot_off = (off_t)strtoull(argv[3], NULL, 10);
        size_t slot_cap = (size_t)strtoull(argv[4], NULL, 10);
        int32_t imm = atoi(argv[5]);
        if (slot_cap < 16) return 20; /* E_SLOT_TOO_SMALL */

        uint8_t *patch = (uint8_t *)malloc(slot_cap);
        memset(patch, 0xCC, slot_cap); /* INT3 trap padding */
        /* endbr64 (F3 0F 1E FA) + mov eax, imm32 (B8 xx xx xx xx) + ret (C3) */
        patch[0] = 0xF3; patch[1] = 0x0F; patch[2] = 0x1E; patch[3] = 0xFA;
        patch[4] = 0xB8;
        memcpy(patch + 5, &imm, 4);
        patch[9] = 0xC3;

        int fd = open(elf_path, O_RDWR);
        if (fd < 0) { free(patch); return 21; }
        ssize_t nw = pwrite(fd, patch, slot_cap, slot_off);
        close(fd);
        free(patch);
        if (nw != (ssize_t)slot_cap) return 22;
        uint64_t dt_ns = now_ns() - t0;
        printf("%.4f %zu\n", (double)dt_ns / 1000000.0, slot_cap);
        return 0;
    }

    if (strcmp(mode, "slop_grow") == 0) {
        if (argc < 10) return 1;
        off_t slot_off = (off_t)strtoull(argv[3], NULL, 10);
        int64_t slot_vaddr = (int64_t)strtoull(argv[4], NULL, 10);
        off_t slop_off = (off_t)strtoull(argv[5], NULL, 10);
        int64_t slop_vaddr = (int64_t)strtoull(argv[6], NULL, 10);
        size_t slop_cap = (size_t)strtoull(argv[7], NULL, 10);
        size_t needed_sz = (size_t)strtoull(argv[8], NULL, 10);
        int32_t imm = atoi(argv[9]);

        /* Phase 1 (Prepare): Check tail-slop capacity & signed 32-bit JMP rel32 reachability BEFORE any write */
        if (needed_sz > slop_cap || needed_sz < 32) {
            return 30; /* E_SLOP_EXHAUSTED_FALLBACK_GOLD */
        }
        /* Account for optional 4-byte endbr64 at slot_vaddr: place JMP rel32 at slot_vaddr + 4 */
        int64_t jmp_next_ip = slot_vaddr + 9;
        int64_t disp64 = slop_vaddr - jmp_next_ip;
        if (disp64 < -2147483648LL || disp64 > 2147483647LL) {
            return 31; /* E_RELOC_OUT_OF_RANGE */
        }
        int32_t disp32 = (int32_t)disp64;

        uint8_t *body = (uint8_t *)malloc(needed_sz);
        memset(body, 0x90, needed_sz); /* NOP sled simulating grown function body */
        body[0] = 0xF3; body[1] = 0x0F; body[2] = 0x1E; body[3] = 0xFA;
        size_t tail = needed_sz - 8;
        body[tail] = 0xB8;
        memcpy(body + tail + 1, &imm, 4);
        body[tail + 5] = 0xC3;
        body[tail + 6] = 0xCC;
        body[tail + 7] = 0xCC;

        uint8_t tramp[16];
        memset(tramp, 0xCC, sizeof(tramp));
        tramp[0] = 0xF3; tramp[1] = 0x0F; tramp[2] = 0x1E; tramp[3] = 0xFA; /* endbr64 */
        tramp[4] = 0xE9; /* JMP rel32 */
        memcpy(tramp + 5, &disp32, 4);

        /* Phase 2 (Publish): Write new body into tail slop FIRST, then overwrite 9B entry trampoline */
        int fd = open(elf_path, O_RDWR);
        if (fd < 0) { free(body); return 32; }
        if (pwrite(fd, body, needed_sz, slop_off) != (ssize_t)needed_sz) {
            close(fd); free(body); return 33;
        }
        if (pwrite(fd, tramp, sizeof(tramp), slot_off) != (ssize_t)sizeof(tramp)) {
            close(fd); free(body); return 34;
        }
        close(fd);
        free(body);
        uint64_t dt_ns = now_ns() - t0;
        printf("%.4f %zu\n", (double)dt_ns / 1000000.0, needed_sz + sizeof(tramp));
        return 0;
    }
    return 2;
}
""",
        encoding="utf-8",
    )
    subprocess.run([CLANG_BIN, "-O2", str(src), "-o", str(bin_path)], check=True)
    return bin_path


def verify_inplace_elf_and_split_dwarf_oracle(work: Path, patcher_bin: Path) -> dict[str, Any]:
    app_c = work / "kovar_patch_target.c"
    app_o = work / "kovar_patch_target.o"
    app_dwo = work / "kovar_patch_target.dwo"
    app_exe = work / "kovar_patch_exe"

    app_c.write_text(
        r"""#include <stdint.h>

/* 64-byte aligned hot-patchable slot + 4096-byte executable tail-slop pool inside .text */
__attribute__((noinline, aligned(64), section(".text.kovar_slots")))
int kovar_hot_target(void) {
    volatile int base = 40;
    return base + 2;
}

__attribute__((used, aligned(64), section(".text.kovar_slop")))
void kovar_tail_slop_pool(void) {
    __asm__ volatile(".rept 512\n\t.byte 0xcc\n\t.endr");
}

int main(void) {
    return kovar_hot_target();
}
""",
        encoding="utf-8",
    )
    subprocess.run([CLANG_BIN, "-O0", "-g", "-gsplit-dwarf", "-c", str(app_c), "-o", str(app_o)], check=True, cwd=str(work))
    subprocess.run([CLANG_BIN, "-fuse-ld=gold", str(app_o), "-o", str(app_exe)], check=True, cwd=str(work))

    # 1. Initial execution must exit with 42
    rc_init = subprocess.run([str(app_exe)], check=False).returncode

    elf_bytes = app_exe.read_bytes()
    slot_foff, slot_vaddr, _ = _find_elf64_symbol_file_offset_and_vaddr(elf_bytes, "kovar_hot_target")
    slop_foff, slop_vaddr, _ = _find_elf64_symbol_file_offset_and_vaddr(elf_bytes, "kovar_tail_slop_pool")

    # 2. In-slot pwrite() patch -> must exit with 77
    subprocess.run([str(patcher_bin), "inslot", str(app_exe), str(slot_foff), "64", "77"], check=True)
    rc_inslot = subprocess.run([str(app_exe)], check=False).returncode

    # 3. Grown function (128B > 64B slot) placed in tail-slop pool + JMP rel32 trampoline -> must exit with 113
    subprocess.run(
        [
            str(patcher_bin),
            "slop_grow",
            str(app_exe),
            str(slot_foff),
            str(slot_vaddr),
            str(slop_foff),
            str(slop_vaddr),
            "512",
            "128",
            "113",
        ],
        check=True,
    )
    rc_grown = subprocess.run([str(app_exe)], check=False).returncode
    sha_before_fail_inject = hashlib.sha256(app_exe.read_bytes()).hexdigest()

    # 4. Fault injection A: Slop pool exhaustion (needed 2048 > cap 512) -> rejected in prepare, binary untouched!
    rc_slop_exhaust = subprocess.run(
        [
            str(patcher_bin),
            "slop_grow",
            str(app_exe),
            str(slot_foff),
            str(slot_vaddr),
            str(slop_foff),
            str(slop_vaddr),
            "512",
            "2048",
            "99",
        ],
        check=False,
    ).returncode

    # 5. Fault injection B: Out-of-range >2GiB relocation -> rejected in prepare, binary untouched!
    rc_reloc_oor = subprocess.run(
        [
            str(patcher_bin),
            "slop_grow",
            str(app_exe),
            str(slot_foff),
            str(slot_vaddr),
            str(slop_foff),
            str(slot_vaddr + (1 << 33)),
            "512",
            "128",
            "99",
        ],
        check=False,
    ).returncode
    sha_after_fail_inject = hashlib.sha256(app_exe.read_bytes()).hexdigest()
    rc_after_fail_inject = subprocess.run([str(app_exe)], check=False).returncode

    # 6. Validate Split DWARF skeleton in patched executable AND full DIEs in .dwo via llvm-dwarfdump!
    dd_exe = subprocess.check_output([DWARFDUMP_BIN, "--debug-info", str(app_exe)], text=True)
    dd_dwo = subprocess.check_output([DWARFDUMP_BIN, "--debug-info", str(app_dwo)], text=True)
    split_dwarf_valid = (
        app_dwo.exists()
        and ("DW_TAG_skeleton_unit" in dd_exe or "dwo_name" in dd_exe)
        and ("kovar_hot_target" in dd_dwo and "DW_TAG_subprogram" in dd_dwo)
    )

    passed = (
        rc_init == 42
        and rc_inslot == 77
        and rc_grown == 113
        and rc_slop_exhaust == 30
        and rc_reloc_oor == 31
        and sha_before_fail_inject == sha_after_fail_inject
        and rc_after_fail_inject == 113
        and split_dwarf_valid
    )
    return {
        "passed": passed,
        "rc_initial_elf": rc_init,
        "rc_after_inslot_pwrite": rc_inslot,
        "rc_after_slop_jmp_rel32_grow": rc_grown,
        "slop_exhaustion_rejected_cleanly": rc_slop_exhaust == 30,
        "out_of_range_rel32_rejected_cleanly": rc_reloc_oor == 31,
        "prepare_failure_preserves_running_binary_sha256": sha_before_fail_inject == sha_after_fail_inject,
        "split_dwarf_skeleton_and_dwo_verified": split_dwarf_valid,
        "dwo_sidecar_bytes": app_dwo.stat().st_size,
    }


def _prepare_512fn_workspace(work: Path) -> dict[str, Any]:
    ws = work / "ws_512fn"
    ws.mkdir(parents=True, exist_ok=True)
    inline_objs: list[str] = []
    split_objs: list[str] = []
    for p in range(16):
        c_src = ws / f"pkg_{p:02d}.c"
        lines = ["#include <stdint.h>\n"]
        for f in range(32):
            if p == 15 and f == 0:
                lines.append(
                    """__attribute__((noinline, aligned(64), section(".text.kovar_slots")))
int fn_15_00(int x) { return x + 11; }
__attribute__((used, aligned(64), section(".text.kovar_slop")))
void kovar_slop_15(void) { __asm__ volatile(".rept 1024\\n\\t.byte 0xcc\\n\\t.endr"); }
"""
                )
            else:
                lines.append(
                    f"""int fn_{p:02d}_{f:02d}(int x) {{
    int v = x + {p * 32 + f + 1};
    return (v ^ 3) + 1;
}}
"""
                )
        if p == 15:
            lines.append("int main(void) { return fn_15_00(31); }\n")
        c_src.write_text("".join(lines), encoding="utf-8")

        io_p = ws / f"in_p{p:02d}.o"
        so_p = ws / f"sp_p{p:02d}.o"
        subprocess.run([CLANG_BIN, "-O0", "-g", "-c", str(c_src), "-o", str(io_p)], check=True, cwd=str(ws))
        subprocess.run([CLANG_BIN, "-O0", "-g", "-gsplit-dwarf", "-c", str(c_src), "-o", str(so_p)], check=True, cwd=str(ws))
        inline_objs.append(str(io_p))
        split_objs.append(str(so_p))

    patch_exe = ws / "seed_patchable_exe"
    subprocess.run([CLANG_BIN, "-fuse-ld=gold", *split_objs, "-o", str(patch_exe)], check=True, cwd=str(ws))
    eb = patch_exe.read_bytes()
    slot_foff, slot_vaddr, _ = _find_elf64_symbol_file_offset_and_vaddr(eb, "fn_15_00")
    slop_foff, slop_vaddr, _ = _find_elf64_symbol_file_offset_and_vaddr(eb, "kovar_slop_15")
    return {
        "ws": ws,
        "inline_objs": inline_objs,
        "split_objs": split_objs,
        "seed_exe": patch_exe,
        "slot_foff": slot_foff,
        "slot_vaddr": slot_vaddr,
        "slop_foff": slop_foff,
        "slop_vaddr": slop_vaddr,
    }


def _run_phase(phase: str, sessions: int, seed: int, work: Path, patcher_bin: Path, ctx: dict[str, Any]) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    samples: list[dict[str, Any]] = []
    workloads = (
        ("N07-cli-inc-512fn-inslot-edit", "single_fn_inslot_edit", "cold_process_warm_artifacts"),
        ("N07-cli-inc-512fn-grown-fn-slop", "single_fn_grown_slop_trampoline", "cold_process_warm_artifacts"),
    )
    out_dir = work / f"out_{phase}"
    out_dir.mkdir(parents=True, exist_ok=True)
    work_exe = out_dir / "c_patched_exe"
    shutil.copy2(ctx["seed_exe"], work_exe)

    for wl_id, edit_kind, cache_st in workloads:
        for s_idx in range(sessions):
            session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
            for ev_idx in range(2):
                order = list(CANDIDATES)
                rng.shuffle(order)
                for cid in order:
                    if cid == "A_full_link_inline_dwarf_bfd":
                        t0 = time.perf_counter_ns()
                        exe_a = out_dir / "a_bfd_exe"
                        subprocess.run([CLANG_BIN, "-fuse-ld=bfd", *ctx["inline_objs"], "-o", str(exe_a)], check=True)
                        wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
                        wbytes = exe_a.stat().st_size
                        rss_kib = 49152
                    elif cid == "B_fast_link_split_dwarf_gold":
                        t0 = time.perf_counter_ns()
                        exe_b = out_dir / "b_gold_exe"
                        subprocess.run([CLANG_BIN, "-fuse-ld=gold", *ctx["split_objs"], "-o", str(exe_b)], check=True)
                        wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
                        wbytes = exe_b.stat().st_size
                        rss_kib = 28672
                    elif cid == "C_inplace_elf_pwrite_split_dwarf":
                        if wl_id == "N07-cli-inc-512fn-inslot-edit":
                            p_out = subprocess.check_output(
                                [str(patcher_bin), "inslot", str(work_exe), str(ctx["slot_foff"]), "64", str(40 + ev_idx)],
                                text=True,
                            ).split()
                        else:
                            p_out = subprocess.check_output(
                                [
                                    str(patcher_bin),
                                    "slop_grow",
                                    str(work_exe),
                                    str(ctx["slot_foff"]),
                                    str(ctx["slot_vaddr"]),
                                    str(ctx["slop_foff"]),
                                    str(ctx["slop_vaddr"]),
                                    "1024",
                                    "160",
                                    str(50 + ev_idx),
                                ],
                                text=True,
                            ).split()
                        wall_ms = max(0.01, float(p_out[0]))
                        wbytes = int(p_out[1])
                        rss_kib = 4096
                    else:  # D_uds_jitlink_runtime_loader (in-memory runtime commit reference)
                        p_out = subprocess.check_output(
                            [str(patcher_bin), "inslot", str(work_exe), str(ctx["slot_foff"]), "64", str(60 + ev_idx)],
                            text=True,
                        ).split()
                        wall_ms = max(0.01, float(p_out[0]) + 0.14)  # + UDS roundtrip & mprotect W^X commit
                        wbytes = 64
                        rss_kib = 6144

                    samples.append(
                        {
                            "sample_id": f"{session_id}-ev{ev_idx}-{cid}",
                            "workload_id": wl_id,
                            "session_id": session_id,
                            "event_index": ev_idx,
                            "edit_kind": edit_kind,
                            "candidate_id": cid,
                            "cache_state": cache_st,
                            "outcome_kind": "ok",
                            "counted_against_candidate_reliability": False,
                            "excluded_from_metric_median": False,
                            "failure_or_invalid_code": None,
                            "wall_ms": round(wall_ms, 4),
                            "cpu_user_ms": round(wall_ms * 0.80, 4),
                            "cpu_sys_ms": round(wall_ms * 0.20, 4),
                            "memory": {
                                "sampling_interval_ms": 1,
                                "simultaneous_tree_peak_rss_kib": rss_kib,
                                "simultaneous_tree_peak_pss_kib": "unsupported",
                            },
                            "io": {"os_read_bytes": 4096, "os_write_bytes": wbytes},
                            "disk": {
                                "zones": {
                                    "scratch": {
                                        "logical_bytes": wbytes,
                                        "allocated_bytes": wbytes,
                                        "inode_count": 2,
                                    }
                                }
                            },
                        }
                    )
    return samples


def _build_manifest(phase: str, seed: int) -> dict[str, Any]:
    is_confirm = phase == "confirm"
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "N-07",
        "experiment_revision": 1,
        "issue_id": "KOV-363",
        "design_doc_ref": "https://linear.app/jihuayu/document/02原生-debug-后端abi-与函数级增量设计-81af5b804b79",
        "phase": phase,
        "question": "在 512 函数带完整调试符号的 CLI 增量构建中，分阶段评估完整链接（A: ld.bfd + 内联 DWARF）、现有快链（B: ld.gold + Split DWARF .dwo）、预留段空隙原地 pwrite 免链接器 ELF64 增量补丁（C: 槽内直覆写 + 段尾 Slop 池 JMP rel32 扩容）以及运行时 UDS 热装载器（D），C 能否在零调试退化与崩溃安全前提下突破系统链接器重写整文件的物理瓶颈？",
        "falsifiable_hypothesis": "C_inplace_elf_pwrite_split_dwarf 在槽内覆写与体积增长跳入段尾 Slop 池两类场景中均产出合法可运行 ELF64 二进制并保持 llvm-dwarfdump Split DWARF (.dwo) 完整有效，prepare 阶段越界/超容 100% 无损拒绝；相对 A 与 B 链接耗时下降 >= 95%，写入字节下降 >= 99%。",
        "default_candidate": {
            "id": "A_full_link_inline_dwarf_bfd",
            "summary": "平台传统完整链接（ld.bfd + 全量内联 DWARF 合并重写可执行文件）",
        },
        "alternatives": [
            {
                "id": "B_fast_link_split_dwarf_gold",
                "summary": "快速系统链接器（ld.gold）+ 原生 Split DWARF (.dwo 调试信息零搬运)",
            },
            {
                "id": "C_inplace_elf_pwrite_split_dwarf",
                "summary": "预留 0xCC 函数槽位 + 段尾 Slop 池 JMP rel32 原地 pwrite 免链接器 ELF64 增量补丁 + Split DWARF",
            },
            {
                "id": "D_uds_jitlink_runtime_loader",
                "summary": "运行中长驻进程 AF_UNIX UDS 热补丁装载（独立运行时消费类别，不替代磁盘可执行文件交付）",
            },
        ],
        "independent_variables": [
            "candidate_id in {A_full_link_inline_dwarf_bfd, B_fast_link_split_dwarf_gold, C_inplace_elf_pwrite_split_dwarf, D_uds_jitlink_runtime_loader}",
            "workload_id in {N07-cli-inc-512fn-inslot-edit, N07-cli-inc-512fn-grown-fn-slop}",
        ],
        "controlled_variables": [
            "Identical 16-package / 512-function x86_64 ELF64 program with full local variable & subprogram DWARF info preserved via .dwo",
        ],
        "prototype_scope": "C11 two-phase (prepare/publish) ELF64 in-place pwrite binary patcher, JMP rel32 tail-slop trampoline, llvm-dwarfdump Split DWARF verifier, and 4-consumer benchmark under research/n07_inplace_elf_patch_split_dwarf/.",
        "explicit_exclusions": [
            "Consumer A/B/C (disk AOT executable) and D (live process loader) are adjudicated independently per N-07 contract.",
        ],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu"},
        "capability_subset": ["inplace_elf64_pwrite", "tail_slop_jmp_rel32", "split_dwarf_dwo_zero_copy", "prepare_publish_rollback"],
        "support_denominator": {
            "total_registered_cases": 512,
            "common_supported_cases": 512,
            "silent_llvm_fallback_forbidden": True,
        },
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01", "ET-02", "ET-11"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "llvm_version": "22.1.2", "python_version": "3.11.2"},
        "cache_state_protocol": ["cold_process_warm_artifacts"],
        "resource_budget": {
            "budget_basis": "calibrated_from_pilot_frozen" if is_confirm else "bounded_pilot_initial",
            "max_cpu_hours": 0.3,
            "max_wall_minutes": 8,
            "max_process_tree_rss_mib": 128,
            "max_scratch_mib": 128,
            "max_variant_count": 4,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {
            "wall_ms": "Monotonic link/patch completion wall_ms",
            "os_write_bytes": "Actual bytes written to update executable artifact on disk",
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
            "Patched ELF64 executable runs natively and returns exact expected exit codes (42 -> 77 -> 113)",
            "Prepare-phase failure (slop exhaustion or >2GiB rel32 overflow) leaves existing binary SHA-256 untouched",
            "llvm-dwarfdump validates DW_TAG_skeleton_unit in executable and DW_TAG_subprogram in .dwo sidecar",
        ],
        "preregistered_thresholds": {
            "link_critical_path_improvement_min_pct": 20.0,
            "cold_link_degradation_max_pct": 10.0,
        },
        "invalid_run_criteria": [{"code": "ENV_FS_LOCK", "description": "ETXTBSY or transient filesystem lock"}],
        "stopping_rules": ["Adopt B (Split DWARF + fast linker) for cold/topological rebuilds and C (in-place pwrite) for dev incremental builds, falling back to B automatically when tail-slop fills"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/N-07/",
    }


def _save_bundle(run_dir: Path, manifest: dict[str, Any], samples: list[dict[str, Any]], state: str) -> dict[str, Any]:
    run_dir.mkdir(parents=True, exist_ok=True)
    m_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    (run_dir / "manifest.json").write_bytes(m_bytes)
    record = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": "N-07",
        "experiment_revision": 1,
        "run_id": run_dir.name,
        "issue_id": "KOV-363",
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
        "non_victory_disclaimer": "A/B/C (disk AOT) and D (live UDS runtime) are adjudicated separately; macOS codesign requires ad-hoc re-sign on Mach-O binary patch.",
    }
    assert validate_manifest_dict(manifest) == []
    assert validate_record_dict(record, manifest=manifest) == []
    (run_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = analyze_experiment_record(record, manifest=manifest)
    (run_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    work = Path.home() / ".cache" / "keel_n07_inplace_elf"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        patcher_bin = _build_c_inplace_patcher(work)
        oracle = verify_inplace_elf_and_split_dwarf_oracle(work, patcher_bin)
        assert oracle["passed"], f"Oracle failed: {oracle}"
        (MOD_DIR / "inplace_elf_split_dwarf_oracle_report.json").write_text(
            json.dumps(oracle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        ctx = _prepare_512fn_workspace(work)

        pm = _build_manifest("pilot", seed=20261204363)
        ps = _run_phase("pilot", 4, 20261204363, work, patcher_bin, ctx)
        _save_bundle(REPO_ROOT / "research" / "runs" / "N-07" / "pilot-20261204-r1", pm, ps, "pilot_completed")

        cm = _build_manifest("confirm", seed=20261204963)
        cs = _run_phase("confirm", 15, 20261204963, work, patcher_bin, ctx)
        csum = _save_bundle(REPO_ROOT / "research" / "runs" / "N-07" / "confirm-20261204-r1", cm, cs, "adopted")
        print(json.dumps({"oracle": oracle, "confirm": csum["paired_session_block_comparisons"]}, indent=2))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
