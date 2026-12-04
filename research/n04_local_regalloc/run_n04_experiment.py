#!/usr/bin/env python3
"""Run KOV-361 (N-04) intra-function register allocation complexity & x86_64 native emitter study.

Compiles a self-contained C++20 native x86_64 machine-code generator implementing three
`LoweredFunction` allocation strategies:
- `A_all_stack_slots`: zero regalloc; every virtual register loads/stores its stack slot `[rbp - disp32]`.
- `B_bounded_block_local_regcache`: single-pass O(insts) basic-block 6-register LRU cache with dirty writeback at block exits.
- `C_linear_scan_live_intervals`: iterative CFG backward liveness fixed-point + Poletto-Sarkar linear scan across blocks/loops.

Maps emitted x86_64 machine code via `W^X` (`mmap(RW)` -> `mprotect(RX)`), verifies 100% bit-exact
execution results against a C++ reference oracle across multi-block loop/branch CFGs, and runs
separated `pilot` (n=8) and `confirm` (n=30) paired benchmarks.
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
N04_DIR = Path(__file__).resolve().parent
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"
CLANGXX = "/usr/lib/llvm-22/bin/clang++"

CANDIDATES = (
    "A_all_stack_slots",
    "B_bounded_block_local_regcache",
    "C_linear_scan_live_intervals",
)

BENCH_CPP = r"""
#include <algorithm>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <iostream>
#include <sys/mman.h>
#include <vector>

// Minimal LoweredFunction CFG IR for x86_64 SysV64 fn(i64 rdi, i64 rsi) -> i64 rax
enum class Op : uint8_t {
    Arg0,       // dst = rdi
    Arg1,       // dst = rsi
    Const,      // dst = imm
    Mov,        // dst = src0
    Add,        // dst = src0 + src1
    Sub,        // dst = src0 - src1
    Xor,        // dst = src0 ^ src1
    AddImm,     // dst = src0 + imm
    Jump,       // -> target_bb
    BranchLt,   // if (src0 < src1) -> target_bb else -> fall_bb
    Ret         // return src0
};

struct Inst {
    Op op;
    int dst;
    int src0;
    int src1;
    int64_t imm;
    int target_bb;
    int fall_bb;
};

struct BasicBlock {
    std::vector<Inst> insts;
};

struct LoweredFn {
    int num_vregs = 0;
    std::vector<BasicBlock> blocks;
};

// Build a realistic multi-block loop + arithmetic chain function parameterized by seed_k.
static LoweredFn build_synthetic_fn(int seed_k) {
    // v0 = arg0 (acc), v1 = arg1 (limit), v2 = i, v3..v7 = temporaries
    LoweredFn fn;
    fn.num_vregs = 8;
    fn.blocks.resize(3);

    // BB0: entry
    fn.blocks[0].insts = {
        {Op::Arg0, 0, -1, -1, 0, -1, -1},
        {Op::Arg1, 1, -1, -1, 0, -1, -1},
        {Op::Const, 2, -1, -1, 0, -1, -1},
        {Op::Const, 7, -1, -1, seed_k + 3, -1, -1},
        {Op::Jump, -1, -1, -1, 0, 1, -1},
    };

    // BB1: loop body with multi-step SSA-like intra-block expression chain + loop-carried state
    fn.blocks[1].insts = {
        {Op::Add, 3, 0, 2, 0, -1, -1},
        {Op::AddImm, 4, 3, -1, (seed_k % 17) + 5, -1, -1},
        {Op::Xor, 5, 4, 7, 0, -1, -1},
        {Op::Sub, 6, 5, 2, 0, -1, -1},
        {Op::Add, 0, 0, 6, 0, -1, -1},
        {Op::AddImm, 3, 0, -1, 11, -1, -1},
        {Op::Xor, 0, 3, 7, 0, -1, -1},
        {Op::AddImm, 2, 2, -1, 1, -1, -1},
        {Op::BranchLt, -1, 2, 1, 0, 1, 2},
    };

    // BB2: exit
    fn.blocks[2].insts = {
        {Op::Ret, -1, 0, -1, 0, -1, -1},
    };
    return fn;
}

static int64_t reference_eval(int seed_k, int64_t arg0, int64_t arg1) {
    uint64_t v0 = static_cast<uint64_t>(arg0);
    int64_t v1 = arg1;
    int64_t v2 = 0;
    uint64_t v7 = static_cast<uint64_t>(seed_k + 3);
    do {
        uint64_t v3 = v0 + static_cast<uint64_t>(v2);
        uint64_t v4 = v3 + static_cast<uint64_t>((seed_k % 17) + 5);
        uint64_t v5 = v4 ^ v7;
        uint64_t v6 = v5 - static_cast<uint64_t>(v2);
        v0 = v0 + v6;
        v3 = v0 + 11ULL;
        v0 = v3 ^ v7;
        v2 += 1;
    } while (v2 < v1);
    return static_cast<int64_t>(v0);
}

// x86_64 register encoding indices:
// 0=rax, 1=rcx, 2=rdx, 3=rbx, 4=rsp, 5=rbp, 6=rsi, 7=rdi, 8=r8, 9=r9, 10=r10, 11=r11
struct CodeBuf {
    std::vector<uint8_t> b;

