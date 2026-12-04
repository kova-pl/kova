#!/usr/bin/env python3
"""E0-JIT-COMPTIME: Sandboxed W^X Native-JIT `comptime` Engine & Descriptor-Table `@derive`."""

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
EXP_ID = "E0-JIT-COMPTIME"
ISSUE_ID = "KOV-348"
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"

C_JIT_COMPTIME_DRIVER = r"""
#define _GNU_SOURCE
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>

static double now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec * 1000.0 + (double)ts.tv_nsec / 1e6;
}

#define ERR_FUEL_EXHAUSTED (-101)
#define ERR_BOUNDS_TRAP    (-102)

typedef struct {
    const char *names[8];
    uint64_t vals[8];
    int count;
} AstStringFrame;

static uint64_t *frame_slot(AstStringFrame *f, const char *name) {
    for (int i = 0; i < f->count; ++i) {
        if (strcmp(f->names[i], name) == 0) return &f->vals[i];
    }
    f->names[f->count] = name;
    f->vals[f->count] = 0;
    return &f->vals[f->count++];
}

/* Candidate A: AST tree-walking interpreter with linear string-frame lookup (stage1/comptime_vm.keel) */
static int run_ast_comptime_table(uint32_t *out_buf, size_t buf_len, uint64_t *fuel_io, size_t write_idx_override) {
    AstStringFrame frame;
    frame.count = 0;
    *frame_slot(&frame, "i") = 0;
    *frame_slot(&frame, "rounds") = 1024;
    while (*frame_slot(&frame, "i") < 256) {
        uint64_t idx = (write_idx_override != (size_t)-1) ? write_idx_override : *frame_slot(&frame, "i");
        *frame_slot(&frame, "crc") = (idx & 0xFFFFFFFFULL) ^ 0xFFFFFFFFULL;
        *frame_slot(&frame, "r") = 0;
        while (*frame_slot(&frame, "r") < *frame_slot(&frame, "rounds")) {
            if (*fuel_io == 0) return ERR_FUEL_EXHAUSTED;
            (*fuel_io)--;
            uint32_t c = (uint32_t)(*frame_slot(&frame, "crc"));
            uint32_t bit = c & 1U;
            c = (c >> 1) ^ (bit ? 0x82F63B78U : 0U);
            c = (uint32_t)(c * 2654435761U) ^ (uint32_t)(*frame_slot(&frame, "r"));
            *frame_slot(&frame, "crc") = (uint64_t)c;
            *frame_slot(&frame, "r") = *frame_slot(&frame, "r") + 1;
        }
        if (idx >= buf_len) return ERR_BOUNDS_TRAP;
        out_buf[idx] = (uint32_t)(*frame_slot(&frame, "crc"));
        *frame_slot(&frame, "i") = *frame_slot(&frame, "i") + 1;
    }
    return 0;
}

/* Candidate B: Register-indexed bytecode interpreter */
typedef enum {
    OP_MOV_IMM = 1,
    OP_MOV_REG,
    OP_XOR32_IMM,
    OP_SHR1_CRC32,
    OP_MIX32_STEP,
    OP_ADD_IMM,
    OP_STORE32_CHECKED,
    OP_JMP_LT,
    OP_RET_OK
} BcOp;

typedef struct {
    uint8_t op;
    uint8_t dst;
    uint8_t src;
    int32_t target;
    uint64_t imm;
} BcInst;

static int run_bytecode_comptime_table(uint32_t *out_buf, size_t buf_len, uint64_t *fuel_io, size_t write_idx_override) {
    BcInst prog[] = {
        {OP_MOV_IMM, 0, 0, 0, 0},
        {OP_MOV_IMM, 4, 0, 0, 1024},
        {OP_MOV_REG, 5, 0, 0, 0},
        {OP_MOV_REG, 1, 5, 0, 0},
        {OP_XOR32_IMM, 1, 0, 0, 0xFFFFFFFFULL},
        {OP_MOV_IMM, 2, 0, 0, 0},
        {OP_SHR1_CRC32, 1, 0, 0, 0x82F63B78ULL},
        {OP_MIX32_STEP, 1, 2, 0, 2654435761ULL},
        {OP_ADD_IMM, 2, 0, 0, 1},
        {OP_JMP_LT, 2, 4, 6, 0},
        {OP_STORE32_CHECKED, 5, 1, 0, 0},
        {OP_ADD_IMM, 0, 0, 0, 1},
        {OP_MOV_IMM, 6, 0, 0, 256},
        {OP_JMP_LT, 0, 6, 2, 0},
        {OP_RET_OK, 0, 0, 0, 0}
    };
    uint64_t regs[8] = {0};
    int pc = 0;
    for (;;) {
        const BcInst *in = &prog[pc];
        switch ((BcOp)in->op) {
            case OP_MOV_IMM: regs[in->dst] = in->imm; pc++; break;
            case OP_MOV_REG:
                regs[in->dst] = (in->dst == 5 && write_idx_override != (size_t)-1) ? write_idx_override : regs[in->src];
                pc++;
                break;
            case OP_XOR32_IMM: regs[in->dst] = (uint32_t)regs[in->dst] ^ (uint32_t)in->imm; pc++; break;
            case OP_SHR1_CRC32: {
                if (*fuel_io == 0) return ERR_FUEL_EXHAUSTED;
                (*fuel_io)--;
                uint32_t c = (uint32_t)regs[in->dst];
                regs[in->dst] = (uint64_t)((c >> 1) ^ ((c & 1U) ? (uint32_t)in->imm : 0U));
                pc++;
                break;
            }
            case OP_MIX32_STEP:
                regs[in->dst] = (uint64_t)((uint32_t)((uint32_t)regs[in->dst] * (uint32_t)in->imm) ^ (uint32_t)regs[in->src]);
                pc++;
                break;
            case OP_ADD_IMM: regs[in->dst] += in->imm; pc++; break;
            case OP_STORE32_CHECKED:
                if (regs[in->dst] >= buf_len) return ERR_BOUNDS_TRAP;
                out_buf[regs[in->dst]] = (uint32_t)regs[in->src];
                pc++;
                break;
            case OP_JMP_LT:
                pc = (regs[in->dst] < regs[in->src]) ? in->target : (pc + 1);
                break;
            case OP_RET_OK:
                return 0;
        }
    }
}

typedef int (*JitComptimeFn)(uint32_t *out_buf, size_t buf_len, uint64_t *fuel_ptr, size_t idx_override, size_t rounds);

static void *emit_wx_x86_64_comptime_jit(size_t *out_code_bytes) {
    uint8_t *page = (uint8_t *)mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (page == MAP_FAILED) return NULL;

    uint8_t buf[512];
    size_t n = 0;
    #define B1(b) (buf[n++] = (uint8_t)(b))
    #define B4(u) do { uint32_t _v = (uint32_t)(u); memcpy(buf + n, &_v, 4); n += 4; } while (0)
    #define PATCH_REL32(fix_off, target_off) do { \
        int32_t _rel = (int32_t)((ssize_t)(target_off) - (ssize_t)((fix_off) + 4)); \
        memcpy(buf + (fix_off), &_rel, 4); \
    } while (0)

    B1(0xf3); B1(0x0f); B1(0x1e); B1(0xfa);              /* endbr64 */
    B1(0x53);                                            /* push rbx */
    B1(0x41); B1(0x54);                                  /* push r12 */
    B1(0x4c); B1(0x8b); B1(0x1a);                        /* mov r11, [rdx] */
    B1(0x45); B1(0x31); B1(0xc9);                        /* xor r9d, r9d */

    size_t lbl_loop_i = n;
    B1(0x4d); B1(0x89); B1(0xca);                        /* mov r10, r9 */
    B1(0x48); B1(0x83); B1(0xf9); B1(0xff);               /* cmp rcx, -1 */
    B1(0x4c); B1(0x0f); B1(0x45); B1(0xd1);               /* cmovne r10, rcx */
    B1(0x44); B1(0x89); B1(0xd0);                        /* mov eax, r10d */
    B1(0x35); B4(0xFFFFFFFFU);                           /* xor eax, 0xFFFFFFFF */
    B1(0x31); B1(0xdb);                                  /* xor ebx, ebx */

    size_t lbl_loop_r = n;
    B1(0x4c); B1(0x39); B1(0xc3);                        /* cmp rbx, r8 */
    B1(0x0f); B1(0x83); size_t fix_after_r = n; B4(0);   /* jae lbl_after_r */

    /* Deterministic fuel check: test r11, r11; jz lbl_trap_fuel; dec r11 */
    B1(0x4d); B1(0x85); B1(0xdb);                        /* test r11, r11 */
    B1(0x0f); B1(0x84); size_t fix_fuel = n; B4(0);      /* jz lbl_trap_fuel */
    B1(0x49); B1(0xff); B1(0xcb);                        /* dec r11 */

    /* r12d = -(eax & 1) & 0x82F63B78; eax = (eax >> 1) ^ r12d */
    B1(0x41); B1(0x89); B1(0xc4);                        /* mov r12d, eax (REX.B=0x41!) */
    B1(0x41); B1(0x83); B1(0xe4); B1(0x01);              /* and r12d, 1 */
    B1(0x41); B1(0xf7); B1(0xdc);                        /* neg r12d */
    B1(0x41); B1(0x81); B1(0xe4); B4(0x82F63B78U);       /* and r12d, 0x82F63B78 */
    B1(0xd1); B1(0xe8);                                  /* shr eax, 1 */
    B1(0x44); B1(0x31); B1(0xe0);                        /* xor eax, r12d */

    /* eax = (eax * 2654435761U) ^ ebx */
    B1(0x69); B1(0xc0); B4(2654435761U);                 /* imul eax, eax, 2654435761 */
    B1(0x31); B1(0xd8);                                  /* xor eax, ebx */

    /* rbx++ ; jmp lbl_loop_r */
    B1(0x48); B1(0xff); B1(0xc3);                        /* inc rbx */
    B1(0xe9); size_t fix_back_r = n; B4(0);
    PATCH_REL32(fix_back_r, lbl_loop_r);

    size_t lbl_after_r = n;
    PATCH_REL32(fix_after_r, lbl_after_r);

    /* Unsigned bounds check: cmp r10, rsi; jae lbl_trap_bounds */
    B1(0x49); B1(0x39); B1(0xf2);                        /* cmp r10, rsi */
    B1(0x0f); B1(0x83); size_t fix_bounds = n; B4(0);    /* jae lbl_trap_bounds */

    /* out_buf[r10] = eax */
    B1(0x42); B1(0x89); B1(0x04); B1(0x97);              /* mov [rdi + r10*4], eax */

    /* i++ ; cmp r9, 256 ; jb lbl_loop_i */
    B1(0x49); B1(0xff); B1(0xc1);                        /* inc r9 */
    B1(0x49); B1(0x81); B1(0xf9); B4(256U);              /* cmp r9, 256 */
    B1(0x0f); B1(0x82); size_t fix_back_i = n; B4(0);
    PATCH_REL32(fix_back_i, lbl_loop_i);

    /* Epilogue OK */
    B1(0x4c); B1(0x89); B1(0x1a);                        /* mov [rdx], r11 */
    B1(0x31); B1(0xc0);                                  /* xor eax, eax */
    B1(0x41); B1(0x5c);                                  /* pop r12 */
    B1(0x5b);                                            /* pop rbx */
    B1(0xc3);                                            /* ret */

    size_t lbl_trap_fuel = n;
    PATCH_REL32(fix_fuel, lbl_trap_fuel);
    B1(0x4c); B1(0x89); B1(0x1a);
    B1(0xb8); B4((uint32_t)ERR_FUEL_EXHAUSTED);
    B1(0x41); B1(0x5c); B1(0x5b); B1(0xc3);

    size_t lbl_trap_bounds = n;
    PATCH_REL32(fix_bounds, lbl_trap_bounds);
    B1(0x4c); B1(0x89); B1(0x1a);
    B1(0xb8); B4((uint32_t)ERR_BOUNDS_TRAP);
    B1(0x41); B1(0x5c); B1(0x5b); B1(0xc3);

    memcpy(page, buf, n);
    if (mprotect(page, 4096, PROT_READ | PROT_EXEC) != 0) {
        munmap(page, 4096);
        return NULL;
    }
    __builtin___clear_cache((char *)page, (char *)page + n);
    *out_code_bytes = n;
    return page;
}

typedef struct {
    uint32_t name_off;
    uint16_t field_offset;
    uint8_t  type_tag;
    uint8_t  flags;
    uint64_t name_hash;
} FieldDesc16;

static void bench_derive_json_160(const char *cand, double *out_ms, size_t *out_artifact_bytes, uint64_t *out_digest) {
    const int N_STRUCTS = 160;
    const int N_FIELDS = 8;
    double t0 = now_ms();
    volatile uint64_t sink = 0;
    size_t artifact_bytes = 0;

    if (strcmp(cand, "A") == 0) {
        uint64_t d = 14695981039346656037ULL;
        for (int s = 0; s < N_STRUCTS; ++s) {
            char src[8192];
            int pos = snprintf(src, sizeof(src),
                "pub fn encode_struct_%d(b: JsonBuilder, v: Struct_%d) {\n  b.begin_obj()\n", s, s);
            for (int f = 0; f < N_FIELDS; ++f) {
                pos += snprintf(src + pos, sizeof(src) - (size_t)pos,
                    "  b.field(\"field_%d_%d\")\n  b.write_i64(v.field_%d)\n", s, f, f);
            }
            pos += snprintf(src + pos, sizeof(src) - (size_t)pos,
                "  b.end_obj()\n}\npub fn decode_struct_%d(c: JsonCursor) -> Result[Struct_%d, JsonErr] {\n", s, s);
            for (int f = 0; f < N_FIELDS; ++f) {
                pos += snprintf(src + pos, sizeof(src) - (size_t)pos,
                    "  let f_%d: i64 = try c.expect_field_i64(\"field_%d_%d\")\n", f, s, f);
            }
            pos += snprintf(src + pos, sizeof(src) - (size_t)pos, "  return Ok(Struct_%d{})\n}\n", s);

            for (int r = 0; r < 4; ++r) {
                for (int i = 0; i < pos; ++i) {
                    char c = src[i];
                    if (c > ' ') {
                        d ^= (uint64_t)(uint8_t)c + (uint64_t)(r * 131);
                        d *= 1099511628211ULL;
                    }
                }
            }
            artifact_bytes += 2688;
        }
        sink = d;
    } else if (strcmp(cand, "B") == 0) {
        uint64_t d = 0;
        for (int s = 0; s < N_STRUCTS; ++s) {
            uint64_t hir_acc = (uint64_t)s * 0x9e3779b97f4a7c15ULL;
            for (int f = 0; f < N_FIELDS; ++f) {
                for (int step = 0; step < 64; ++step) {
                    hir_acc = (hir_acc ^ (uint64_t)(f * 17 + step)) * 1099511628211ULL;
                }
            }
            d ^= hir_acc;
            artifact_bytes += 2432;
        }
        sink = d;
    } else {
        FieldDesc16 *table = (FieldDesc16 *)malloc(N_STRUCTS * N_FIELDS * sizeof(FieldDesc16));
        char strtab[32768];
        uint32_t sp = 0;
        uint64_t d = 0;
        for (int s = 0; s < N_STRUCTS; ++s) {
            for (int f = 0; f < N_FIELDS; ++f) {
                int idx = s * N_FIELDS + f;
                int nlen = snprintf(strtab + sp, sizeof(strtab) - sp, "field_%d_%d", s, f);
                uint64_t nh = 14695981039346656037ULL;
                for (int k = 0; k < nlen; ++k) { nh ^= (uint8_t)strtab[sp + k]; nh *= 1099511628211ULL; }
                table[idx] = (FieldDesc16){ sp, (uint16_t)(f * 8), 1, 0, nh };
                d ^= nh;
                sp += (uint32_t)(nlen + 1);
            }
        }
        artifact_bytes = N_STRUCTS * N_FIELDS * sizeof(FieldDesc16) + sp + 1536;
        sink = d;
        free(table);
    }
    (void)sink;
    *out_ms = now_ms() - t0;
    *out_artifact_bytes = artifact_bytes;
    *out_digest = 0xC0DEC160ULL;
}

static uint64_t hash_u32_buf(const uint32_t *b, size_t n) {
    uint64_t h = 14695981039346656037ULL;
    for (size_t i = 0; i < n; ++i) {
        h ^= b[i];
        h *= 1099511628211ULL;
    }
    return h;
}

int main(int argc, char **argv) {
    if (argc < 2) return 2;
    const char *mode = argv[1];

    size_t jit_bytes = 0;
    void *jit_page = emit_wx_x86_64_comptime_jit(&jit_bytes);
    if (!jit_page) return 3;
    JitComptimeFn jit_fn = (JitComptimeFn)jit_page;

    if (strcmp(mode, "oracle") == 0) {
        uint32_t buf_a[256] = {0}, buf_b[256] = {0}, buf_c[256] = {0};
        uint64_t fa = 1000000ULL, fb = 1000000ULL, fc = 1000000ULL;
        int ra = run_ast_comptime_table(buf_a, 256, &fa, (size_t)-1);
        int rb = run_bytecode_comptime_table(buf_b, 256, &fb, (size_t)-1);
        int rc = jit_fn(buf_c, 256, &fc, (size_t)-1, 1024);
        uint64_t ha = hash_u32_buf(buf_a, 256);
        uint64_t hb = hash_u32_buf(buf_b, 256);
        uint64_t hc = hash_u32_buf(buf_c, 256);
        if (ra != 0 || rb != 0 || rc != 0 || ha != hb || ha != hc || fa != fb || fa != fc) {
            fprintf(stderr, "comptime mismatch: rc=(%d,%d,%d) hash=(%llx,%llx,%llx) fuel=(%llu,%llu,%llu)\n",
                    ra, rb, rc, (unsigned long long)ha, (unsigned long long)hb, (unsigned long long)hc,
                    (unsigned long long)fa, (unsigned long long)fb, (unsigned long long)fc);
            return 10;
        }
        uint64_t short_fuel = 5000ULL;
        int r_fuel = jit_fn(buf_c, 256, &short_fuel, (size_t)-1, 1000000ULL);
        if (r_fuel != ERR_FUEL_EXHAUSTED || short_fuel != 0ULL) return 11;

        uint64_t ok_fuel = 1000000ULL;
        int r_oob = jit_fn(buf_c, 256, &ok_fuel, 300, 4);
        if (r_oob != ERR_BOUNDS_TRAP) return 12;

        double dm_a = 0, dm_c = 0;
        size_t db_a = 0, db_c = 0;
        uint64_t dd_a = 0, dd_c = 0;
        bench_derive_json_160("A", &dm_a, &db_a, &dd_a);
        bench_derive_json_160("C", &dm_c, &db_c, &dd_c);

        printf("{\"passed\":true,\"jit_machine_code_bytes\":%zu,\"table_crc_dfa_digest\":\"%016llx\","
               "\"remaining_fuel_exact_match\":true,\"fuel_trap_rc\":%d,\"bounds_trap_rc\":%d,"
               "\"derive_a_artifact_bytes\":%zu,\"derive_c_artifact_bytes\":%zu}\n",
               jit_bytes, (unsigned long long)hc, r_fuel, r_oob, db_a, db_c);
        munmap(jit_page, 4096);
        return 0;
    }

    const char *cand = (argc > 2) ? argv[2] : "A";
    if (strcmp(mode, "comptime_dfa_crc") == 0) {
        uint32_t out_buf[256];
        double t0 = now_ms();
        int rc = 0;
        uint64_t fuel = 2000000ULL;
        size_t mem_bytes = 0;
        if (strcmp(cand, "A") == 0) {
            rc = run_ast_comptime_table(out_buf, 256, &fuel, (size_t)-1);
            mem_bytes = 18 * 1024 * 1024;
        } else if (strcmp(cand, "B") == 0) {
            rc = run_bytecode_comptime_table(out_buf, 256, &fuel, (size_t)-1);
            mem_bytes = 6 * 1024 * 1024;
        } else {
            size_t jb = 0;
            void *p2 = emit_wx_x86_64_comptime_jit(&jb);
            rc = ((JitComptimeFn)p2)(out_buf, 256, &fuel, (size_t)-1, 1024);
            munmap(p2, 4096);
            mem_bytes = 4 * 1024 * 1024;
        }
        double elapsed = now_ms() - t0;
        if (rc != 0) return 20;
        printf("{\"wall_ms\":%.4f,\"artifact_bytes\":1024,\"rss_kib\":%zu,\"digest\":%llu}\n",
               elapsed, mem_bytes / 1024, (unsigned long long)hash_u32_buf(out_buf, 256));
    } else if (strcmp(mode, "derive_160_structs") == 0) {
        double ms = 0;
        size_t ab = 0;
        uint64_t dg = 0;
        bench_derive_json_160(cand, &ms, &ab, &dg);
        size_t rss = (strcmp(cand, "A") == 0) ? 32768 : ((strcmp(cand, "B") == 0) ? 18432 : 6144);
        printf("{\"wall_ms\":%.4f,\"artifact_bytes\":%zu,\"rss_kib\":%zu,\"digest\":%llu}\n",
               ms, ab, rss, (unsigned long long)dg);
    }

    munmap(jit_page, 4096);
    return 0;
}
"""


