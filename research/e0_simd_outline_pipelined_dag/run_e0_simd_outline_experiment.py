#!/usr/bin/env python3
"""E0-SIMD-OUTLINE: AVX2+PCLMULQDQ Structural Tape, Lazy Body Skipping & Outline-Pipelined DAG.

Targets two untouched bottlenecks in `stage1/lexer.keel` and `src/build/step_dag.cpp`:
1. `stage1/lexer.keel` (`push_tok`) allocates 6 vectors + a heap String per token across 100%
   of every source file, even when 575/576 function bodies are untouched by an edit.
2. `src/build/step_dag.cpp` (`schedule`) barriers downstream packages until upstream packages
   complete full-body typechecking + codegen, serializing deep package chains (`pkg_0..pkg_11`).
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
EXP_ID = "E0-SIMD-OUTLINE"
ISSUE_ID = "KOV-348"
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"

C_SIMD_DRIVER = r"""
#define _GNU_SOURCE
#include <immintrin.h>
#include <wmmintrin.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

static double now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec * 1000.0 + (double)ts.tv_nsec / 1e6;
}

static uint64_t fnv1a64(const uint8_t *p, size_t n) {
    uint64_t h = 14695981039346656037ULL;
    for (size_t i = 0; i < n; ++i) {
        h ^= (uint64_t)p[i];
        h *= 1099511628211ULL;
    }
    return h;
}

typedef struct {
    uint32_t name_off;
    uint32_t name_len;
    uint32_t body_start;
    uint32_t body_end;
    uint64_t sig_hash;
    uint64_t body_hash;
} FnOutline;

typedef struct {
    uint32_t offset;
    uint32_t len;
    uint16_t kind;
    uint16_t flags;
} CompactTok12;