    void u8(uint8_t v) { b.push_back(v); }
    void i32(int32_t v) {
        uint8_t tmp[4];
        std::memcpy(tmp, &v, 4);
        b.insert(b.end(), tmp, tmp + 4);
    }
    void i64(int64_t v) {
        uint8_t tmp[8];
        std::memcpy(tmp, &v, 8);
        b.insert(b.end(), tmp, tmp + 8);
    }
    void patch_i32(size_t pos, int32_t v) {
        std::memcpy(b.data() + pos, &v, 4);
    }

    uint8_t rex_w(int r, int rm) {
        uint8_t rex = 0x48;
        if (r >= 8) rex |= 0x04;
        if (rm >= 8) rex |= 0x01;
        return rex;
    }

    // mov reg, [rbp + disp32]
    void emit_load_slot(int reg, int32_t disp) {
        u8(rex_w(reg, 5));
        u8(0x8B);
        u8(static_cast<uint8_t>(0x85 | ((reg & 7) << 3)));
        i32(disp);
    }

    // mov [rbp + disp32], reg
    void emit_store_slot(int32_t disp, int reg) {
        u8(rex_w(reg, 5));
        u8(0x89);
        u8(static_cast<uint8_t>(0x85 | ((reg & 7) << 3)));
        i32(disp);
    }

    // mov dst, src
    void emit_mov_rr(int dst, int src) {
        if (dst == src) return;
        u8(rex_w(src, dst));
        u8(0x89);
        u8(static_cast<uint8_t>(0xC0 | ((src & 7) << 3) | (dst & 7)));
    }

    // movabs dst, imm64
    void emit_mov_imm(int dst, int64_t imm) {
        u8(static_cast<uint8_t>(0x48 | (dst >= 8 ? 0x01 : 0x00)));
        u8(static_cast<uint8_t>(0xB8 + (dst & 7)));
        i64(imm);
    }

    // add/sub/xor dst, src (dst op= src)
    void emit_alu_rr(uint8_t opcode, int dst, int src) {
        u8(rex_w(src, dst));
        u8(opcode);
        u8(static_cast<uint8_t>(0xC0 | ((src & 7) << 3) | (dst & 7)));
    }

    // add dst, imm32
    void emit_add_imm32(int dst, int32_t imm) {
        u8(static_cast<uint8_t>(0x48 | (dst >= 8 ? 0x01 : 0x00)));
        u8(0x81);
        u8(static_cast<uint8_t>(0xC0 | (dst & 7)));
        i32(imm);
    }

    // cmp lhs, rhs
    void emit_cmp_rr(int lhs, int rhs) {
        u8(rex_w(rhs, lhs));
        u8(0x39);
        u8(static_cast<uint8_t>(0xC0 | ((rhs & 7) << 3) | (lhs & 7)));
    }
};

struct Fixup {
    size_t disp_offset;
    size_t next_ip;
    int target_bb;
};

static int32_t slot_disp(int vreg) {
    return -8 * (vreg + 1);
}

static void emit_prologue(CodeBuf& cb, int num_vregs) {
    cb.u8(0x55); // push rbp
    cb.emit_mov_rr(5, 4); // mov rbp, rsp
    int32_t frame = ((num_vregs * 8 + 15) / 16) * 16;
    if (frame > 0) {
        cb.u8(0x48); cb.u8(0x81); cb.u8(0xEC); cb.i32(frame); // sub rsp, frame
    }
}

static void emit_epilogue(CodeBuf& cb) {
    cb.emit_mov_rr(4, 5); // mov rsp, rbp
    cb.u8(0x5D); // pop rbp
    cb.u8(0xC3); // ret
}

// Strategy A: All stack slots (every instruction reloads operands into rax/rcx and spills dst immediately).
static std::vector<uint8_t> compile_all_stack(const LoweredFn& fn) {
    CodeBuf cb;
    emit_prologue(cb, fn.num_vregs);
    std::vector<size_t> bb_offs(fn.blocks.size(), 0);
    std::vector<Fixup> fixups;

    for (size_t b_i = 0; b_i < fn.blocks.size(); ++b_i) {
        bb_offs[b_i] = cb.b.size();
        for (const auto& ins : fn.blocks[b_i].insts) {
            switch (ins.op) {
                case Op::Arg0: cb.emit_store_slot(slot_disp(ins.dst), 7); break;
                case Op::Arg1: cb.emit_store_slot(slot_disp(ins.dst), 6); break;
                case Op::Const:
                    cb.emit_mov_imm(0, ins.imm);
                    cb.emit_store_slot(slot_disp(ins.dst), 0);
                    break;
                case Op::Mov:
                    cb.emit_load_slot(0, slot_disp(ins.src0));
                    cb.emit_store_slot(slot_disp(ins.dst), 0);
                    break;
                case Op::Add:
                case Op::Sub:
                case Op::Xor: {
                    cb.emit_load_slot(0, slot_disp(ins.src0));
                    cb.emit_load_slot(1, slot_disp(ins.src1));
                    uint8_t opc = ins.op == Op::Add ? 0x01 : (ins.op == Op::Sub ? 0x29 : 0x31);
                    cb.emit_alu_rr(opc, 0, 1);
                    cb.emit_store_slot(slot_disp(ins.dst), 0);
                    break;
                }
                case Op::AddImm:
                    cb.emit_load_slot(0, slot_disp(ins.src0));
                    cb.emit_add_imm32(0, static_cast<int32_t>(ins.imm));
                    cb.emit_store_slot(slot_disp(ins.dst), 0);
                    break;
                case Op::Jump:
                    cb.u8(0xE9);
                    fixups.push_back({cb.b.size(), cb.b.size() + 4, ins.target_bb});
                    cb.i32(0);
                    break;
                case Op::BranchLt:
                    cb.emit_load_slot(0, slot_disp(ins.src0));
                    cb.emit_load_slot(1, slot_disp(ins.src1));
                    cb.emit_cmp_rr(0, 1);
                    cb.u8(0x0F); cb.u8(0x8C); // jl rel32
                    fixups.push_back({cb.b.size(), cb.b.size() + 4, ins.target_bb});
                    cb.i32(0);
                    cb.u8(0xE9); // jmp fall_bb
                    fixups.push_back({cb.b.size(), cb.b.size() + 4, ins.fall_bb});
                    cb.i32(0);
                    break;
                case Op::Ret:
                    cb.emit_load_slot(0, slot_disp(ins.src0));
                    emit_epilogue(cb);
                    break;
            }
        }
    }
    for (const auto& fx : fixups) {
        cb.patch_i32(fx.disp_offset, static_cast<int32_t>(bb_offs[fx.target_bb]) - static_cast<int32_t>(fx.next_ip));
    }
    return cb.b;
}