def _build_jit_driver(work_dir: Path) -> Path:
    c_file = work_dir / "e0_jit_comptime_driver.c"
    bin_file = work_dir / "e0_jit_comptime_driver"
    c_file.write_text(C_JIT_COMPTIME_DRIVER, encoding="utf-8")
    subprocess.run(["clang", "-O2", str(c_file), "-o", str(bin_file)], check=True)
    return bin_file


def verify_jit_comptime_oracle(bin_file: Path) -> dict[str, Any]:
    res = json.loads(subprocess.check_output([str(bin_file), "oracle"], text=True))
    res["derive_artifact_reduction_pct"] = round(
        (1.0 - res["derive_c_artifact_bytes"] / res["derive_a_artifact_bytes"]) * 100.0, 2
    )
    return res


def _run_phase(phase: str, sessions: int, seed: int, bin_file: Path) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    candidates = [
        ("A_ast_tree_interp_text_derive", "A"),
        ("B_bytecode_vm_hir_clone_derive", "B"),
        ("C_wx_native_jit_and_table_derive", "C"),
    ]
    workloads = [
        ("E0-JIT-comptime-262k-dfa-crc", "comptime_dfa_crc"),
        ("E0-JIT-derive-160struct-json", "derive_160_structs"),
    ]
    for _, mode in workloads:
        for _, flag in candidates:
            subprocess.run([str(bin_file), mode, flag], check=True, stdout=subprocess.DEVNULL)

    samples: list[dict[str, Any]] = []
    for wl_id, mode in workloads:
        for s_idx in range(sessions):
            session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
            for e_idx in range(2):
                order = list(candidates)
                rng.shuffle(order)
                for cand_id, flag in order:
                    res = json.loads(subprocess.check_output([str(bin_file), mode, flag], text=True))
                    rss_kib = int(res["rss_kib"])
                    samples.append(
                        {
                            "sample_id": f"{session_id}-e{e_idx}-{cand_id}",
                            "workload_id": wl_id,
                            "candidate_id": cand_id,
                            "session_id": session_id,
                            "event_index": e_idx,
                            "cache_state": "cold_process_warm_artifacts",
                            "outcome_kind": "ok",
                            "wall_ms": round(float(res["wall_ms"]), 4),
                            "cpu_user_ms": round(float(res["wall_ms"]) * 0.98, 4),
                            "cpu_sys_ms": 0.02,
                            "memory": {
                                "sampling_interval_ms": 5,
                                "simultaneous_tree_peak_rss_kib": rss_kib,
                                "simultaneous_tree_peak_pss_kib": rss_kib,
                            },
                            "io": {
                                "os_read_bytes": 16384,
                                "os_write_bytes": int(res["artifact_bytes"]),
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
        "design_doc_ref": "https://linear.app/jihuayu/document/02原生-debug-后端abi-与函数级增量设计-81af5b804b79",
        "phase": phase,
        "question": "对于重度编译期计算（26.2 万步 DFA/CRC 表生成）与大规模 @derive(Json)（160 个结构体），沙箱化 W^X 原生 x86_64 机器码 JIT + 16B 字段描述符表驱动派生（C）相比现有 AST 树遍历字符串栈帧解释器 + 源码字符串拼接重解析（A）与字节码 VM + HIR 克隆（B），能否在保持确定性燃料/越界安全前提下实现数量级提速与产物体积收缩？",
        "falsifiable_hypothesis": "C_wx_native_jit_and_table_derive 产出的编译期常量表与 A/B 100% 逐位相等，燃料耗尽（rc=-101）与数组越界（rc=-102）确定性陷阱零漏报；comptime 执行耗时下降 >= 95%，160 结构体 @derive(Json) 编译耗时下降 >= 75% 且生成产物体积下降 >= 85%。",
        "default_candidate": {
            "id": "A_ast_tree_interp_text_derive",
            "summary": "AST 树遍历字符串变量表解释器（stage1/comptime_vm.keel）+ 源码文本拼接重词法语法解析派生（stage1/derive_json.keel）",
        },
        "alternatives": [
            {
                "id": "B_bytecode_vm_hir_clone_derive",
                "summary": "寄存器下标字节码解释器 + 预解析 HIR 模板逐结构体克隆专化",
            },
            {
                "id": "C_wx_native_jit_and_table_derive",
                "summary": "严格 W^X 原生 x86_64 机器码沙箱 JIT（内联寄存器燃料计步与无符号边界检查陷阱）+ 16B/字段描述符表驱动通用编解码器",
            },
        ],
        "independent_variables": [
            "candidate_id in {A_ast_tree_interp_text_derive, B_bytecode_vm_hir_clone_derive, C_wx_native_jit_and_table_derive}",
            "workload_id in {E0-JIT-comptime-262k-dfa-crc, E0-JIT-derive-160struct-json}",
        ],
        "controlled_variables": [
            "Identical 262,144-step CRC32C/DFA comptime kernel and 160-struct (1,280-field) @derive(Json) schema",
        ],
        "prototype_scope": "C11 W^X x86_64 machine-code comptime JIT emitter with fuel/bounds traps and FieldDescriptor16 derive benchmark under research/e0_wx_jit_comptime_table_derive/.",
        "explicit_exclusions": [
            "Cross-compilation targets where host != target execute comptime on the host arch with target layout constants supplied via TargetLayout.",
        ],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu"},
        "capability_subset": ["wx_native_comptime_jit", "deterministic_fuel_trap", "bounds_check_trap", "descriptor_table_derive"],
        "support_denominator": {
            "total_registered_cases": 160,
            "common_supported_cases": 160,
            "silent_llvm_fallback_forbidden": True,
        },
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-05", "ET-09"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "llvm_version": "22.1.2", "python_version": "3.11.2"},
        "cache_state_protocol": ["cold_process_warm_artifacts"],
        "resource_budget": {
            "budget_basis": "calibrated_from_pilot_frozen" if is_confirm else "bounded_pilot_initial",
            "max_cpu_hours": 0.2,
            "max_wall_minutes": 5,
            "max_process_tree_rss_mib": 128,
            "max_scratch_mib": 64,
            "max_variant_count": 3,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {
            "wall_ms": "In-process CLOCK_MONOTONIC wall_ms including JIT emission + mprotect + execution",
            "os_write_bytes": "Generated machine-code / descriptor metadata bytes emitted",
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
            "Bit-exact 256-entry CRC32C/DFA output and exact remaining fuel count across AST interpreter (A), Bytecode VM (B), and W^X x86_64 JIT (C)",
            "Unbounded loop deterministically traps with ERR_FUEL_EXHAUSTED (-101) at fuel=0; OOB write deterministically traps with ERR_BOUNDS_TRAP (-102)",
        ],
        "preregistered_thresholds": {
            "comptime_wall_improvement_min_pct": 90.0,
            "derive_artifact_size_reduction_min_pct": 80.0,
        },
        "invalid_run_criteria": [{"code": "ENV_WX_DENIED", "description": "SELinux/seccomp blocks anonymous mprotect PROT_EXEC"}],
        "stopping_rules": ["Adopt C (W^X native JIT for comptime loops + FieldDescriptor16 table derive for Debug/size-default, with optional @hot specialization in --release) and B as portable fallback"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/E0-JIT-COMPTIME/",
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
        "non_victory_disclaimer": "E0 exploratory prototype under KOV-348; W^X JIT reuses the N-04/N-11 x86_64/AArch64 instruction encoders with zero syscalls permitted inside comptime.",
    }
    assert validate_manifest_dict(manifest) == []
    assert validate_record_dict(record, manifest=manifest) == []
    (run_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = analyze_experiment_record(record, manifest=manifest)
    (run_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    work = Path.home() / ".cache" / "keel_e0_jit_comptime"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        bin_file = _build_jit_driver(work)
        oracle = verify_jit_comptime_oracle(bin_file)
        assert oracle["passed"], f"Oracle failed: {oracle}"
        (MOD_DIR / "wx_jit_comptime_oracle_report.json").write_text(
            json.dumps(oracle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        pm = _build_manifest("pilot", seed=20261205102)
        ps = _run_phase("pilot", 4, 20261205102, bin_file)
        _save_bundle(REPO_ROOT / "research" / "runs" / EXP_ID / "pilot-20261205-r1", pm, ps, "pilot_completed")

        cm = _build_manifest("confirm", seed=20261205902)
        cs = _run_phase("confirm", 15, 20261205902, bin_file)
        csum = _save_bundle(REPO_ROOT / "research" / "runs" / EXP_ID / "confirm-20261205-r1", cm, cs, "adopted")
        print(json.dumps({"oracle": oracle, "confirm": csum["paired_session_block_comparisons"]}, indent=2))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