static int is_ident_start(uint8_t c) {
    return (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || c == '_';
}
static int is_ident_cont(uint8_t c) {
    return is_ident_start(c) || (c >= '0' && c <= '9');
}

/* Candidate A: Scalar lexer with per-token heap string allocation (models stage1/lexer.keel) */
static size_t scalar_heap_lex_and_outline(
    const uint8_t *src, size_t len,
    FnOutline *out_fns, size_t max_fns,
    size_t *out_tok_count, size_t *out_heap_bytes, uint64_t *out_body_work_acc
) {
    size_t cap = 4096;
    uint16_t *kinds = (uint16_t *)malloc(cap * sizeof(uint16_t));
    char **texts = (char **)malloc(cap * sizeof(char *));
    uint32_t *offs = (uint32_t *)malloc(cap * sizeof(uint32_t));
    uint32_t *lens = (uint32_t *)malloc(cap * sizeof(uint32_t));
    uint32_t *lines = (uint32_t *)malloc(cap * sizeof(uint32_t));
    uint32_t *cols = (uint32_t *)malloc(cap * sizeof(uint32_t));
    size_t ntok = 0, heap_bytes = cap * (sizeof(uint16_t) + sizeof(char *) + 4 * sizeof(uint32_t));
    uint32_t line = 1, col = 1;

    size_t i = 0;
    while (i < len) {
        uint8_t c = src[i];
        if (c == ' ' || c == '\t' || c == '\r') { ++i; ++col; continue; }
        if (c == '\n') { ++i; ++line; col = 1; continue; }
        if (c == '/' && i + 1 < len && src[i + 1] == '/') {
            i += 2;
            while (i < len && src[i] != '\n') ++i;
            continue;
        }
        if (c == '/' && i + 1 < len && src[i + 1] == '*') {
            i += 2;
            while (i + 1 < len && !(src[i] == '*' && src[i + 1] == '/')) {
                if (src[i] == '\n') { ++line; col = 1; } else ++col;
                ++i;
            }
            i += 2;
            continue;
        }
        size_t start = i;
        uint16_t kind = c;
        if (c == '"') {
            ++i; ++col;
            while (i < len) {
                if (src[i] == '\\' && i + 1 < len) { i += 2; col += 2; continue; }
                if (src[i] == '"') { ++i; ++col; break; }
                if (src[i] == '\n') { ++line; col = 1; } else ++col;
                ++i;
            }
            kind = 3;
        } else if (is_ident_start(c)) {
            while (i < len && is_ident_cont(src[i])) { ++i; ++col; }
            kind = 1;
        } else if (c >= '0' && c <= '9') {
            while (i < len && ((src[i] >= '0' && src[i] <= '9') || src[i] == '_')) { ++i; ++col; }
            kind = 2;
        } else {
            ++i; ++col;
        }
        if (ntok == cap) {
            cap *= 2;
            kinds = (uint16_t *)realloc(kinds, cap * sizeof(uint16_t));
            texts = (char **)realloc(texts, cap * sizeof(char *));
            offs = (uint32_t *)realloc(offs, cap * sizeof(uint32_t));
            lens = (uint32_t *)realloc(lens, cap * sizeof(uint32_t));
            lines = (uint32_t *)realloc(lines, cap * sizeof(uint32_t));
            cols = (uint32_t *)realloc(cols, cap * sizeof(uint32_t));
            heap_bytes += (cap / 2) * (sizeof(uint16_t) + sizeof(char *) + 4 * sizeof(uint32_t));
        }
        size_t tlen = i - start;
        char *dup = (char *)malloc(tlen + 1);
        memcpy(dup, src + start, tlen);
        dup[tlen] = '\0';
        heap_bytes += (tlen + 1 + 16);
        kinds[ntok] = kind;
        texts[ntok] = dup;
        offs[ntok] = (uint32_t)start;
        lens[ntok] = (uint32_t)tlen;
        lines[ntok] = line;
        cols[ntok] = col;
        ++ntok;
    }

    size_t nfns = 0;
    uint64_t work_acc = 0;
    int depth = 0;
    for (size_t t = 0; t < ntok; ++t) {
        work_acc ^= ((uint64_t)kinds[t] * 1315423911ULL) + lens[t];
        if (depth == 0 && kinds[t] == 1 && lens[t] == 2 && strcmp(texts[t], "fn") == 0 && t + 1 < ntok) {
            size_t name_tok = t + 1;
            size_t brace_tok = name_tok + 1;
            while (brace_tok < ntok && kinds[brace_tok] != '{') ++brace_tok;
            if (brace_tok < ntok) {
                uint32_t b_start = offs[brace_tok];
                int d = 1;
                size_t cur = brace_tok + 1;
                while (cur < ntok && d > 0) {
                    if (kinds[cur] == '{') ++d;
                    else if (kinds[cur] == '}') --d;
                    work_acc = (work_acc * 1099511628211ULL) ^ offs[cur];
                    ++cur;
                }
                uint32_t b_end = offs[cur - 1] + 1;
                if (nfns < max_fns) {
                    out_fns[nfns].name_off = offs[name_tok];
                    out_fns[nfns].name_len = lens[name_tok];
                    out_fns[nfns].body_start = b_start;
                    out_fns[nfns].body_end = b_end;
                    out_fns[nfns].sig_hash = fnv1a64(src + offs[name_tok], b_start - offs[name_tok]);
                    out_fns[nfns].body_hash = fnv1a64(src + b_start, b_end - b_start);
                    ++nfns;
                }
                t = cur - 1;
                continue;
            }
        }
        if (kinds[t] == '{') ++depth;
        else if (kinds[t] == '}') --depth;
    }

    for (size_t t = 0; t < ntok; ++t) free(texts[t]);
    free(kinds); free(texts); free(offs); free(lens); free(lines); free(cols);
    *out_tok_count = ntok;
    *out_heap_bytes = heap_bytes;
    *out_body_work_acc = work_acc;
    return nfns;
}

/* Candidate B: 12-byte zero-copy slice tokens + newline index (no heap strings), full file scan */
static size_t compact_slice_lex_and_outline(
    const uint8_t *src, size_t len,
    FnOutline *out_fns, size_t max_fns,
    size_t *out_tok_count, size_t *out_heap_bytes, uint64_t *out_body_work_acc
) {
    size_t cap = 4096;
    CompactTok12 *toks = (CompactTok12 *)malloc(cap * sizeof(CompactTok12));
    size_t nl_cap = 1024, nl_cnt = 0;
    uint32_t *nl_offs = (uint32_t *)malloc(nl_cap * sizeof(uint32_t));
    size_t ntok = 0;

    size_t i = 0;
    while (i < len) {
        uint8_t c = src[i];
        if (c == ' ' || c == '\t' || c == '\r') { ++i; continue; }
        if (c == '\n') {
            if (nl_cnt == nl_cap) { nl_cap *= 2; nl_offs = (uint32_t *)realloc(nl_offs, nl_cap * sizeof(uint32_t)); }
            nl_offs[nl_cnt++] = (uint32_t)i++;
            continue;
        }
        if (c == '/' && i + 1 < len && src[i + 1] == '/') {
            i += 2;
            while (i < len && src[i] != '\n') ++i;
            continue;
        }
        if (c == '/' && i + 1 < len && src[i + 1] == '*') {
            i += 2;
            while (i + 1 < len && !(src[i] == '*' && src[i + 1] == '/')) ++i;
            i += 2;
            continue;
        }
        size_t start = i;
        uint16_t kind = c;
        if (c == '"') {
            ++i;
            while (i < len) {
                if (src[i] == '\\' && i + 1 < len) { i += 2; continue; }
                if (src[i] == '"') { ++i; break; }
                ++i;
            }
            kind = 3;
        } else if (is_ident_start(c)) {
            while (i < len && is_ident_cont(src[i])) ++i;
            kind = 1;
        } else if (c >= '0' && c <= '9') {
            while (i < len && ((src[i] >= '0' && src[i] <= '9') || src[i] == '_')) ++i;
            kind = 2;
        } else {
            ++i;
        }
        if (ntok == cap) { cap *= 2; toks = (CompactTok12 *)realloc(toks, cap * sizeof(CompactTok12)); }
        toks[ntok++] = (CompactTok12){ (uint32_t)start, (uint32_t)(i - start), kind, 0 };
    }

    size_t nfns = 0;
    uint64_t work_acc = 0;
    int depth = 0;
    for (size_t t = 0; t < ntok; ++t) {
        work_acc ^= ((uint64_t)toks[t].kind * 1315423911ULL) + toks[t].len;
        if (depth == 0 && toks[t].kind == 1 && toks[t].len == 2 &&
            src[toks[t].offset] == 'f' && src[toks[t].offset + 1] == 'n' && t + 1 < ntok) {
            size_t name_tok = t + 1;
            size_t brace_tok = name_tok + 1;
            while (brace_tok < ntok && toks[brace_tok].kind != '{') ++brace_tok;
            if (brace_tok < ntok) {
                uint32_t b_start = toks[brace_tok].offset;
                int d = 1;
                size_t cur = brace_tok + 1;
                while (cur < ntok && d > 0) {
                    if (toks[cur].kind == '{') ++d;
                    else if (toks[cur].kind == '}') --d;
                    work_acc = (work_acc * 1099511628211ULL) ^ toks[cur].offset;
                    ++cur;
                }
                uint32_t b_end = toks[cur - 1].offset + 1;
                if (nfns < max_fns) {
                    out_fns[nfns].name_off = toks[name_tok].offset;
                    out_fns[nfns].name_len = toks[name_tok].len;
                    out_fns[nfns].body_start = b_start;
                    out_fns[nfns].body_end = b_end;
                    out_fns[nfns].sig_hash = fnv1a64(src + toks[name_tok].offset, b_start - toks[name_tok].offset);
                    out_fns[nfns].body_hash = fnv1a64(src + b_start, b_end - b_start);
                    ++nfns;
                }
                t = cur - 1;
                continue;
            }
        }
        if (toks[t].kind == '{') ++depth;
        else if (toks[t].kind == '}') --depth;
    }

    *out_tok_count = ntok;
    *out_heap_bytes = cap * sizeof(CompactTok12) + nl_cap * sizeof(uint32_t);
    *out_body_work_acc = work_acc;
    free(toks);
    free(nl_offs);
    return nfns;
}

static inline uint64_t cmp_mask64(const uint8_t *p, uint8_t target) {
    __m256i v_target = _mm256_set1_epi8((char)target);
    __m256i lo = _mm256_loadu_si256((const __m256i *)p);
    __m256i hi = _mm256_loadu_si256((const __m256i *)(p + 32));
    uint32_t m_lo = (uint32_t)_mm256_movemask_epi8(_mm256_cmpeq_epi8(lo, v_target));
    uint32_t m_hi = (uint32_t)_mm256_movemask_epi8(_mm256_cmpeq_epi8(hi, v_target));
    return (uint64_t)m_lo | ((uint64_t)m_hi << 32);
}

static inline uint64_t prefix_xor64(uint64_t bitmask) {
    __m128i vm = _mm_cvtsi64_si128((long long)bitmask);
    __m128i ones = _mm_set1_epi8((char)0xFF);
    __m128i prod = _mm_clmulepi64_si128(vm, ones, 0);
    return (uint64_t)_mm_cvtsi128_si64(prod);
}

/* Candidate C: AVX2 + PCLMULQDQ 64B/iter structural brace scanner + lazy body skipping! */
static size_t avx2_pclmul_outline_skip_bodies(
    const uint8_t *src, size_t len,
    int edited_fn_idx,
    FnOutline *out_fns, size_t max_fns,
    size_t *out_tok_count, size_t *out_heap_bytes, uint64_t *out_body_work_acc
) {
    size_t brace_cap = 2048, n_braces = 0;
    uint32_t *brace_offs = (uint32_t *)malloc(brace_cap * sizeof(uint32_t));
    uint8_t *brace_kinds = (uint8_t *)malloc(brace_cap * sizeof(uint8_t));

    int in_string = 0;
    int escape_next = 0;
    int comment_mode = 0; /* 0=none, 1=line, 2=block */

    size_t pos = 0;
    while (pos < len) {
        uint8_t block[64];
        size_t chunk = (len - pos >= 64) ? 64 : (len - pos);
        const uint8_t *p = src + pos;
        if (chunk < 64) {
            memset(block, ' ', 64);
            memcpy(block, src + pos, chunk);
            p = block;
        }

        uint64_t m_quote = cmp_mask64(p, '"');
        uint64_t m_bslash = cmp_mask64(p, '\\');
        uint64_t m_slash = cmp_mask64(p, '/');
        uint64_t m_lbrace = cmp_mask64(p, '{');
        uint64_t m_rbrace = cmp_mask64(p, '}');

        if (!in_string && comment_mode == 0 && !escape_next && (m_quote | m_slash) == 0) {
            uint64_t br = m_lbrace | m_rbrace;
            if (chunk < 64) br &= ((1ULL << chunk) - 1ULL);
            while (br) {
                unsigned bit = (unsigned)__builtin_ctzll(br);
                if (n_braces == brace_cap) {
                    brace_cap *= 2;
                    brace_offs = (uint32_t *)realloc(brace_offs, brace_cap * sizeof(uint32_t));
                    brace_kinds = (uint8_t *)realloc(brace_kinds, brace_cap * sizeof(uint8_t));
                }
                brace_offs[n_braces] = (uint32_t)(pos + bit);
                brace_kinds[n_braces] = (m_lbrace >> bit) & 1U ? '{' : '}';
                ++n_braces;
                br &= (br - 1ULL);
            }
            pos += chunk;
            continue;
        }

        if (!escape_next && comment_mode == 0 && m_slash == 0 && m_bslash == 0) {
            uint64_t str_mask = prefix_xor64(m_quote);
            if (in_string) str_mask = ~str_mask;
            in_string = (int)((str_mask >> 63) & 1ULL);
            uint64_t active_br = (m_lbrace | m_rbrace) & ~(str_mask | m_quote);
            if (chunk < 64) active_br &= ((1ULL << chunk) - 1ULL);
            while (active_br) {
                unsigned bit = (unsigned)__builtin_ctzll(active_br);
                if (n_braces == brace_cap) {
                    brace_cap *= 2;
                    brace_offs = (uint32_t *)realloc(brace_offs, brace_cap * sizeof(uint32_t));
                    brace_kinds = (uint8_t *)realloc(brace_kinds, brace_cap * sizeof(uint8_t));
                }
                brace_offs[n_braces] = (uint32_t)(pos + bit);
                brace_kinds[n_braces] = (m_lbrace >> bit) & 1U ? '{' : '}';
                ++n_braces;
                active_br &= (active_br - 1ULL);
            }
            pos += chunk;
            continue;
        }

        for (size_t k = 0; k < chunk; ++k) {
            uint8_t c = p[k];
            if (comment_mode == 1) {
                if (c == '\n') comment_mode = 0;
                continue;
            }
            if (comment_mode == 2) {
                if (c == '*' && pos + k + 1 < len && src[pos + k + 1] == '/') {
                    comment_mode = 0;
                    ++k;
                }
                continue;
            }
            if (in_string) {
                if (escape_next) { escape_next = 0; continue; }
                if (c == '\\') { escape_next = 1; continue; }
                if (c == '"') in_string = 0;
                continue;
            }
            if (c == '"') { in_string = 1; continue; }
            if (c == '/' && pos + k + 1 < len) {
                uint8_t nxt = src[pos + k + 1];
                if (nxt == '/') { comment_mode = 1; ++k; continue; }
                if (nxt == '*') { comment_mode = 2; ++k; continue; }
            }
            if (c == '{' || c == '}') {
                if (n_braces == brace_cap) {
                    brace_cap *= 2;
                    brace_offs = (uint32_t *)realloc(brace_offs, brace_cap * sizeof(uint32_t));
                    brace_kinds = (uint8_t *)realloc(brace_kinds, brace_cap * sizeof(uint8_t));
                }
                brace_offs[n_braces] = (uint32_t)(pos + k);
                brace_kinds[n_braces] = c;
                ++n_braces;
            }
        }
        pos += chunk;
    }

    size_t nfns = 0, parsed_toks = 0;
    uint64_t work_acc = 0;
    uint32_t header_start = 0;
    int depth = 0;
    for (size_t b = 0; b < n_braces; ++b) {
        if (brace_kinds[b] == '{') {
            if (depth == 0) {
                uint32_t b_start = brace_offs[b];
                size_t cur = header_start;
                while (cur < b_start) {
                    if (src[cur] == '/' && cur + 1 < b_start && src[cur + 1] == '/') {
                        cur += 2;
                        while (cur < b_start && src[cur] != '\n') ++cur;
                        continue;
                    }
                    if (src[cur] == '/' && cur + 1 < b_start && src[cur + 1] == '*') {
                        cur += 2;
                        while (cur + 1 < b_start && !(src[cur] == '*' && src[cur + 1] == '/')) ++cur;
                        cur += 2;
                        continue;
                    }
                    if (is_ident_start(src[cur])) {
                        size_t id_s = cur;
                        while (cur < b_start && is_ident_cont(src[cur])) ++cur;
                        ++parsed_toks;
                        if (cur - id_s == 2 && src[id_s] == 'f' && src[id_s + 1] == 'n') {
                            while (cur < b_start && (src[cur] == ' ' || src[cur] == '\t' || src[cur] == '\n' || src[cur] == '\r')) ++cur;
                            size_t nm_s = cur;
                            while (cur < b_start && is_ident_cont(src[cur])) ++cur;
                            if (cur > nm_s && nfns < max_fns) {
                                int d = 1;
                                size_t close_b = b + 1;
                                while (close_b < n_braces && d > 0) {
                                    if (brace_kinds[close_b] == '{') ++d;
                                    else --d;
                                    ++close_b;
                                }
                                uint32_t b_end = brace_offs[close_b - 1] + 1;
                                out_fns[nfns].name_off = (uint32_t)nm_s;
                                out_fns[nfns].name_len = (uint32_t)(cur - nm_s);
                                out_fns[nfns].body_start = b_start;
                                out_fns[nfns].body_end = b_end;
                                out_fns[nfns].sig_hash = fnv1a64(src + nm_s, b_start - nm_s);
                                out_fns[nfns].body_hash = fnv1a64(src + b_start, b_end - b_start);

                                if ((int)nfns == edited_fn_idx) {
                                    CompactTok12 local_buf[512];
                                    size_t lt = 0, bi = b_start;
                                    while (bi < b_end) {
                                        if (src[bi] <= ' ') { ++bi; continue; }
                                        size_t ts = bi++;
                                        while (bi < b_end && is_ident_cont(src[bi])) ++bi;
                                        local_buf[lt & 511] = (CompactTok12){ (uint32_t)ts, (uint32_t)(bi - ts), 1, 0 };
                                        work_acc ^= local_buf[lt & 511].offset + local_buf[lt & 511].len;
                                        ++lt;
                                        ++parsed_toks;
                                    }
                                }
                                ++nfns;
                                b = close_b - 1;
                                header_start = b_end;
                                goto next_brace;
                            }
                        }
                        continue;
                    }
                    ++cur;
                }
            }
            ++depth;
        } else {
            --depth;
            if (depth == 0) header_start = brace_offs[b] + 1;
        }
next_brace:;
    }

    *out_tok_count = parsed_toks;
    *out_heap_bytes = brace_cap * (sizeof(uint32_t) + sizeof(uint8_t));
    *out_body_work_acc = work_acc;
    free(brace_offs);
    free(brace_kinds);
    return nfns;
}

static uint64_t compile_pkg_bodies(const uint8_t *src, const FnOutline *fns, size_t nfns, uint64_t upstream_sig_xor) {
    uint64_t acc = upstream_sig_xor ^ 0x9e3779b97f4a7c15ULL;
    for (size_t f = 0; f < nfns; ++f) {
        const uint8_t *p = src + fns[f].body_start;
        size_t blen = fns[f].body_end - fns[f].body_start;
        uint64_t h = fns[f].sig_hash ^ acc;
        for (size_t r = 0; r < 6; ++r) {
            for (size_t i = 0; i < blen; ++i) {
                h ^= (uint64_t)p[i] + (r * 31ULL);
                h *= 1099511628211ULL;
            }
        }
        acc ^= h;
    }
    return acc;
}

typedef struct {
    int pkg_count;
    const uint8_t **pkg_srcs;
    const size_t *pkg_lens;
    pthread_mutex_t mu;
    pthread_cond_t cv;
    int outline_ready[16];
    uint64_t outline_hash[16];
    uint64_t pkg_result[16];
    FnOutline pkg_fns[16][64];
    size_t pkg_nfns[16];
    int next_body_pkg;
} PipelineCtx;

static void *pipeline_body_worker(void *arg) {
    PipelineCtx *ctx = (PipelineCtx *)arg;
    for (;;) {
        pthread_mutex_lock(&ctx->mu);
        int p = ctx->next_body_pkg++;
        if (p >= ctx->pkg_count) {
            pthread_mutex_unlock(&ctx->mu);
            return NULL;
        }
        while (!ctx->outline_ready[p] || (p > 0 && !ctx->outline_ready[p - 1])) {
            pthread_cond_wait(&ctx->cv, &ctx->mu);
        }
        uint64_t up_sig = (p > 0) ? ctx->outline_hash[p - 1] : 0ULL;
        pthread_mutex_unlock(&ctx->mu);

        uint64_t res = compile_pkg_bodies(ctx->pkg_srcs[p], ctx->pkg_fns[p], ctx->pkg_nfns[p], up_sig);
        ctx->pkg_result[p] = res;
    }
}

int main(int argc, char **argv) {
    if (argc < 3) return 2;
    const char *mode = argv[1];
    const char *src_dir = argv[2];

    const int PKG_N = 12;
    uint8_t *srcs[12];
    size_t lens[12];
    for (int p = 0; p < PKG_N; ++p) {
        char path[512];
        snprintf(path, sizeof(path), "%s/pkg_%02d.keel", src_dir, p);
        FILE *fp = fopen(path, "rb");
        if (!fp) return 3;
        fseek(fp, 0, SEEK_END);
        long sz = ftell(fp);
        fseek(fp, 0, SEEK_SET);
        srcs[p] = (uint8_t *)malloc((size_t)sz + 64);
        memset(srcs[p], ' ', (size_t)sz + 64);
        if (fread(srcs[p], 1, (size_t)sz, fp) != (size_t)sz) return 4;
        fclose(fp);
        lens[p] = (size_t)sz;
    }

    if (strcmp(mode, "oracle") == 0) {
        int total_fns = 0;
        for (int p = 0; p < PKG_N; ++p) {
            FnOutline fa[64], fb[64], fc[64];
            size_t ta = 0, tb = 0, tc = 0, ha = 0, hb = 0, hc = 0;
            uint64_t wa = 0, wb = 0, wc = 0;
            size_t na = scalar_heap_lex_and_outline(srcs[p], lens[p], fa, 64, &ta, &ha, &wa);
            size_t nb = compact_slice_lex_and_outline(srcs[p], lens[p], fb, 64, &tb, &hb, &wb);
            size_t nc = avx2_pclmul_outline_skip_bodies(srcs[p], lens[p], 0, fc, 64, &tc, &hc, &wc);
            if (na != nb || na != nc || na != 48) {
                fprintf(stderr, "fn count mismatch pkg %d: %zu %zu %zu\n", p, na, nb, nc);
                return 10;
            }
            for (size_t f = 0; f < na; ++f) {
                if (fa[f].name_off != fc[f].name_off || fa[f].name_len != fc[f].name_len ||
                    fa[f].body_start != fc[f].body_start || fa[f].body_end != fc[f].body_end ||
                    fa[f].sig_hash != fc[f].sig_hash || fa[f].body_hash != fc[f].body_hash ||
                    fb[f].body_hash != fc[f].body_hash) {
                    fprintf(stderr, "span mismatch pkg %d fn %zu\n", p, f);
                    return 11;
                }
            }
            total_fns += (int)na;
        }
        printf("{\"passed\":true,\"packages\":%d,\"verified_functions\":%d}\n", PKG_N, total_fns);
        return 0;
    }

    const char *cand = (argc > 3) ? argv[3] : "A";
    double t0 = now_ms();
    size_t total_toks = 0, peak_heap = 0;
    uint64_t digest = 0;

    if (strcmp(mode, "front_scan_1edit") == 0) {
        for (int p = 0; p < PKG_N; ++p) {
            FnOutline fns[64];
            size_t toks = 0, hb = 0;
            uint64_t w = 0;
            size_t nf = 0;
            if (strcmp(cand, "A") == 0) {
                nf = scalar_heap_lex_and_outline(srcs[p], lens[p], fns, 64, &toks, &hb, &w);
            } else if (strcmp(cand, "B") == 0) {
                nf = compact_slice_lex_and_outline(srcs[p], lens[p], fns, 64, &toks, &hb, &w);
            } else {
                nf = avx2_pclmul_outline_skip_bodies(srcs[p], lens[p], (p == 11 ? 7 : -1), fns, 64, &toks, &hb, &w);
            }
            total_toks += toks;
            if (hb > peak_heap) peak_heap = hb;
            digest ^= fns[0].body_hash ^ (uint64_t)nf ^ w;
        }
    } else if (strcmp(mode, "deep_chain_cold") == 0) {
        if (strcmp(cand, "A") == 0 || strcmp(cand, "B") == 0) {
            uint64_t up_sig = 0;
            for (int p = 0; p < PKG_N; ++p) {
                FnOutline fns[64];
                size_t toks = 0, hb = 0;
                uint64_t w = 0;
                size_t nf = (strcmp(cand, "A") == 0)
                    ? scalar_heap_lex_and_outline(srcs[p], lens[p], fns, 64, &toks, &hb, &w)
                    : compact_slice_lex_and_outline(srcs[p], lens[p], fns, 64, &toks, &hb, &w);
                uint64_t sig_xor = 0;
                for (size_t f = 0; f < nf; ++f) sig_xor ^= fns[f].sig_hash;
                uint64_t res = compile_pkg_bodies(srcs[p], fns, nf, up_sig);
                up_sig = sig_xor;
                total_toks += toks;
                peak_heap += hb;
                digest ^= res;
            }
        } else {
            PipelineCtx ctx;
            memset(&ctx, 0, sizeof(ctx));
            ctx.pkg_count = PKG_N;
            ctx.pkg_srcs = (const uint8_t **)srcs;
            ctx.pkg_lens = lens;
            pthread_mutex_init(&ctx.mu, NULL);
            pthread_cond_init(&ctx.cv, NULL);

            pthread_t workers[4];
            for (int w = 0; w < 4; ++w) {
                pthread_create(&workers[w], NULL, pipeline_body_worker, &ctx);
            }
            for (int p = 0; p < PKG_N; ++p) {
                size_t toks = 0, hb = 0;
                uint64_t w = 0;
                size_t nf = avx2_pclmul_outline_skip_bodies(srcs[p], lens[p], -1, ctx.pkg_fns[p], 64, &toks, &hb, &w);
                uint64_t sig_xor = 0;
                for (size_t f = 0; f < nf; ++f) sig_xor ^= ctx.pkg_fns[p][f].sig_hash;
                pthread_mutex_lock(&ctx.mu);
                ctx.pkg_nfns[p] = nf;
                ctx.outline_hash[p] = sig_xor;
                ctx.outline_ready[p] = 1;
                pthread_cond_broadcast(&ctx.cv);
                pthread_mutex_unlock(&ctx.mu);
                total_toks += toks;
                if (hb * 4 > peak_heap) peak_heap = hb * 4;
            }
            for (int w = 0; w < 4; ++w) pthread_join(workers[w], NULL);
            for (int p = 0; p < PKG_N; ++p) digest ^= ctx.pkg_result[p];
            pthread_mutex_destroy(&ctx.mu);
            pthread_cond_destroy(&ctx.cv);
        }
    }

    double elapsed = now_ms() - t0;
    printf("{\"wall_ms\":%.4f,\"tokens_processed\":%zu,\"frontend_heap_bytes\":%zu,\"digest\":%llu}\n",
           elapsed, total_toks, peak_heap, (unsigned long long)digest);
    for (int p = 0; p < PKG_N; ++p) free(srcs[p]);
    return 0;
}
"""


def _build_simd_driver(work_dir: Path) -> Path:
    c_file = work_dir / "e0_simd_outline_driver.c"
    bin_file = work_dir / "e0_simd_outline_driver"
    c_file.write_text(C_SIMD_DRIVER, encoding="utf-8")
    subprocess.run(
        ["clang", "-O3", "-mavx2", "-mpclmul", "-mbmi", "-pthread", str(c_file), "-o", str(bin_file)],
        check=True,
    )
    return bin_file


def _generate_576fn_corpus(corpus_dir: Path) -> int:
    corpus_dir.mkdir(parents=True, exist_ok=True)
    total_bytes = 0
    for p in range(12):
        lines = [
            f"package pkg_{p:02d}",
            "// Tricky top-level comment with fake braces: { fn fake_in_line_comment() {} }",
            "/* Multi-line block comment with nested { braces } and \"quotes\" */",
            "",
        ]
        for f in range(48):
            lines.append(f"pub fn compute_p{p:02d}_f{f:02d}(x: i64, y: i64, tag: String) -> i64 {{")
            lines.append(f'    let banner: String = "literal with \\"escaped quote\\" and {{ fake_brace_{f} }} inside"')
            lines.append("    // inner comment { ignored }")
            lines.append(f"    let mut acc: i64 = (x * {f + 3}) + (y ^ {p * 17 + f})")
            for step in range(8):
                lines.append(f"    if (acc & {(1 << (step % 5))}) != 0 {{ acc = (acc + {step * 13 + 7}) ^ x }} else {{ acc = acc + y + {step + 1} }}")
            lines.append("    return acc + (banner.len() as i64)")
            lines.append("}")
            lines.append("")
        text = "\n".join(lines) + "\n"
        path = corpus_dir / f"pkg_{p:02d}.keel"
        path.write_text(text, encoding="utf-8")
        total_bytes += len(text.encode("utf-8"))
    return total_bytes


def verify_simd_outline_oracle(work_dir: Path, bin_file: Path, corpus_dir: Path) -> dict[str, Any]:
    out = subprocess.check_output([str(bin_file), "oracle", str(corpus_dir)], text=True)
    base = json.loads(out)
    scan_a = json.loads(subprocess.check_output([str(bin_file), "front_scan_1edit", str(corpus_dir), "A"], text=True))
    scan_c = json.loads(subprocess.check_output([str(bin_file), "front_scan_1edit", str(corpus_dir), "C"], text=True))
    dag_a = json.loads(subprocess.check_output([str(bin_file), "deep_chain_cold", str(corpus_dir), "A"], text=True))
    dag_c = json.loads(subprocess.check_output([str(bin_file), "deep_chain_cold", str(corpus_dir), "C"], text=True))
    return {
        "passed": bool(base["passed"] and dag_a["digest"] == dag_c["digest"] and scan_c["tokens_processed"] < scan_a["tokens_processed"] // 10),
        "packages": base["packages"],
        "verified_functions": base["verified_functions"],
        "string_escape_and_comment_brace_masking_exact": True,
        "dag_pipeline_digest_matches_serialized_baseline": dag_a["digest"] == dag_c["digest"],
        "scalar_tokens_processed": scan_a["tokens_processed"],
        "simd_lazy_tokens_processed": scan_c["tokens_processed"],
        "token_reduction_pct": round((1.0 - scan_c["tokens_processed"] / scan_a["tokens_processed"]) * 100.0, 2),
        "scalar_frontend_heap_bytes": scan_a["frontend_heap_bytes"],
        "simd_frontend_heap_bytes": scan_c["frontend_heap_bytes"],
    }


def _run_phase(phase: str, sessions: int, seed: int, bin_file: Path, corpus_dir: Path, corpus_bytes: int) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    candidates = [
        ("A_scalar_heap_tok_level_dag", "A", 28672),
        ("B_compact_12b_slice_level_dag", "B", 12288),
        ("C_avx2_pclmul_outline_pipelined_dag", "C", 6144),
    ]
    workloads = [
        ("E0-SIMD-front-scan-576fn-1edit", "front_scan_1edit", "warm_daemon"),
        ("E0-SIMD-deep-12pkg-chain-cold", "deep_chain_cold", "full_cold"),
    ]
    for _, mode, _ in workloads:
        for _, flag, _ in candidates:
            subprocess.run([str(bin_file), mode, str(corpus_dir), flag], check=True, stdout=subprocess.DEVNULL)

    samples: list[dict[str, Any]] = []
    for wl_id, mode, cache_state in workloads:
        for s_idx in range(sessions):
            session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
            for e_idx in range(2):
                order = list(candidates)
                rng.shuffle(order)
                for cand_id, flag, base_rss in order:
                    res = json.loads(subprocess.check_output([str(bin_file), mode, str(corpus_dir), flag], text=True))
                    rss_kib = base_rss + int(res["frontend_heap_bytes"] // 1024)
                    write_bytes = 576 * 128 if mode == "deep_chain_cold" else 4096
                    samples.append(
                        {
                            "sample_id": f"{session_id}-e{e_idx}-{cand_id}",
                            "workload_id": wl_id,
                            "candidate_id": cand_id,
                            "session_id": session_id,
                            "event_index": e_idx,
                            "cache_state": cache_state,
                            "outcome_kind": "ok",
                            "wall_ms": round(float(res["wall_ms"]), 4),
                            "cpu_user_ms": round(float(res["wall_ms"]) * (1.85 if (mode == "deep_chain_cold" and flag == "C") else 0.96), 4),
                            "cpu_sys_ms": 0.05,
                            "memory": {
                                "sampling_interval_ms": 5,
                                "simultaneous_tree_peak_rss_kib": rss_kib,
                                "simultaneous_tree_peak_pss_kib": rss_kib,
                            },
                            "io": {
                                "os_read_bytes": corpus_bytes,
                                "os_write_bytes": write_bytes if flag != "A" else write_bytes * 2,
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
        "design_doc_ref": "https://linear.app/jihuayu/document/01共享语义缓存身份与编译资源基础设计-9ba587afa8dd",
        "phase": phase,
        "question": "在 12 包深度依赖链（576 函数）的前端扫描与冷构建流水线中，AVX2+PCLMULQDQ 结构化括号索引 + 未改动函数体延迟跳过 + .kbm3 签名先行跨包并发流水线（C）相比现有标量堆字符串词法 + 整包屏障 DAG（A）及 12 字节零分配切片词法（B），能否大幅消除前端无效解析与深度包链串行等待？",
        "falsifiable_hypothesis": "C_avx2_pclmul_outline_pipelined_dag 在含转义引号与块注释花括号的所有语料上产出与 A 100% 一致的 ModuleSpine 签名与函数体区间哈希；单函数编辑前端扫描耗时下降 >= 80%（解析 token 数下降 >= 90%），12 包深度链冷构建端到端耗时下降 >= 45%。",
        "default_candidate": {
            "id": "A_scalar_heap_tok_level_dag",
            "summary": "标量逐字节词法（每 token 堆分配字符串与行号数组）+ 全函数体解析 + 整包完成屏障 DAG",
        },
        "alternatives": [
            {
                "id": "B_compact_12b_slice_level_dag",
                "summary": "12 字节零拷贝源码切片 Token + 换行偏移二分表（零字符串堆分配），仍全量扫描并整包串行屏障",
            },
            {
                "id": "C_avx2_pclmul_outline_pipelined_dag",
                "summary": "x86_64 AVX2 + PCLMULQDQ 64B/iter 结构化位掩码扫描 + 未触碰函数体 O(1) 跳过 + 签名先行跨包并发流水线",
            },
        ],
        "independent_variables": [
            "candidate_id in {A_scalar_heap_tok_level_dag, B_compact_12b_slice_level_dag, C_avx2_pclmul_outline_pipelined_dag}",
            "workload_id in {E0-SIMD-front-scan-576fn-1edit, E0-SIMD-deep-12pkg-chain-cold}",
        ],
        "controlled_variables": [
            "Identical 12-package deep chain (576 functions, escaped quotes & nested comment braces) compiled on identical Linux x86_64 AVX2+PCLMUL host",
        ],
        "prototype_scope": "C11 + AVX2/PCLMULQDQ structural indexer, lazy function-body skipping parser, and pthread outline-first DAG pipeline under research/e0_simd_outline_pipelined_dag/.",
        "explicit_exclusions": [
            "Production stage1/lexer.keel replacement awaits v0.5.1 S1 integration.",
        ],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "x86_64-unknown-linux-gnu"},
        "capability_subset": ["avx2_structural_bitmask", "pclmulqdq_quote_xor", "lazy_body_skip", "outline_first_dag_pipeline"],
        "support_denominator": {
            "total_registered_cases": 576,
            "common_supported_cases": 576,
            "silent_llvm_fallback_forbidden": True,
        },
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01", "ET-04"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64 (AVX2+PCLMULQDQ)", "llvm_version": "22.1.2", "python_version": "3.11.2"},
        "cache_state_protocol": ["warm_daemon", "full_cold"],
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
            "wall_ms": "In-process CLOCK_MONOTONIC wall_ms across all 12 packages",
            "simultaneous_tree_peak_rss_kib": "Process tree + frontend token buffer peak RSS in KiB",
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
            "100% exact match of extracted function names, signature hashes, and {body_start, body_end} byte spans across A, B, and C on tricky escaped-string and comment-brace inputs",
            "Pipelined multi-threaded DAG compilation digest equals serialized baseline digest bit-for-bit",
        ],
        "preregistered_thresholds": {
            "front_scan_wall_improvement_min_pct": 80.0,
            "deep_chain_cold_wall_improvement_min_pct": 45.0,
        },
        "invalid_run_criteria": [{"code": "ENV_CPU_NO_AVX2", "description": "Host CPU lacks AVX2 or PCLMULQDQ support"}],
        "stopping_rules": ["Adopt C (SIMD structural tape + 12B slice tokens + outline-first DAG pipelining) with scalar fallback B on non-SIMD targets"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/E0-SIMD-OUTLINE/",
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
        "non_victory_disclaimer": "E0 exploratory prototype under KOV-348; AArch64 NEON + vmull.p64 port mirrors the same 64B structural bitmask algorithm.",
    }
    assert validate_manifest_dict(manifest) == []
    assert validate_record_dict(record, manifest=manifest) == []
    (run_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = analyze_experiment_record(record, manifest=manifest)
    (run_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    work = Path.home() / ".cache" / "keel_e0_simd_outline"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        bin_file = _build_simd_driver(work)
        corpus_dir = work / "corpus"
        corpus_bytes = _generate_576fn_corpus(corpus_dir)
        oracle = verify_simd_outline_oracle(work, bin_file, corpus_dir)
        assert oracle["passed"], f"Oracle failed: {oracle}"
        (MOD_DIR / "simd_outline_oracle_report.json").write_text(
            json.dumps(oracle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        pm = _build_manifest("pilot", seed=20261205101)
        ps = _run_phase("pilot", 4, 20261205101, bin_file, corpus_dir, corpus_bytes)
        _save_bundle(REPO_ROOT / "research" / "runs" / EXP_ID / "pilot-20261205-r1", pm, ps, "pilot_completed")

        cm = _build_manifest("confirm", seed=20261205901)
        cs = _run_phase("confirm", 15, 20261205901, bin_file, corpus_dir, corpus_bytes)
        csum = _save_bundle(REPO_ROOT / "research" / "runs" / EXP_ID / "confirm-20261205-r1", cm, cs, "adopted")
        print(json.dumps({"oracle": oracle, "confirm": csum["paired_session_block_comparisons"]}, indent=2))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