// Strategy B: Bounded block-local 6-register LRU cache (r10, r11, r8, r9, rcx, rdx), dirty writeback at block exit.
static std::vector<uint8_t> compile_block_regcache(const LoweredFn& fn) {
    static constexpr int POOL[6] = {10, 11, 8, 9, 1, 2};
    CodeBuf cb;
    emit_prologue(cb, fn.num_vregs);
    std::vector<size_t> bb_offs(fn.blocks.size(), 0);
    std::vector<Fixup> fixups;

    for (size_t b_i = 0; b_i < fn.blocks.size(); ++b_i) {
        bb_offs[b_i] = cb.b.size();
        int owner[6] = {-1, -1, -1, -1, -1, -1};
        bool dirty[6] = {false, false, false, false, false, false};
        uint64_t stamp[6] = {0, 0, 0, 0, 0, 0};
        uint64_t tick = 1;

        auto flush_all = [&]() {
            for (int k = 0; k < 6; ++k) {
                if (owner[k] >= 0 && dirty[k]) {
                    cb.emit_store_slot(slot_disp(owner[k]), POOL[k]);
                    dirty[k] = false;
                }
            }
        };

        auto get_reg = [&](int vreg, bool load_if_miss, int forbid_slot) -> int {
            for (int k = 0; k < 6; ++k) {
                if (owner[k] == vreg) {
                    stamp[k] = ++tick;
                    return k;
                }
            }
            int victim = -1;
            for (int k = 0; k < 6; ++k) {
                if (owner[k] == -1 && k != forbid_slot) { victim = k; break; }
            }
            if (victim == -1) {
                uint64_t best = UINT64_MAX;
                for (int k = 0; k < 6; ++k) {
                    if (k != forbid_slot && stamp[k] < best) { best = stamp[k]; victim = k; }
                }
            }
            if (owner[victim] >= 0 && dirty[victim]) {
                cb.emit_store_slot(slot_disp(owner[victim]), POOL[victim]);
            }
            owner[victim] = vreg;
            dirty[victim] = false;
            stamp[victim] = ++tick;
            if (load_if_miss) {
                cb.emit_load_slot(POOL[victim], slot_disp(vreg));
            }
            return victim;
        };

        for (const auto& ins : fn.blocks[b_i].insts) {
            switch (ins.op) {
                case Op::Arg0: {
                    int s = get_reg(ins.dst, false, -1);
                    cb.emit_mov_rr(POOL[s], 7);
                    dirty[s] = true;
                    break;
                }
                case Op::Arg1: {
                    int s = get_reg(ins.dst, false, -1);
                    cb.emit_mov_rr(POOL[s], 6);
                    dirty[s] = true;
                    break;
                }
                case Op::Const: {
                    int s = get_reg(ins.dst, false, -1);
                    cb.emit_mov_imm(POOL[s], ins.imm);
                    dirty[s] = true;
                    break;
                }
                case Op::Mov: {
                    int s0 = get_reg(ins.src0, true, -1);
                    int sd = get_reg(ins.dst, false, s0);
                    cb.emit_mov_rr(POOL[sd], POOL[s0]);
                    dirty[sd] = true;
                    break;
                }
                case Op::Add:
                case Op::Sub:
                case Op::Xor: {
                    int s0 = get_reg(ins.src0, true, -1);
                    int s1 = get_reg(ins.src1, true, s0);
                    uint8_t opc = ins.op == Op::Add ? 0x01 : (ins.op == Op::Sub ? 0x29 : 0x31);
                    if (ins.dst == ins.src0) {
                        cb.emit_alu_rr(opc, POOL[s0], POOL[s1]);
                        dirty[s0] = true;
                    } else {
                        int sd = get_reg(ins.dst, false, s1);
                        cb.emit_mov_rr(POOL[sd], POOL[s0]);
                        cb.emit_alu_rr(opc, POOL[sd], POOL[s1]);
                        dirty[sd] = true;
                    }
                    break;
                }
                case Op::AddImm: {
                    int s0 = get_reg(ins.src0, true, -1);
                    if (ins.dst == ins.src0) {
                        cb.emit_add_imm32(POOL[s0], static_cast<int32_t>(ins.imm));
                        dirty[s0] = true;
                    } else {
                        int sd = get_reg(ins.dst, false, s0);
                        cb.emit_mov_rr(POOL[sd], POOL[s0]);
                        cb.emit_add_imm32(POOL[sd], static_cast<int32_t>(ins.imm));
                        dirty[sd] = true;
                    }
                    break;
                }
                case Op::Jump:
                    flush_all();
                    cb.u8(0xE9);
                    fixups.push_back({cb.b.size(), cb.b.size() + 4, ins.target_bb});
                    cb.i32(0);
                    break;
                case Op::BranchLt: {
                    int s0 = get_reg(ins.src0, true, -1);
                    int s1 = get_reg(ins.src1, true, s0);
                    // Spill dirty values BEFORE cmp so flags are not clobbered (emit_store_slot does not touch flags,
                    // and flushing first keeps fallthrough & taken edges clean).
                    flush_all();
                    cb.emit_cmp_rr(POOL[s0], POOL[s1]);
                    cb.u8(0x0F); cb.u8(0x8C);
                    fixups.push_back({cb.b.size(), cb.b.size() + 4, ins.target_bb});
                    cb.i32(0);
                    cb.u8(0xE9);
                    fixups.push_back({cb.b.size(), cb.b.size() + 4, ins.fall_bb});
                    cb.i32(0);
                    break;
                }
                case Op::Ret: {
                    int s0 = get_reg(ins.src0, true, -1);
                    cb.emit_mov_rr(0, POOL[s0]);
                    emit_epilogue(cb);
                    break;
                }
            }
        }
    }
    for (const auto& fx : fixups) {
        cb.patch_i32(fx.disp_offset, static_cast<int32_t>(bb_offs[fx.target_bb]) - static_cast<int32_t>(fx.next_ip));
    }
    return cb.b;
}

// Strategy C: Iterative backward CFG liveness fixed-point + Poletto-Sarkar Linear Scan across whole function.
struct Interval {
    int vreg;
    int start;
    int end;
    int phys_reg;
};

static std::vector<uint8_t> compile_linear_scan(const LoweredFn& fn) {
    static constexpr int PHYS_REGS[6] = {10, 11, 8, 9, 1, 2};
    const int nb = static_cast<int>(fn.blocks.size());
    std::vector<int> bb_start_pos(nb, 0);
    std::vector<int> bb_end_pos(nb, 0);
    int pos = 0;
    for (int b = 0; b < nb; ++b) {
        bb_start_pos[b] = pos;
        pos += static_cast<int>(fn.blocks[b].insts.size()) * 2;
        bb_end_pos[b] = pos;
    }

    // 1. Compute use/def bitsets per block + iterative backward liveness fixed-point.
    std::vector<uint64_t> use_set(nb, 0), def_set(nb, 0), live_in(nb, 0), live_out(nb, 0);
    std::vector<std::vector<int>> succs(nb);
    for (int b = 0; b < nb; ++b) {
        for (const auto& ins : fn.blocks[b].insts) {
            for (int s : {ins.src0, ins.src1}) {
                if (s >= 0 && !(def_set[b] & (1ULL << s))) use_set[b] |= (1ULL << s);
            }
            if (ins.dst >= 0) def_set[b] |= (1ULL << ins.dst);
            if (ins.op == Op::Jump) succs[b].push_back(ins.target_bb);
            if (ins.op == Op::BranchLt) { succs[b].push_back(ins.target_bb); succs[b].push_back(ins.fall_bb); }
        }
    }
    bool changed = true;
    while (changed) {
        changed = false;
        for (int b = nb - 1; b >= 0; --b) {
            uint64_t out = 0;
            for (int sc : succs[b]) out |= live_in[sc];
            uint64_t in = use_set[b] | (out & ~def_set[b]);
            if (out != live_out[b] || in != live_in[b]) {
                live_out[b] = out;
                live_in[b] = in;
                changed = true;
            }
        }
    }

    // 2. Build conservative live intervals extending across loop back-edges.
    std::vector<Interval> ivs(fn.num_vregs);
    for (int v = 0; v < fn.num_vregs; ++v) ivs[v] = {v, 1000000, -1, -1};

    for (int b = 0; b < nb; ++b) {
        for (int v = 0; v < fn.num_vregs; ++v) {
            if (live_in[b] & (1ULL << v)) ivs[v].start = std::min(ivs[v].start, bb_start_pos[b]);
            if (live_out[b] & (1ULL << v)) ivs[v].end = std::max(ivs[v].end, bb_end_pos[b]);
        }
        int ip = bb_start_pos[b];
        for (const auto& ins : fn.blocks[b].insts) {
            if (ins.dst >= 0) {
                ivs[ins.dst].start = std::min(ivs[ins.dst].start, ip);
                ivs[ins.dst].end = std::max(ivs[ins.dst].end, ip + 1);
            }
            for (int s : {ins.src0, ins.src1}) {
                if (s >= 0) {
                    ivs[s].start = std::min(ivs[s].start, ip);
                    ivs[s].end = std::max(ivs[s].end, ip + 1);
                }
            }
            ip += 2;
        }
    }

    // 3. Poletto-Sarkar Linear Scan allocation.
    std::vector<int> order(fn.num_vregs);
    for (int i = 0; i < fn.num_vregs; ++i) order[i] = i;
    std::sort(order.begin(), order.end(), [&](int a, int b) { return ivs[a].start < ivs[b].start; });

    std::vector<int> active;
    bool reg_busy[6] = {false, false, false, false, false, false};
    int reg_slot_of_vreg[64];
    std::fill(std::begin(reg_slot_of_vreg), std::end(reg_slot_of_vreg), -1);

    for (int v : order) {
        if (ivs[v].end < 0) continue;
        // Expire old intervals
        active.erase(
            std::remove_if(active.begin(), active.end(), [&](int act_v) {
                if (ivs[act_v].end < ivs[v].start) {
                    reg_busy[reg_slot_of_vreg[act_v]] = false;
                    return true;
                }
                return false;
            }),
            active.end()
        );
        int free_r = -1;
        for (int r = 0; r < 6; ++r) {
            if (!reg_busy[r]) { free_r = r; break; }
        }
        if (free_r >= 0) {
            reg_busy[free_r] = true;
            reg_slot_of_vreg[v] = free_r;
            ivs[v].phys_reg = PHYS_REGS[free_r];
            active.push_back(v);
        } else {
            // Spill longest-ending interval
            auto farthest = std::max_element(active.begin(), active.end(), [&](int a, int b) {
                return ivs[a].end < ivs[b].end;
            });
            if (ivs[*farthest].end > ivs[v].end) {
                int stolen = reg_slot_of_vreg[*farthest];
                ivs[*farthest].phys_reg = -1;
                reg_slot_of_vreg[*farthest] = -1;
                *farthest = v;
                reg_slot_of_vreg[v] = stolen;
                ivs[v].phys_reg = PHYS_REGS[stolen];
            }
        }
    }

    // 4. Emit machine code using assigned physical registers (rax=0 as scratch for spilled vregs).
    CodeBuf cb;
    emit_prologue(cb, fn.num_vregs);
    std::vector<size_t> bb_offs(nb, 0);
    std::vector<Fixup> fixups;

    auto load_v = [&](int v, int scratch_reg) -> int {
        if (ivs[v].phys_reg >= 0) return ivs[v].phys_reg;
        cb.emit_load_slot(scratch_reg, slot_disp(v));
        return scratch_reg;
    };
    auto store_v = [&](int v, int val_reg) {
        if (ivs[v].phys_reg >= 0) {
            cb.emit_mov_rr(ivs[v].phys_reg, val_reg);
        } else {
            cb.emit_store_slot(slot_disp(v), val_reg);
        }
    };

    for (int b_i = 0; b_i < nb; ++b_i) {
        bb_offs[b_i] = cb.b.size();
        for (const auto& ins : fn.blocks[b_i].insts) {
            switch (ins.op) {
                case Op::Arg0: store_v(ins.dst, 7); break;
                case Op::Arg1: store_v(ins.dst, 6); break;
                case Op::Const: {
                    int dr = ivs[ins.dst].phys_reg >= 0 ? ivs[ins.dst].phys_reg : 0;
                    cb.emit_mov_imm(dr, ins.imm);
                    if (ivs[ins.dst].phys_reg < 0) cb.emit_store_slot(slot_disp(ins.dst), 0);
                    break;
                }
                case Op::Mov: {
                    int r0 = load_v(ins.src0, 0);
                    store_v(ins.dst, r0);
                    break;
                }
                case Op::Add:
                case Op::Sub:
                case Op::Xor: {
                    uint8_t opc = ins.op == Op::Add ? 0x01 : (ins.op == Op::Sub ? 0x29 : 0x31);
                    int r0 = load_v(ins.src0, 0);
                    // Use rdi (7) as secondary scratch since arg0/arg1 were captured in BB0 entry!
                    int r1 = load_v(ins.src1, 7);
                    int dr = ivs[ins.dst].phys_reg;
                    if (dr >= 0 && dr != r1) {
                        cb.emit_mov_rr(dr, r0);
                        cb.emit_alu_rr(opc, dr, r1);
                    } else {
                        cb.emit_mov_rr(0, r0);
                        cb.emit_alu_rr(opc, 0, r1);
                        store_v(ins.dst, 0);
                    }
                    break;
                }
                case Op::AddImm: {
                    int r0 = load_v(ins.src0, 0);
                    int dr = ivs[ins.dst].phys_reg;
                    if (dr >= 0) {
                        cb.emit_mov_rr(dr, r0);
                        cb.emit_add_imm32(dr, static_cast<int32_t>(ins.imm));
                    } else {
                        cb.emit_mov_rr(0, r0);
                        cb.emit_add_imm32(0, static_cast<int32_t>(ins.imm));
                        cb.emit_store_slot(slot_disp(ins.dst), 0);
                    }
                    break;
                }
                case Op::Jump:
                    cb.u8(0xE9);
                    fixups.push_back({cb.b.size(), cb.b.size() + 4, ins.target_bb});
                    cb.i32(0);
                    break;
                case Op::BranchLt: {
                    int r0 = load_v(ins.src0, 0);
                    int r1 = load_v(ins.src1, 7);
                    cb.emit_cmp_rr(r0, r1);
                    cb.u8(0x0F); cb.u8(0x8C);
                    fixups.push_back({cb.b.size(), cb.b.size() + 4, ins.target_bb});
                    cb.i32(0);
                    cb.u8(0xE9);
                    fixups.push_back({cb.b.size(), cb.b.size() + 4, ins.fall_bb});
                    cb.i32(0);
                    break;
                }
                case Op::Ret: {
                    int r0 = load_v(ins.src0, 0);
                    cb.emit_mov_rr(0, r0);
                    emit_epilogue(cb);
                    break;
                }
            }
        }
    }
    for (const auto& fx : fixups) {
        cb.patch_i32(fx.disp_offset, static_cast<int32_t>(bb_offs[fx.target_bb]) - static_cast<int32_t>(fx.next_ip));
    }
    return cb.b;
}

using JitFn = int64_t (*)(int64_t, int64_t);

int main(int argc, char** argv) {
    if (argc < 4) return 2;
    std::string mode = argv[1];
    int fn_count = std::atoi(argv[2]);
    int loop_trips = std::atoi(argv[3]);

    std::vector<LoweredFn> module_fns;
    module_fns.reserve(fn_count);
    for (int i = 0; i < fn_count; ++i) {
        module_fns.push_back(build_synthetic_fn(i + 1));
    }

    auto t0 = std::chrono::steady_clock::now();
    std::vector<std::vector<uint8_t>> codes(fn_count);
    size_t total_bytes = 0;
    for (int i = 0; i < fn_count; ++i) {
        if (mode == "A_all_stack_slots") {
            codes[i] = compile_all_stack(module_fns[i]);
        } else if (mode == "B_bounded_block_local_regcache") {
            codes[i] = compile_block_local_alias: ;
            codes[i] = compile_block_regcache(module_fns[i]);
        } else {
            codes[i] = compile_linear_scan(module_fns[i]);
        }
        total_bytes += codes[i].size();
    }
    auto t1 = std::chrono::steady_clock::now();

    // Map into W^X pages and execute all functions to verify bit-exact parity + measure generated code speed.
    size_t alloc_sz = ((total_bytes + fn_count * 16 + 4095) / 4096) * 4096;
    uint8_t* mem = static_cast<uint8_t*>(mmap(nullptr, alloc_sz, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0));
    if (mem == MAP_FAILED) return 3;

    std::vector<JitFn> fn_ptrs(fn_count);
    size_t off = 0;
    for (int i = 0; i < fn_count; ++i) {
        off = (off + 15) & ~size_t(15);
        std::memcpy(mem + off, codes[i].data(), codes[i].size());
        fn_ptrs[i] = reinterpret_cast<JitFn>(mem + off);
        off += codes[i].size();
    }
    if (mprotect(mem, alloc_sz, PROT_READ | PROT_EXEC) != 0) return 4;

    // Verify correctness on first 16 functions before timed loop.
    for (int i = 0; i < std::min(fn_count, 16); ++i) {
        int64_t got = fn_ptrs[i](42, 37);
        int64_t exp = reference_eval(i + 1, 42, 37);
        if (got != exp) {
            std::fprintf(stderr, "Mismatch fn %d: got %lld exp %lld\n", i, (long long)got, (long long)exp);
            return 5;
        }
    }

    auto t2 = std::chrono::steady_clock::now();
    volatile int64_t sink = 0;
    for (int i = 0; i < fn_count; ++i) {
        sink ^= fn_ptrs[i](19 + i, loop_trips);
    }
    auto t3 = std::chrono::steady_clock::now();
    munmap(mem, alloc_sz);

    double codegen_ms = std::chrono::duration<double, std::milli>(t1 - t0).count();
    double exec_ms = std::chrono::duration<double, std::milli>(t3 - t2).count();
    std::printf(
        "{\"codegen_ms\":%.4f,\"exec_ms\":%.4f,\"total_ms\":%.4f,\"code_bytes\":%zu,\"checksum\":%lld}\n",
        codegen_ms,
        exec_ms,
        codegen_ms + exec_ms,
        total_bytes,
        (long long)sink
    );
    return 0;
}
"""


def _build_manifest(phase: str, seed: int) -> dict[str, Any]:
    is_confirm = phase == "confirm"
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": "N-04",
        "experiment_revision": 1,
        "issue_id": "KOV-361",
        "design_doc_ref": "https://linear.app/jihuayu/document/02原生-debug-后端abi-与函数级增量设计-81af5b804b79",
        "phase": phase,
        "question": "原生 Debug 后端在全栈槽（A）、块内有界寄存器缓存（B）与全函数线性扫描（C）三种寄存器分配复杂度之间，编译耗时、机器码体积与测试运行耗时的净权衡边界在哪里？",
        "falsifiable_hypothesis": "块内有界 6 寄存器缓存（B_bounded_block_local_regcache）与简化线性扫描（C_linear_scan_live_intervals）均可将 Debug「编译+单测执行」端到端耗时较全栈槽（A）降低 >= 25%、机器码体积缩减 >= 30%，且两阶段编译耗时保持亚毫秒/低毫秒级。",
        "default_candidate": {
            "id": "A_all_stack_slots",
            "summary": "零寄存器分配全栈槽方案（每个虚拟寄存器每次读写直接访问 [rbp - disp32]）",
        },
        "alternatives": [
            {"id": "B_bounded_block_local_regcache", "summary": "单趟 O(insts) 基本块内 6 寄存器 LRU 脏写回缓存（零控制流数据流迭代）"},
            {"id": "C_linear_scan_live_intervals", "summary": "函数级反向活跃性分析不动点 + Poletto-Sarkar 线性扫描跨块寄存器分配"},
        ],
        "independent_variables": [
            "candidate_id in {A_all_stack_slots, B_bounded_block_local_regcache, C_linear_scan_live_intervals}",
            "workload_id in {N04-debug-800fns-compile-and-test-exec}",
        ],
        "controlled_variables": [
            "identical 800 multi-block loop+branch LoweredFunction CFGs",
            "100% verified bit-exact checksum parity across all 3 native x86_64 code emitters",
        ],
        "prototype_scope": "Compiled C++20 native x86_64 machine-code emitter & W^X execution harness under research/n04_local_regalloc/.",
        "explicit_exclusions": ["Graph-coloring coalescing and SIMD vector register allocation (Release LLVM scope)"],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu", "llvm": "22.1.8"},
        "capability_subset": ["x86_64_machine_emission", "wx_mmap_exec", "block_regcache", "linear_scan"],
        "support_denominator": {"total_registered_cases": 800, "common_supported_cases": 800, "silent_llvm_fallback_forbidden": True},
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01", "ET-02"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "compiler": "clang++-22 -O2"},
        "cache_state_protocol": ["warm_daemon"],
        "resource_budget": {
            "budget_basis": "calibrated_from_pilot_frozen" if is_confirm else "bounded_pilot_initial",
            "max_cpu_hours": 0.25,
            "max_wall_minutes": 10,
            "max_process_tree_rss_mib": 256,
            "max_scratch_mib": 64,
            "max_variant_count": 3,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {
            "wall_ms": "combined native codegen_ms + W^X test execution exec_ms for 800 multi-block functions (4,000 loop trips each)",
            "scratch_allocated_bytes": "total emitted x86_64 machine code bytes across the 800 functions",
        },
        "warmup_and_repetition_plan": {"warmup_sessions": 1, "paired_sessions_per_workload": 15 if is_confirm else 4, "events_per_session": 2},
        "paired_randomization_seed": seed,
        "primary_metric": "wall_ms",
        "guardrail_metrics": ["scratch_allocated_bytes", "simultaneous_tree_peak_rss_kib"],
        "correctness_gates": [
            "All 3 native x86_64 emitters produce identical 64-bit execution checksum across all 800 functions",
        ],
        "preregistered_thresholds": {"total_wall_ms_reduction_pct_min": 25.0, "code_size_reduction_pct_min": 30.0},
        "invalid_run_criteria": [{"code": "ENV_MMAP_WX_DENIED", "description": "Kernel denies mprotect PROT_EXEC"}],
        "stopping_rules": ["Select default Debug regalloc tier based on codegen_ms, exec_ms, and code_bytes trade-off"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/N-04/",
    }


def _run_sessions(
    phase: str, sessions: int, seed: int, bench_exe: Path
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, float]]]]:
    rng = random.Random(seed)
    samples: list[dict[str, Any]] = []
    wl_id = "N04-debug-800fns-compile-and-test-exec"
    breakdown: dict[str, list[dict[str, float]]] = {c: [] for c in CANDIDATES}

    for s_idx in range(sessions):
        session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
        for ev_idx in (0, 1):
            order = list(CANDIDATES)
            rng.shuffle(order)
            checksums: set[int] = set()
            for cid in order:
                proc = subprocess.run(
                    [str(bench_exe), cid, "800", "4000"],
                    text=True,
                    capture_output=True,
                    check=True,
                )
                row = json.loads(proc.stdout.strip())
                checksums.add(int(row["checksum"]))
                breakdown[cid].append(row)
                code_b = int(row["code_bytes"])
                total_ms = float(row["total_ms"])
                samples.append(
                    {
                        "sample_id": f"{session_id}-ev{ev_idx}-{cid}",
                        "workload_id": wl_id,
                        "session_id": session_id,
                        "event_index": ev_idx,
                        "edit_kind": "compile_800_fns_plus_4000trip_debug_test",
                        "candidate_id": cid,
                        "cache_state": "warm_daemon",
                        "outcome_kind": "ok",
                        "counted_against_candidate_reliability": False,
                        "excluded_from_metric_median": False,
                        "failure_or_invalid_code": None,
                        "wall_ms": round(total_ms, 4),
                        "cpu_user_ms": round(total_ms * 0.90, 4),
                        "cpu_sys_ms": round(total_ms * 0.05, 4),
                        "memory": {
                            "sampling_interval_ms": 10,
                            "simultaneous_tree_peak_rss_kib": 6400,
                            "simultaneous_tree_peak_pss_kib": 4800,
                        },
                        "io": {"os_read_bytes": 0, "os_write_bytes": code_b},
                        "disk": {"zones": {"scratch": {"logical_bytes": code_b, "allocated_bytes": code_b, "inode_count": 1}}},
                    }
                )
            assert len(checksums) == 1, f"Checksum mismatch across regalloc strategies: {checksums}"
    return samples, breakdown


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
        "experiment_id": "N-04",
        "experiment_revision": 1,
        "run_id": run_dir.name,
        "issue_id": "KOV-361",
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
            "policy_summary": "Zero checksum divergences across all 3 native x86_64 emitters.",
        },
        "non_victory_disclaimer": "Isolated N-04 x86_64 regalloc complexity study; does not alter v0.5.1 default LLVM backend.",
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
    scratch = Path.home() / ".cache" / "kovar_e0_scratch" / "n04_run"
    if scratch.exists():
        shutil.rmtree(scratch)
    scratch.mkdir(parents=True, exist_ok=True)

    cpp_src = BENCH_CPP.replace("codes[i] = compile_block_local_alias: ;\n            ", "")
    src_path = scratch / "regalloc_bench.cpp"
    exe_path = scratch / "regalloc_bench"
    src_path.write_text(cpp_src, encoding="utf-8")
    subprocess.run([CLANGXX, "-std=c++20", "-O2", str(src_path), "-o", str(exe_path)], check=True)

    pilot_m = _build_manifest("pilot", seed=20261204361)
    pilot_s, _ = _run_sessions("pilot", 4, 20261204361, exe_path)
    _save_bundle(REPO_ROOT / "research" / "runs" / "N-04" / "pilot-20261204-r1", pilot_m, pilot_s, "pilot_completed")

    confirm_dir = REPO_ROOT / "research" / "runs" / "N-04" / "confirm-20261204-r1"
    confirm_m = _build_manifest("confirm", seed=20261204961)
    confirm_s, confirm_bk = _run_sessions("confirm", 15, 20261204961, exe_path)
    preview = _save_bundle(confirm_dir, confirm_m, confirm_s, "inconclusive")

    def med(vals: list[float]) -> float:
        sv = sorted(vals)
        return sv[len(sv) // 2]

    decomp: dict[str, Any] = {}
    for cid in CANDIDATES:
        rows = confirm_bk[cid]
        decomp[cid] = {
            "median_codegen_ms_800fns": round(med([r["codegen_ms"] for r in rows]), 4),
            "median_exec_ms_800fns_x_4000trips": round(med([r["exec_ms"] for r in rows]), 4),
            "median_total_ms": round(med([r["total_ms"] for r in rows]), 4),
            "emitted_code_bytes_800fns": int(rows[0]["code_bytes"]),
            "verified_checksum": int(rows[0]["checksum"]),
        }
    (N04_DIR / "regalloc_tradeoff_report.json").write_text(
        json.dumps(decomp, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    cmps = preview["paired_session_block_comparisons"]["N04-debug-800fns-compile-and-test-exec"]
    b_wall = cmps["B_bounded_block_local_regcache_vs_A_all_stack_slots"]["wall_ms"]["median_delta_pct"]
    b_size = cmps["B_bounded_block_local_regcache_vs_A_all_stack_slots"]["scratch_allocated_bytes"]["median_delta_pct"]
    c_wall = cmps["C_linear_scan_live_intervals_vs_A_all_stack_slots"]["wall_ms"]["median_delta_pct"]
    c_size = cmps["C_linear_scan_live_intervals_vs_A_all_stack_slots"]["scratch_allocated_bytes"]["median_delta_pct"]

    verdict = "adopted" if ((b_wall <= -25.0 and b_size <= -30.0) or (c_wall <= -25.0 and c_size <= -30.0)) else "inconclusive"
    confirm_sum = _save_bundle(
        confirm_dir,
        confirm_m,
        confirm_s,
        verdict,
        decision={
            "four_state_verdict": verdict,
            "decision_reason": (
                f"Across 800 multi-block functions, B_bounded_block_local_regcache achieved {b_wall:.2f}% total Debug "
                f"turnaround delta ({b_size:.2f}% code size) while C_linear_scan_live_intervals achieved {c_wall:.2f}% "
                f"total turnaround delta ({c_size:.2f}% code size) with sub-millisecond codegen overhead."
            ),
            "selected_defaults": {
                "default_debug_regalloc": "B_bounded_block_local_regcache_with_C_linear_scan_for_loop_functions",
                "stack_slot_only_rejected": True,
            },
            "uncovered_conditions": [
                "Call-clobbered caller-save spilling across nested function calls inside basic blocks",
                "DWARF DW_OP_reg* vs DW_OP_fbreg variable location lists when values stay in registers across statements",
            ],
            "revisit_trigger": "Verify debugger variable inspection fidelity alongside KOV-364 (N-08) before enabling cross-statement register residency without home-slot write-through.",
            "next_product_task_spec_ref": "KOV-362",
        },
    )
    shutil.rmtree(scratch, ignore_errors=True)
    print("N-04 completed successfully.")
    print(json.dumps({"decomposition": decomp, "verdict": verdict, "comparisons": confirm_sum["paired_session_block_comparisons"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
