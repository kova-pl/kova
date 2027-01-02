// Legacy keel_llvm_bridge_* forwarding shims strictly for materializing the
// pinned v0.5.0 portable bitcode seed (stage1_seed.bc -> kova-seed).
// Never linked into Stage-1 kova or libkova_llvm_bridge.

#include "llvm_bridge.h"

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#if defined(__GLIBC__)
extern int malloc_trim(size_t pad);
#endif
#if !defined(_MSC_VER) && !defined(__STDC_NO_ATOMICS__)
#include <stdatomic.h>
#define S_HAS_C11_ATOMICS 1
#else
#define S_HAS_C11_ATOMICS 0
#endif

/* -------------------------------------------------------------------------
 * Minimal CBPIR v1 wire mirror for v0.5.0 cold-seed compatibility.
 *
 * The frozen v0.5.0 seed predates 0.5.3's mandatory Kova-side type layout
 * trailer (`CBPIR_MOD_HAS_TYPE_LAYOUTS`), `CguAnalysisV1`, and `CAbiPlanV1`.
 * Stage-1+ compilers compute all three in Kova and call the fail-closed
 * `kova_llvm_bridge_cgu_set_c_abi_plan` / `kova_llvm_bridge_cgu_lower_pir_analyzed`
 * APIs directly. This shim bridges ONLY the legacy `keel_llvm_bridge_cgu_lower_pir`
 * entry point linked exclusively into `kova-seed`.
 * ------------------------------------------------------------------------- */

#define S_CBPIR_NONE UINT32_C(0xFFFFFFFF)

enum {
    S_CBPIR_MAGIC = 0x52504243u,
    S_CBPIR_VERSION = 1u,
    S_CBPIR_HEADER_SIZE = 64u,
    S_CBPIR_SECTION_COUNT = 14u,
    S_CBPIR_PAYLOAD_OFFSET = 64u + 14u * 24u,
    S_CBPIR_TYLAYOUT_MAGIC = 0x54594c43u,
    S_CBPIR_TYLAYOUT_VERSION = 1u,
    S_CBPIR_TYLAYOUT_FOOTER_WORDS = 8u,

    S_MOD_HAS_TYPE_LAYOUTS = 1u << 5,

    S_TY_INVALID = 0u,
    S_TY_VOID = 1u,
    S_TY_BOOL = 2u,
    S_TY_I8 = 3u,
    S_TY_I16 = 4u,
    S_TY_I32 = 5u,
    S_TY_I64 = 6u,
    S_TY_I128 = 7u,
    S_TY_U8 = 8u,
    S_TY_U16 = 9u,
    S_TY_U32 = 10u,
    S_TY_U64 = 11u,
    S_TY_U128 = 12u,
    S_TY_ISIZE = 13u,
    S_TY_USIZE = 14u,
    S_TY_F32 = 15u,
    S_TY_F64 = 16u,
    S_TY_CHAR = 17u,
    S_TY_STRING = 18u,
    S_TY_BYTES = 19u,
    S_TY_MEM = 20u,
    S_TY_INTERNAL_ERROR = 21u,
    S_TY_UNKNOWN = 22u,
    S_TY_STRUCT = 23u,
    S_TY_ENUM = 24u,
    S_TY_OPT = 25u,
    S_TY_RES = 26u,
    S_TY_ERRUNION = 27u,
    S_TY_ARRAY = 28u,
    S_TY_SLICE = 29u,
    S_TY_SLICE_MUT = 30u,
    S_TY_PTR = 31u,
    S_TY_PTR_MUT = 32u,
    S_TY_REF = 33u,
    S_TY_FNPTR = 34u,
    S_TY_CLOSURE = 35u,
    S_TY_DYN = 36u,
    S_TY_TRAIT = 37u,
    S_TY_COUNT = 38u,

    S_TYF_PACKED = 1u << 0,
    S_TYF_STRUCT_C = 1u << 1,
    S_TYF_TRANSPARENT = 1u << 2,
    S_TYF_EXPLICIT_TAG = 1u << 6,
    S_TYF_C_ABI = 1u << 7,

    S_TLF_CUSTOM = 1u << 0,
    S_TLF_REORDERED = 1u << 1,
    S_TLF_PACKED = 1u << 2,
    S_TLF_TRANSPARENT = 1u << 3,
    S_TLF_NICHE_OPT = 1u << 4,
    S_TLF_NULLABLE_OPT = 1u << 5,
    S_TLF_SRET_AGG = 1u << 6,

    S_FLF_OMITTED_ZST = 1u << 0,
    S_FLF_TRAP_MESSAGE = 1u << 1,
    S_FLF_EXPLICIT_ALIGN = 1u << 2,
    S_FLF_ALIGN_SHIFT = 16u,

    S_GLOBAL_VTABLE = 1u,

    S_FN_EXTERN = 1u << 0,
    S_FN_IMPORTED = 1u << 1,
    S_FN_MAY_SUSPEND = 1u << 3,
    S_FN_PINNED = 1u << 6,
    S_FN_WEAK_ODR = 1u << 10,
    S_FN_IS_PUB = 1u << 17,
    S_FN_SL_ENTRY = 1u << 21,

    S_OP_BLOCK = 1u,
    S_OP_PARAM = 2u,
    S_OP_CALL = 13u,
    S_OP_JUMP = 18u,
    S_OP_PHI = 22u,
    S_OP_ADDRESS_OF = 25u,
    S_OP_CALL_RESOLVED = 26u,
    S_OP_MUST_TAIL_CALL = 68u,
    S_OP_CLOSURE = 91u,
    S_OP_FN_ADDR = 92u,
    S_OP_SPAWN_CLOSURE = 94u,

    S_IF_AUX_A = 1u << 14,
    S_XTAG_SYM = 4u,
    S_XTAG_BINDING = 6u
};

typedef struct {
    uint32_t magic;
    uint16_t version;
    uint16_t header_size;
    uint64_t total_size;
    uint64_t dir_offset;
    uint32_t section_count;
    uint32_t module_flags;
    uint32_t pkg_name_sym;
    uint32_t entry_fn_id;
    uint8_t blake3[24];
} s_cbpir_header;

typedef struct {
    uint32_t kind;
    uint32_t stride;
    uint64_t offset;
    uint64_t count;
} s_cbpir_dir;

typedef struct {
    uint32_t str_off;
    uint32_t str_len;
    uint64_t hash;
} s_cbpir_sym;

typedef struct {
    uint8_t kind;
    uint8_t flags;
    uint16_t tag_bits;
    uint32_t align;
    uint32_t name_sym;
    uint32_t pkg_fp_sym;
    uint32_t first;
    uint32_t second;
    uint32_t extra_start;
    uint32_t extra_len;
} s_cbpir_type;

typedef struct {
    uint32_t name_sym;
    uint32_t type_id;
    uint32_t align;
    uint32_t flags;
} s_cbpir_field;

typedef struct {
    uint32_t name_sym;
    uint32_t params_start;
    uint32_t params_len;
    uint32_t tag;
} s_cbpir_variant;

typedef struct {
    uint8_t kind;
    uint8_t flags;
    uint16_t pad;
    uint32_t name_sym;
    uint32_t target_sym;
    uint32_t type_id;
    uint32_t extra_start;
    uint32_t extra_len;
    uint64_t context_id;
} s_cbpir_global;

typedef struct {
    uint32_t name_sym;
    uint32_t link_sym;
    uint32_t export_sym;
    uint32_t ret_type;
    uint32_t params_start;
    uint32_t params_len;
    uint32_t decl_span;
    uint32_t tls_dtor_fn;
    uint32_t flags;
    uint32_t pod_index;
    uint64_t effect_mask;
} s_cbpir_func;

typedef struct {
    uint32_t fn_id;
    uint32_t blocks_start;
    uint32_t blocks_len;
    uint32_t insts_start;
    uint32_t insts_len;
    uint32_t spans_start;
    uint32_t spans_len;
    uint32_t scopes_start;
    uint32_t scopes_len;
    uint32_t decl_span_id;
    uint32_t entry_block;
    uint32_t reserved;
} s_cbpir_pod;

typedef struct {
    uint16_t opcode;
    uint16_t flags;
    uint32_t result_id;
    uint32_t type_id;
    uint32_t op0;
    uint32_t op1;
    uint32_t op2;
    uint32_t span_id;
    uint32_t scope_id;
} s_cbpir_inst;

typedef struct {
    uint64_t bits_or_off;
    uint32_t len_or_hi;
    uint32_t type_id;
} s_cbpir_const;

typedef struct {
    uint64_t size;
    uint32_t align;
    uint32_t layout_flags;
    uint32_t payload_or_fields_start;
    uint32_t payload_or_fields_len;
} s_type_layout;

typedef struct {
    uint32_t decl_index;
    uint32_t byte_offset;
    uint32_t size;
    uint32_t flags;
} s_field_layout;

typedef struct {
    const uint8_t* blob;
    size_t size;
    const s_cbpir_header* hdr;
    const s_cbpir_dir* dirs;
    const char* strtab;
    uint32_t strtab_len;
    const s_cbpir_sym* syms;
    uint32_t sym_count;
    const s_cbpir_type* types;
    uint32_t type_count;
    const s_cbpir_field* fields;
    uint32_t field_count;
    const s_cbpir_variant* variants;
    uint32_t variant_count;
    const s_cbpir_global* globals;
    uint32_t global_count;
    const s_cbpir_func* funcs;
    uint32_t func_count;
    const s_cbpir_pod* pods;
    uint32_t pod_count;
    const s_cbpir_inst* insts;
    uint32_t inst_count;
    const uint32_t* extra_u32;
    uint32_t extra_count;
    const s_cbpir_const* consts;
    uint32_t const_count;
} s_view;

static void s_set_err(kova_llvm_bridge_error* error, const char* msg) {
    if (!error) return;
    snprintf(error->message, sizeof(error->message), "%s", msg ? msg : "seed compat error");
}

static uint64_t s_align8(uint64_t v) { return (v + 7u) & ~UINT64_C(7); }

static uint64_t s_align_up(uint64_t v, uint64_t al) {
    if (al <= 1u) return v;
    uint64_t r = v % al;
    return r == 0u ? v : v + (al - r);
}

static int s_is_pow2_align(uint32_t a) {
    return a >= 1u && a <= 4096u && (a & (a - 1u)) == 0u;
}

static uint64_t s_enum_tag_bytes(uint16_t b) {
    if (b == 8u) return 1u;
    if (b == 16u) return 2u;
    if (b == 64u) return 8u;
    return 4u;
}

static const char* s_sym_ptr(const s_view* v, uint32_t sid, uint32_t* out_len) {
    if (sid >= v->sym_count) {
        if (out_len) *out_len = 0;
        return "";
    }
    const s_cbpir_sym* sym = &v->syms[sid];
    if ((uint64_t)sym->str_off + sym->str_len > v->strtab_len) {
        if (out_len) *out_len = 0;
        return "";
    }
    if (out_len) *out_len = sym->str_len;
    return v->strtab + sym->str_off;
}

static int s_str_eq(const char* a, uint32_t alen, const char* lit) {
    size_t blen = strlen(lit);
    return alen == blen && (alen == 0 || memcmp(a, lit, alen) == 0);
}

static int s_str_starts(const char* a, uint32_t alen, const char* pref) {
    size_t plen = strlen(pref);
    return alen >= plen && memcmp(a, pref, plen) == 0;
}

static int s_str_contains(const char* a, uint32_t alen, const char* sub) {
    size_t slen = strlen(sub);
    if (slen == 0 || alen < slen) return 0;
    for (size_t i = 0; i + slen <= alen; ++i) {
        if (memcmp(a + i, sub, slen) == 0) return 1;
    }
    return 0;
}

static int s_parse_view(const uint8_t* blob, size_t size, s_view* out) {
    memset(out, 0, sizeof(*out));
    if (!blob || size < S_CBPIR_PAYLOAD_OFFSET || (size & 7u) != 0u) return 0;
    const s_cbpir_header* hdr = (const s_cbpir_header*)blob;
    if (hdr->magic != S_CBPIR_MAGIC || hdr->version != S_CBPIR_VERSION ||
        hdr->header_size != S_CBPIR_HEADER_SIZE || hdr->section_count != S_CBPIR_SECTION_COUNT ||
        hdr->dir_offset != S_CBPIR_HEADER_SIZE || hdr->total_size != (uint64_t)size) {
        return 0;
    }
    const s_cbpir_dir* dirs = (const s_cbpir_dir*)(blob + S_CBPIR_HEADER_SIZE);
    for (uint32_t i = 0; i < S_CBPIR_SECTION_COUNT; ++i) {
        if (dirs[i].offset > size || dirs[i].count > (size - dirs[i].offset) / (dirs[i].stride ? dirs[i].stride : 1u))
            return 0;
    }
    out->blob = blob;
    out->size = size;
    out->hdr = hdr;
    out->dirs = dirs;
    out->strtab = (const char*)(blob + dirs[0].offset);
    out->strtab_len = (uint32_t)dirs[0].count;
    out->syms = (const s_cbpir_sym*)(blob + dirs[1].offset);
    out->sym_count = (uint32_t)dirs[1].count;
    out->types = (const s_cbpir_type*)(blob + dirs[2].offset);
    out->type_count = (uint32_t)dirs[2].count;
    out->fields = (const s_cbpir_field*)(blob + dirs[3].offset);
    out->field_count = (uint32_t)dirs[3].count;
    out->variants = (const s_cbpir_variant*)(blob + dirs[4].offset);
    out->variant_count = (uint32_t)dirs[4].count;
    out->globals = (const s_cbpir_global*)(blob + dirs[5].offset);
    out->global_count = (uint32_t)dirs[5].count;
    out->funcs = (const s_cbpir_func*)(blob + dirs[6].offset);
    out->func_count = (uint32_t)dirs[6].count;
    out->pods = (const s_cbpir_pod*)(blob + dirs[7].offset);
    out->pod_count = (uint32_t)dirs[7].count;
    out->insts = (const s_cbpir_inst*)(blob + dirs[9].offset);
    out->inst_count = (uint32_t)dirs[9].count;
    out->extra_u32 = (const uint32_t*)(blob + dirs[10].offset);
    out->extra_count = (uint32_t)dirs[10].count;
    out->consts = (const s_cbpir_const*)(blob + dirs[11].offset);
    out->const_count = (uint32_t)dirs[11].count;
    return 1;
}

/* -------------------------------------------------------------------------
 * 1. CBPIR Type Layout Computation (mirror of compiler/pir/cbpir_format.kova)
 * ------------------------------------------------------------------------- */

typedef struct {
    const s_view* v;
    uint64_t ptr_bytes;
    uint8_t* done;
    s_type_layout* layouts;
    s_field_layout* fl;
    uint32_t fl_len;
    uint32_t fl_cap;
} s_layout_calc;

static int s_fl_push(s_layout_calc* c, s_field_layout item) {
    if (c->fl_len >= c->fl_cap) {
        uint32_t ncap = c->fl_cap ? c->fl_cap * 2u : 64u;
        s_field_layout* np = (s_field_layout*)realloc(c->fl, (size_t)ncap * sizeof(s_field_layout));
        if (!np) return 0;
        c->fl = np;
        c->fl_cap = ncap;
    }
    c->fl[c->fl_len++] = item;
    return 1;
}

static int s_is_void_ty(const s_view* v, uint32_t tid) {
    return tid == S_CBPIR_NONE || (tid < v->type_count && v->types[tid].kind == S_TY_VOID);
}

static int s_is_text_ty(const s_view* v, uint32_t tid) {
    return tid < v->type_count && (v->types[tid].kind == S_TY_STRING || v->types[tid].kind == S_TY_BYTES);
}

static int s_is_niche_opt(const s_cbpir_type* t) {
    return t->kind == S_TY_OPT && t->tag_bits >= 1u && t->tag_bits <= 5u;
}

static int s_is_nullable_opt(const s_view* v, const s_cbpir_type* t) {
    if (t->kind != S_TY_OPT || t->first >= v->type_count) return 0;
    uint8_t ik = v->types[t->first].kind;
    return ik == S_TY_REF || ik == S_TY_DYN;
}

static int s_compute_sret_agg(const s_layout_calc* c, uint32_t tid, unsigned depth) {
    if (depth > 64u || tid >= c->v->type_count) return 0;
    const s_cbpir_type* t = &c->v->types[tid];
    if (t->kind == S_TY_STRUCT && (t->flags & S_TYF_TRANSPARENT) != 0u) {
        if ((uint64_t)t->extra_start + t->extra_len > c->v->field_count) return 0;
        for (uint32_t i = 0; i < t->extra_len; ++i) {
            uint32_t ftid = c->v->fields[t->extra_start + i].type_id;
            if (ftid < c->v->type_count && c->layouts[ftid].size != 0u)
                return s_compute_sret_agg(c, ftid, depth + 1u);
        }
        return 0;
    }
    if (t->kind == S_TY_STRUCT || t->kind == S_TY_ARRAY || t->kind == S_TY_ENUM || t->kind == S_TY_RES)
        return 1;
    if (t->kind != S_TY_OPT) return 0;
    const s_cbpir_type* inner = (t->first < c->v->type_count) ? &c->v->types[t->first] : NULL;
    if (inner && (inner->kind == S_TY_REF || inner->kind == S_TY_DYN)) return 0;
    return (t->tag_bits >= 1u && t->tag_bits <= 5u) ? (inner && inner->kind == S_TY_STRUCT) : 1;
}

typedef struct {
    uint32_t decl_idx;
    uint64_t size;
    uint32_t eff_align;
    uint32_t requested;
    uint8_t omitted_zst;
    uint8_t trap_message;
} s_fl_entry;

static uint32_t s_effective_struct_align(const s_cbpir_type* t) {
    /* v0.5.0 kova_hir_resolve.kova defaulted every struct without explicit
     * align to 8, including @repr(.c)/@repr(.packed)/@repr(.transparent).
     * 0.5.3 fixed this to 0 so natural field alignment governs C ABI layout
     * (e.g. CAbiPieceV1 = 12B align 4, not 16B align 8). */
    if ((t->flags & (S_TYF_STRUCT_C | S_TYF_PACKED | S_TYF_TRANSPARENT)) != 0u &&
        t->align == 8u) {
        return 0u;
    }
    return t->align;
}

static int s_cl_compute(s_layout_calc* c, uint32_t tid, unsigned depth);

static int s_cl_payload(s_layout_calc* c, uint32_t tid, unsigned depth, uint64_t* out_sz, uint32_t* out_al) {
    if (s_is_void_ty(c->v, tid)) {
        *out_sz = 1u;
        *out_al = 1u;
        return 1;
    }
    if (!s_cl_compute(c, tid, depth)) return 0;
    *out_sz = c->layouts[tid].size;
    *out_al = c->layouts[tid].align;
    return 1;
}

static int s_cl_compute(s_layout_calc* c, uint32_t tid, unsigned depth) {
    if (tid >= c->v->type_count || depth > 128u) return 0;
    if (c->done[tid] == 2u) return 1;
    if (c->done[tid] == 1u) return 0;
    c->done[tid] = 1u;

    const s_view* v = c->v;
    const s_cbpir_type* t = &v->types[tid];
    uint8_t k = t->kind;
    uint64_t sz = 0u;
    uint32_t al = 1u;
    uint32_t lflags = 0u;
    uint32_t p0 = 0u;
    uint32_t p1 = 0u;

    switch (k) {
    case S_TY_VOID: sz = 0u; al = 1u; break;
    case S_TY_BOOL:
    case S_TY_I8:
    case S_TY_U8: sz = 1u; al = 1u; break;
    case S_TY_I16:
    case S_TY_U16: sz = 2u; al = 2u; break;
    case S_TY_I32:
    case S_TY_U32:
    case S_TY_CHAR:
    case S_TY_F32: sz = 4u; al = 4u; break;
    case S_TY_I64:
    case S_TY_U64:
    case S_TY_F64: sz = 8u; al = 8u; break;
    case S_TY_I128:
    case S_TY_U128: sz = 16u; al = 16u; break;
    case S_TY_ISIZE:
    case S_TY_USIZE:
    case S_TY_MEM:
    case S_TY_PTR:
    case S_TY_PTR_MUT:
    case S_TY_REF:
    case S_TY_FNPTR:
    case S_TY_INTERNAL_ERROR:
    case S_TY_UNKNOWN:
    case S_TY_TRAIT:
        sz = c->ptr_bytes;
        al = (uint32_t)c->ptr_bytes;
        break;
    case S_TY_STRING:
    case S_TY_BYTES:
        sz = 24u;
        al = 8u;
        break;
    case S_TY_DYN:
    case S_TY_CLOSURE:
    case S_TY_SLICE:
    case S_TY_SLICE_MUT:
        sz = c->ptr_bytes * 2u;
        al = (uint32_t)c->ptr_bytes;
        break;
    case S_TY_ARRAY: {
        uint64_t esz = 0u;
        uint32_t eal = 1u;
        if (!s_cl_payload(c, t->first, depth + 1u, &esz, &eal)) return 0;
        uint64_t count = 0u;
        if (t->second != S_CBPIR_NONE) {
            if (t->second >= v->const_count) return 0;
            count = v->consts[t->second].bits_or_off;
        }
        sz = esz * count;
        al = eal;
        break;
    }
    case S_TY_OPT: {
        if (s_is_niche_opt(t)) {
            if (t->first >= v->type_count) return 0;
            const s_cbpir_type* it = &v->types[t->first];
            if (it->kind == S_TY_BOOL) {
                sz = 1u;
                al = 1u;
            } else if (it->kind == S_TY_ENUM) {
                sz = s_enum_tag_bytes(it->tag_bits);
                al = (uint32_t)sz;
            } else {
                if (!s_cl_compute(c, t->first, depth + 1u)) return 0;
                sz = c->layouts[t->first].size;
                al = c->layouts[t->first].align;
            }
            lflags |= S_TLF_NICHE_OPT;
        } else if (s_is_nullable_opt(v, t)) {
            if (!s_cl_compute(c, t->first, depth + 1u)) return 0;
            sz = c->layouts[t->first].size;
            al = c->layouts[t->first].align;
            lflags |= S_TLF_NULLABLE_OPT;
        } else {
            uint64_t psz = 0u;
            uint32_t pal = 1u;
            if (!s_cl_payload(c, t->first, depth + 1u, &psz, &pal)) return 0;
            al = pal > 1u ? pal : 1u;
            uint64_t poff = s_align_up(1u, al);
            sz = s_align_up(poff + psz, al);
            p0 = (uint32_t)poff;
        }
        break;
    }
    case S_TY_RES: {
        uint64_t oksz = 0u, ersz = 0u;
        uint32_t okal = 1u, eral = 1u;
        if (!s_cl_payload(c, t->first, depth + 1u, &oksz, &okal)) return 0;
        if (!s_cl_payload(c, t->second, depth + 1u, &ersz, &eral)) return 0;
        uint64_t ok_off = s_align_up(1u, okal);
        uint64_t err_off = s_align_up(ok_off + oksz, eral);
        al = okal > eral ? okal : eral;
        if (al < 1u) al = 1u;
        sz = s_align_up(err_off + ersz, al);
        p0 = (uint32_t)ok_off;
        p1 = (uint32_t)err_off;
        break;
    }
    case S_TY_ERRUNION: {
        if ((uint64_t)t->extra_start + t->extra_len > v->extra_count) return 0;
        uint64_t cap = 40u;
        for (uint32_t i = 0; i < t->extra_len; ++i) {
            uint32_t mtid = v->extra_u32[t->extra_start + i];
            if (!s_cl_compute(c, mtid, depth + 1u)) return 0;
            if (c->layouts[mtid].size > cap) cap = c->layouts[mtid].size;
        }
        al = 4u;
        sz = s_align_up(4u + cap, 4u);
        p0 = (uint32_t)cap;
        break;
    }
    case S_TY_ENUM: {
        if ((uint64_t)t->extra_start + t->extra_len > v->variant_count) return 0;
        if (t->align > 1u && !s_is_pow2_align(t->align)) return 0;
        uint64_t cap = (t->tag_bits == 0u) ? 32u : 0u;
        for (uint32_t vi = 0; vi < t->extra_len; ++vi) {
            const s_cbpir_variant* var = &v->variants[t->extra_start + vi];
            if ((uint64_t)var->params_start + var->params_len > v->field_count) return 0;
            uint64_t vsize = 0u;
            for (uint32_t pi = 0; pi < var->params_len; ++pi) {
                uint32_t ptid = v->fields[var->params_start + pi].type_id;
                uint64_t psz = 0u;
                if (ptid != S_CBPIR_NONE) {
                    if (!s_cl_compute(c, ptid, depth + 1u)) return 0;
                    psz = c->layouts[ptid].size;
                }
                uint64_t item = psz > 8u ? psz : 8u;
                vsize += s_align_up(item, 8u);
            }
            if (vsize > cap) cap = vsize;
        }
        uint64_t tag_sz = s_enum_tag_bytes(t->tag_bits);
        uint32_t tag_al = (uint32_t)tag_sz;
        al = (t->align > tag_al) ? t->align : tag_al;
        sz = s_align_up(tag_sz + cap, al);
        p0 = (uint32_t)cap;
        break;
    }
    case S_TY_STRUCT: {
        uint32_t flen = t->extra_len;
        if ((uint64_t)t->extra_start + flen > v->field_count) return 0;
        int transparent = (t->flags & S_TYF_TRANSPARENT) != 0u;
        int packed = !transparent && ((t->flags & S_TYF_PACKED) != 0u);
        uint32_t eff_talign = s_effective_struct_align(t);
        if (!transparent && eff_talign > 0u && !s_is_pow2_align(eff_talign)) return 0;
        if (transparent) lflags |= S_TLF_TRANSPARENT;
        if (packed) lflags |= S_TLF_PACKED;
        uint32_t type_align = (!transparent && eff_talign > 0u) ? eff_talign : 1u;
        uint32_t nlen = 0;
        const char* name = s_sym_ptr(v, t->name_sym, &nlen);
        int is_trap = s_str_eq(name, nlen, "$isolate.native_trap");
        uint8_t fixed_mask = S_TYF_PACKED | S_TYF_STRUCT_C | S_TYF_TRANSPARENT | S_TYF_EXPLICIT_TAG;
        int reorder = ((t->flags & fixed_mask) == 0u) && flen > 1u && !s_str_starts(name, nlen, "$tuple_");

        s_fl_entry* order = flen ? (s_fl_entry*)calloc(flen, sizeof(s_fl_entry)) : NULL;
        if (flen && !order) return 0;
        int custom = packed && type_align > 1u;
        for (uint32_t fi = 0; fi < flen; ++fi) {
            const s_cbpir_field* fld = &v->fields[t->extra_start + fi];
            if (!transparent && fld->align != 0u && !s_is_pow2_align(fld->align)) {
                free(order);
                return 0;
            }
            uint32_t fnlen = 0;
            const char* fname = s_sym_ptr(v, fld->name_sym, &fnlen);
            int is_msg = is_trap && s_str_eq(fname, fnlen, "message") && s_is_text_ty(v, fld->type_id);
            uint64_t fsz = 0u;
            uint32_t fal = 1u;
            if (is_msg) {
                fsz = c->ptr_bytes;
                fal = (uint32_t)c->ptr_bytes;
            } else if (s_is_void_ty(v, fld->type_id)) {
                fsz = transparent ? 0u : 1u;
                fal = 1u;
            } else {
                if (!s_cl_compute(c, fld->type_id, depth + 1u)) {
                    free(order);
                    return 0;
                }
                fsz = c->layouts[fld->type_id].size;
                fal = c->layouts[fld->type_id].align;
            }
            uint32_t requested = (!transparent && fld->align != 0u) ? fld->align : 1u;
            if (requested > 1u) custom = 1;
            uint32_t nat_al = (transparent && fsz == 0u) ? 1u : fal;
            if (packed) nat_al = 1u;
            uint32_t eff_al = (requested > nat_al) ? requested : nat_al;
            s_fl_entry entry;
            entry.decl_idx = fi;
            entry.size = fsz;
            entry.eff_align = eff_al;
            entry.requested = requested;
            entry.omitted_zst = (uint8_t)(transparent && fsz == 0u);
            entry.trap_message = (uint8_t)is_msg;
            order[fi] = entry;
            if (reorder) {
                uint32_t j = fi;
                while (j > 0u && order[j - 1u].eff_align < eff_al) {
                    order[j] = order[j - 1u];
                    --j;
                }
                if (j != fi) order[j] = entry;
            }
        }
        if (custom) lflags |= S_TLF_CUSTOM;
        uint64_t cursor = 0u;
        uint32_t max_align = type_align;
        int reordered = 0;
        uint32_t fl_start = c->fl_len;
        for (uint32_t oi = 0; oi < flen; ++oi) {
            s_fl_entry e = order[oi];
            if (e.decl_idx != oi) reordered = 1;
            uint32_t flf = e.eff_align << S_FLF_ALIGN_SHIFT;
            if (e.requested > 1u) flf |= S_FLF_EXPLICIT_ALIGN;
            if (e.trap_message) flf |= S_FLF_TRAP_MESSAGE;
            uint64_t off = 0u;
            if (e.omitted_zst) {
                flf |= S_FLF_OMITTED_ZST;
            } else {
                off = s_align_up(cursor, e.eff_align);
                cursor = off + e.size;
                if (e.eff_align > max_align) max_align = e.eff_align;
            }
            s_field_layout fl_row;
            fl_row.decl_index = e.decl_idx;
            fl_row.byte_offset = (uint32_t)off;
            fl_row.size = (uint32_t)e.size;
            fl_row.flags = flf;
            if (!s_fl_push(c, fl_row)) {
                free(order);
                return 0;
            }
        }
        free(order);
        if (reordered) lflags |= S_TLF_REORDERED;
        al = max_align;
        sz = s_align_up(cursor, al);
        p0 = fl_start;
        p1 = flen;
        break;
    }
    default:
        return 0;
    }

    c->layouts[tid].size = sz;
    c->layouts[tid].align = al;
    c->layouts[tid].layout_flags = lflags;
    c->layouts[tid].payload_or_fields_start = p0;
    c->layouts[tid].payload_or_fields_len = p1;
    if (s_compute_sret_agg(c, tid, depth)) {
        c->layouts[tid].layout_flags |= S_TLF_SRET_AGG;
    }
    c->done[tid] = 2u;
    return 1;
}

static int s_build_layout_calc(const s_view* v, uint64_t ptr_bytes, s_layout_calc* out) {
    memset(out, 0, sizeof(*out));
    out->v = v;
    out->ptr_bytes = ptr_bytes;
    uint32_t tc = v->type_count;
    out->done = (uint8_t*)calloc(tc ? tc : 1u, 1u);
    out->layouts = (s_type_layout*)calloc(tc ? tc : 1u, sizeof(s_type_layout));
    if (!out->done || !out->layouts) return 0;
    for (uint32_t i = 0; i < tc; ++i) out->layouts[i].align = 1u;
    for (uint32_t i = 0; i < tc; ++i) {
        if (!s_cl_compute(out, i, 0u)) return 0;
    }
    return 1;
}

static void s_free_layout_calc(s_layout_calc* c) {
    free(c->done);
    free(c->layouts);
    free(c->fl);
    memset(c, 0, sizeof(*c));
}

static int s_upgrade_blob_with_layouts(
    const s_view* v,
    const s_layout_calc* c64,
    const s_layout_calc* c32,
    uint8_t** out_blob,
    size_t* out_size) {
    uint32_t tc = v->type_count;
    if (tc == 0u || (v->hdr->module_flags & S_MOD_HAS_TYPE_LAYOUTS) != 0u) {
        *out_blob = NULL;
        *out_size = 0u;
        return 1;
    }
    uint32_t base_extra = v->extra_count;
    uint32_t s64 = base_extra;
    uint32_t w64 = tc * 6u + c64->fl_len * 4u;
    uint32_t s32 = s64 + w64;
    uint32_t w32 = tc * 6u + c32->fl_len * 4u;
    uint32_t add_words = w64 + w32 + S_CBPIR_TYLAYOUT_FOOTER_WORDS;
    uint32_t new_extra_count = base_extra + add_words;

    s_cbpir_dir new_dirs[S_CBPIR_SECTION_COUNT];
    memcpy(new_dirs, v->dirs, sizeof(new_dirs));
    new_dirs[10].count = new_extra_count;
    uint64_t off = S_CBPIR_PAYLOAD_OFFSET;
    for (uint32_t i = 0; i < S_CBPIR_SECTION_COUNT; ++i) {
        new_dirs[i].offset = off;
        off = s_align8(off + new_dirs[i].count * new_dirs[i].stride);
    }
    uint8_t* buf = (uint8_t*)calloc(1u, (size_t)off);
    if (!buf) return 0;

    s_cbpir_header hdr = *v->hdr;
    hdr.total_size = off;
    hdr.module_flags |= S_MOD_HAS_TYPE_LAYOUTS;
    memcpy(buf, &hdr, sizeof(hdr));
    memcpy(buf + S_CBPIR_HEADER_SIZE, new_dirs, sizeof(new_dirs));

    for (uint32_t i = 0; i < S_CBPIR_SECTION_COUNT; ++i) {
        size_t orig_bytes = (size_t)(v->dirs[i].count * v->dirs[i].stride);
        if (orig_bytes > 0u) {
            memcpy(buf + new_dirs[i].offset, v->blob + v->dirs[i].offset, orig_bytes);
        }
    }

    s_cbpir_type* out_types = (s_cbpir_type*)(buf + new_dirs[2].offset);
    for (uint32_t i = 0; i < tc; ++i) {
        if (out_types[i].kind == S_TY_STRUCT) {
            out_types[i].align = s_effective_struct_align(&out_types[i]);
        }
    }

    uint32_t* ext = (uint32_t*)(buf + new_dirs[10].offset);
    uint32_t pos = base_extra;
    for (uint32_t i = 0; i < tc; ++i) {
        const s_type_layout* tl = &c64->layouts[i];
        ext[pos++] = (uint32_t)(tl->size & 0xFFFFFFFFu);
        ext[pos++] = (uint32_t)(tl->size >> 32);
        ext[pos++] = tl->align;
        ext[pos++] = tl->layout_flags;
        ext[pos++] = tl->payload_or_fields_start;
        ext[pos++] = tl->payload_or_fields_len;
    }
    for (uint32_t i = 0; i < c64->fl_len; ++i) {
        ext[pos++] = c64->fl[i].decl_index;
        ext[pos++] = c64->fl[i].byte_offset;
        ext[pos++] = c64->fl[i].size;
        ext[pos++] = c64->fl[i].flags;
    }
    for (uint32_t i = 0; i < tc; ++i) {
        const s_type_layout* tl = &c32->layouts[i];
        ext[pos++] = (uint32_t)(tl->size & 0xFFFFFFFFu);
        ext[pos++] = (uint32_t)(tl->size >> 32);
        ext[pos++] = tl->align;
        ext[pos++] = tl->layout_flags;
        ext[pos++] = tl->payload_or_fields_start;
        ext[pos++] = tl->payload_or_fields_len;
    }
    for (uint32_t i = 0; i < c32->fl_len; ++i) {
        ext[pos++] = c32->fl[i].decl_index;
        ext[pos++] = c32->fl[i].byte_offset;
        ext[pos++] = c32->fl[i].size;
        ext[pos++] = c32->fl[i].flags;
    }
    ext[pos++] = S_CBPIR_TYLAYOUT_MAGIC;
    ext[pos++] = S_CBPIR_TYLAYOUT_VERSION;
    ext[pos++] = tc;
    ext[pos++] = c64->fl_len;
    ext[pos++] = c32->fl_len;
    ext[pos++] = s64;
    ext[pos++] = s32;
    ext[pos++] = S_CBPIR_TYLAYOUT_MAGIC;

    *out_blob = buf;
    *out_size = (size_t)off;
    return 1;
}

/* -------------------------------------------------------------------------
 * 2. CguAnalysisV1 Builder (mirror of compiler/llvm_cgu_analysis.kova)
 * ------------------------------------------------------------------------- */

typedef struct {
    const char* ptr;
    uint32_t len;
    uint32_t fn_id;
    uint64_t hash;
    uint8_t used;
} s_fn_map_slot;

typedef struct {
    s_fn_map_slot* slots;
    uint32_t mask;
} s_fn_map;

static uint64_t s_fnv1a(const char* p, uint32_t len) {
    uint64_t h = UINT64_C(0xcbf29ce484222325);
    for (uint32_t i = 0; i < len; ++i) {
        h ^= (uint8_t)p[i];
        h *= UINT64_C(0x100000001b3);
    }
    return h;
}

static int s_fn_map_init(s_fn_map* m, uint32_t expected) {
    uint32_t cap = 32u;
    while (cap < expected * 4u + 16u) cap *= 2u;
    m->slots = (s_fn_map_slot*)calloc(cap, sizeof(s_fn_map_slot));
    m->mask = cap - 1u;
    return m->slots != NULL;
}

static void s_fn_map_insert_first(s_fn_map* m, const char* p, uint32_t len, uint32_t fn_id) {
    if (len == 0u) return;
    uint64_t h = s_fnv1a(p, len);
    uint32_t idx = (uint32_t)h & m->mask;
    while (m->slots[idx].used) {
        if (m->slots[idx].hash == h && m->slots[idx].len == len &&
            memcmp(m->slots[idx].ptr, p, len) == 0) {
            return;
        }
        idx = (idx + 1u) & m->mask;
    }
    m->slots[idx].ptr = p;
    m->slots[idx].len = len;
    m->slots[idx].fn_id = fn_id;
    m->slots[idx].hash = h;
    m->slots[idx].used = 1u;
}

static uint32_t s_fn_map_get(const s_fn_map* m, const char* p, uint32_t len) {
    if (len == 0u) return S_CBPIR_NONE;
    uint64_t h = s_fnv1a(p, len);
    uint32_t idx = (uint32_t)h & m->mask;
    while (m->slots[idx].used) {
        if (m->slots[idx].hash == h && m->slots[idx].len == len &&
            memcmp(m->slots[idx].ptr, p, len) == 0) {
            return m->slots[idx].fn_id;
        }
        idx = (idx + 1u) & m->mask;
    }
    return S_CBPIR_NONE;
}

static uint32_t s_strip_sl_parent_len(const char* name, uint32_t len, uint64_t effect_mask) {
    static const uint32_t role_lens[8] = {0u, 8u, 17u, 12u, 9u, 14u, 10u, 11u};
    static const char* const suffixes[7] = {
        "$sl_init", "$sl_init_in_place", "$sl_raw_init", "$sl_vinit",
        "$sl_sync_thunk", "$sl_resume", "$sl_destroy"
    };
    uint32_t role = (uint32_t)((effect_mask >> 60) & 7u);
    if (role > 0u && role < 8u) {
        return len > role_lens[role] ? len - role_lens[role] : 0u;
    }
    for (uint32_t i = 0; i < 7u; ++i) {
        size_t slen = strlen(suffixes[i]);
        if (len > slen && memcmp(name + (len - slen), suffixes[i], slen) == 0) {
            return len - (uint32_t)slen;
        }
    }
    return 0u;
}

typedef struct {
    CguAnalysisV1 an;
    uint32_t* flags;
    uint32_t* symbol_fn;
    uint32_t* sl_parent;
    uint32_t* edge_offsets;
    uint32_t* edge_targets;
    uint8_t* edge_kinds;
} s_cgu_an_owner;

static void s_free_cgu_an(s_cgu_an_owner* o) {
    free(o->flags);
    free(o->symbol_fn);
    free(o->sl_parent);
    free(o->edge_offsets);
    free(o->edge_targets);
    free(o->edge_kinds);
    memset(o, 0, sizeof(*o));
}

static int s_push_edge(uint32_t** tgts, uint8_t** knds, uint32_t* ne, uint32_t* cap,
                       uint32_t target, uint8_t kind, uint32_t fc) {
    if (target == S_CBPIR_NONE || target >= fc) return 1;
    if (*ne >= *cap) {
        uint32_t ncap = *cap ? (*cap * 2u) : 64u;
        uint32_t* nt = (uint32_t*)realloc(*tgts, (size_t)ncap * sizeof(uint32_t));
        if (!nt) return 0;
        *tgts = nt;
        uint8_t* nk = (uint8_t*)realloc(*knds, (size_t)ncap * sizeof(uint8_t));
        if (!nk) return 0;
        *knds = nk;
        *cap = ncap;
    }
    (*tgts)[*ne] = target;
    (*knds)[*ne] = kind;
    (*ne)++;
    return 1;
}

static int s_build_cgu_analysis(const s_view* v, const uint8_t* blob, size_t blob_len, s_cgu_an_owner* out) {
    memset(out, 0, sizeof(*out));
    uint32_t fc = v->func_count;
    uint32_t sc = v->sym_count;

    s_fn_map sym_to_fn;
    if (!s_fn_map_init(&sym_to_fn, fc)) return 0;
    for (uint32_t i = 0; i < fc; ++i) {
        uint32_t len = 0;
        const char* p = s_sym_ptr(v, v->funcs[i].name_sym, &len);
        s_fn_map_insert_first(&sym_to_fn, p, len, i);
        p = s_sym_ptr(v, v->funcs[i].link_sym, &len);
        s_fn_map_insert_first(&sym_to_fn, p, len, i);
    }

    out->flags = (uint32_t*)calloc(fc ? fc : 1u, sizeof(uint32_t));
    out->symbol_fn = (uint32_t*)calloc(sc ? sc : 1u, sizeof(uint32_t));
    out->sl_parent = (uint32_t*)calloc(fc ? fc : 1u, sizeof(uint32_t));
    out->edge_offsets = (uint32_t*)calloc((size_t)fc + 1u, sizeof(uint32_t));
    uint32_t* sl_counts = (uint32_t*)calloc(fc ? fc : 1u, sizeof(uint32_t));
    uint32_t* sl_offsets = (uint32_t*)calloc((size_t)fc + 1u, sizeof(uint32_t));
    uint32_t* sl_cursor = (uint32_t*)calloc(fc ? fc : 1u, sizeof(uint32_t));
    uint32_t* sl_children = NULL;
    if (!out->flags || !out->symbol_fn || !out->sl_parent || !out->edge_offsets ||
        !sl_counts || !sl_offsets || !sl_cursor) {
        free(sym_to_fn.slots);
        free(sl_counts);
        free(sl_offsets);
        free(sl_cursor);
        return 0;
    }

    for (uint32_t s = 0; s < sc; ++s) {
        uint32_t len = 0;
        const char* p = s_sym_ptr(v, s, &len);
        out->symbol_fn[s] = s_fn_map_get(&sym_to_fn, p, len);
    }
    for (uint32_t i = 0; i < fc; ++i) out->sl_parent[i] = S_CBPIR_NONE;

    /* Whole-blob address-taken scan */
    for (uint32_t ii = 0; ii < v->inst_count; ++ii) {
        const s_cbpir_inst* ins = &v->insts[ii];
        if (ins->opcode == S_OP_CLOSURE) {
            uint32_t t = (ins->op0 < fc) ? ins->op0 : (ins->op2 < sc ? out->symbol_fn[ins->op2] : S_CBPIR_NONE);
            if (t < fc) out->flags[t] |= KOVA_CGU_AN_FLAG_ADDRESS_TAKEN;
        } else if (ins->opcode == S_OP_FN_ADDR) {
            uint32_t t = (ins->op0 < fc) ? ins->op0 : (ins->op1 < sc ? out->symbol_fn[ins->op1] : S_CBPIR_NONE);
            if (t < fc) out->flags[t] |= KOVA_CGU_AN_FLAG_ADDRESS_TAKEN;
        } else if (ins->opcode == S_OP_ADDRESS_OF) {
            uint32_t t = (ins->op0 < fc) ? ins->op0 : (ins->op0 < sc ? out->symbol_fn[ins->op0] : S_CBPIR_NONE);
            if (t < fc) out->flags[t] |= KOVA_CGU_AN_FLAG_ADDRESS_TAKEN;
        } else if (ins->opcode == S_OP_SPAWN_CLOSURE) {
            uint32_t pos = 0u;
            while (pos + 1u < ins->op1 && (uint64_t)ins->op0 + pos + 1u < v->extra_count) {
                uint32_t tag = v->extra_u32[ins->op0 + pos];
                if (tag == S_XTAG_BINDING) {
                    pos += 3u;
                    continue;
                }
                if (tag == S_XTAG_SYM) {
                    uint32_t sid = v->extra_u32[ins->op0 + pos + 1u];
                    if (sid < sc && out->symbol_fn[sid] < fc)
                        out->flags[out->symbol_fn[sid]] |= KOVA_CGU_AN_FLAG_ADDRESS_TAKEN;
                }
                pos += 2u;
            }
        }
    }

    for (uint32_t gi = 0; gi < v->global_count; ++gi) {
        const s_cbpir_global* g = &v->globals[gi];
        if (g->kind != S_GLOBAL_VTABLE) continue;
        if ((uint64_t)g->extra_start + g->extra_len > v->extra_count) continue;
        for (uint32_t mi = 0; mi < g->extra_len; ++mi) {
            uint32_t mfn = v->extra_u32[g->extra_start + mi];
            if (mfn < fc) out->flags[mfn] |= (KOVA_CGU_AN_FLAG_ADDRESS_TAKEN | KOVA_CGU_AN_FLAG_VTABLE_TARGET);
        }
    }

    /* Stackless parent -> child CSR */
    for (uint32_t i = 0; i < fc; ++i) {
        if ((v->funcs[i].flags & S_FN_SL_ENTRY) == 0u) continue;
        uint32_t nlen = 0;
        const char* name = s_sym_ptr(v, v->funcs[i].name_sym, &nlen);
        uint32_t plen = s_strip_sl_parent_len(name, nlen, v->funcs[i].effect_mask);
        if (plen == 0u) continue;
        uint32_t pid = s_fn_map_get(&sym_to_fn, name, plen);
        if (pid < fc) {
            out->sl_parent[i] = pid;
            out->flags[pid] |= KOVA_CGU_AN_FLAG_HAS_SL_CHILD;
            sl_counts[pid]++;
        }
    }
    uint32_t sl_total = 0u;
    for (uint32_t i = 0; i < fc; ++i) {
        sl_offsets[i] = sl_total;
        sl_cursor[i] = sl_total;
        sl_total += sl_counts[i];
    }
    sl_offsets[fc] = sl_total;
    sl_children = (uint32_t*)calloc(sl_total ? sl_total : 1u, sizeof(uint32_t));
    if (!sl_children) {
        free(sym_to_fn.slots);
        free(sl_counts);
        free(sl_offsets);
        free(sl_cursor);
        return 0;
    }
    for (uint32_t i = 0; i < fc; ++i) {
        uint32_t pid = out->sl_parent[i];
        if (pid < fc) sl_children[sl_cursor[pid]++] = i;
    }

    /* Function flags + outgoing edges */
    uint32_t ne = 0u, cap_e = 64u;
    out->edge_targets = (uint32_t*)calloc(cap_e, sizeof(uint32_t));
    out->edge_kinds = (uint8_t*)calloc(cap_e, sizeof(uint8_t));
    if (!out->edge_targets || !out->edge_kinds) {
        free(sym_to_fn.slots);
        free(sl_counts);
        free(sl_offsets);
        free(sl_cursor);
        free(sl_children);
        return 0;
    }

    const uint32_t prune_disallowed =
        S_FN_IS_PUB | S_FN_PINNED | S_FN_EXTERN | S_FN_IMPORTED | S_FN_MAY_SUSPEND | S_FN_SL_ENTRY;
    char spawn_buf[512];
    int ok = 1;
    for (uint32_t i = 0; i < fc && ok; ++i) {
        const s_cbpir_func* f = &v->funcs[i];
        uint32_t nlen = 0;
        const char* lname = s_sym_ptr(v, f->name_sym, &nlen);
        int mono = s_str_contains(lname, nlen, "$m$") ||
                   s_str_contains(lname, nlen, "$eff_sync") ||
                   s_str_contains(lname, nlen, "$eff_susp_");
        if (mono) out->flags[i] |= KOVA_CGU_AN_FLAG_MONO_SPEC;
        if (mono && (f->flags & S_FN_WEAK_ODR) != 0u &&
            (f->flags & prune_disallowed) == 0u &&
            f->export_sym == S_CBPIR_NONE &&
            (f->effect_mask >> 63) == 0u &&
            (out->flags[i] & KOVA_CGU_AN_FLAG_HAS_SL_CHILD) == 0u &&
            !s_str_eq(lname, nlen, "main") &&
            !s_str_eq(lname, nlen, "keel_vthread_entry")) {
            out->flags[i] |= KOVA_CGU_AN_FLAG_PRUNABLE_LOCAL;
        }

        out->edge_offsets[i] = ne;
        for (uint32_t sk = sl_offsets[i]; sk < sl_offsets[i + 1u] && ok; ++sk) {
            ok = s_push_edge(&out->edge_targets, &out->edge_kinds, &ne, &cap_e,
                             sl_children[sk], KOVA_CGU_AN_EDGE_SL_CHILD, fc);
        }
        if (ok && f->tls_dtor_fn < fc) {
            ok = s_push_edge(&out->edge_targets, &out->edge_kinds, &ne, &cap_e,
                             f->tls_dtor_fn, KOVA_CGU_AN_EDGE_TLS_DTOR, fc);
        }
        if (ok && f->pod_index < v->pod_count) {
            const s_cbpir_pod* pod = &v->pods[f->pod_index];
            for (uint32_t k = 0; k < pod->insts_len && pod->insts_start + k < v->inst_count && ok; ++k) {
                const s_cbpir_inst* ins = &v->insts[pod->insts_start + k];
                if (ins->opcode == S_OP_PHI || ins->opcode == S_OP_JUMP ||
                    ins->opcode == S_OP_PARAM || ins->opcode == S_OP_BLOCK) {
                    out->flags[i] |= KOVA_CGU_AN_FLAG_REQUIRES_RAW_SSA;
                }
                if (ins->opcode == S_OP_CALL || ins->opcode == S_OP_CALL_RESOLVED ||
                    ins->opcode == S_OP_MUST_TAIL_CALL) {
                    uint32_t target = ((ins->flags & S_IF_AUX_A) != 0u)
                        ? (ins->op2 < sc ? out->symbol_fn[ins->op2] : S_CBPIR_NONE)
                        : ins->op2;
                    ok = s_push_edge(&out->edge_targets, &out->edge_kinds, &ne, &cap_e,
                                     target, KOVA_CGU_AN_EDGE_DIRECT_CALL, fc);
                } else if (ins->opcode == S_OP_CLOSURE) {
                    uint32_t target = (ins->op0 < fc) ? ins->op0 : (ins->op2 < sc ? out->symbol_fn[ins->op2] : S_CBPIR_NONE);
                    ok = s_push_edge(&out->edge_targets, &out->edge_kinds, &ne, &cap_e,
                                     target, KOVA_CGU_AN_EDGE_INDIRECT_ADDR, fc);
                } else if (ins->opcode == S_OP_FN_ADDR) {
                    uint32_t target = (ins->op0 < fc) ? ins->op0 : (ins->op1 < sc ? out->symbol_fn[ins->op1] : S_CBPIR_NONE);
                    ok = s_push_edge(&out->edge_targets, &out->edge_kinds, &ne, &cap_e,
                                     target, KOVA_CGU_AN_EDGE_INDIRECT_ADDR, fc);
                } else if (ins->opcode == S_OP_ADDRESS_OF) {
                    uint32_t target = (ins->op0 < fc) ? ins->op0 : (ins->op0 < sc ? out->symbol_fn[ins->op0] : S_CBPIR_NONE);
                    ok = s_push_edge(&out->edge_targets, &out->edge_kinds, &ne, &cap_e,
                                     target, KOVA_CGU_AN_EDGE_INDIRECT_ADDR, fc);
                } else if (ins->opcode == S_OP_SPAWN_CLOSURE) {
                    uint32_t pos = 0u;
                    while (pos + 1u < ins->op1 && (uint64_t)ins->op0 + pos + 1u < v->extra_count && ok) {
                        uint32_t tag = v->extra_u32[ins->op0 + pos];
                        if (tag == S_XTAG_BINDING) {
                            pos += 3u;
                            continue;
                        }
                        if (tag == S_XTAG_SYM) {
                            uint32_t sid = v->extra_u32[ins->op0 + pos + 1u];
                            if (sid < sc) {
                                ok = s_push_edge(&out->edge_targets, &out->edge_kinds, &ne, &cap_e,
                                                 out->symbol_fn[sid], KOVA_CGU_AN_EDGE_INDIRECT_ADDR, fc);
                                uint32_t slen = 0;
                                const char* sp = s_sym_ptr(v, sid, &slen);
                                if (ok && slen + 8u < sizeof(spawn_buf)) {
                                    memcpy(spawn_buf, sp, slen);
                                    memcpy(spawn_buf + slen, "$sl_init", 8u);
                                    uint32_t init_id = s_fn_map_get(&sym_to_fn, spawn_buf, slen + 8u);
                                    ok = s_push_edge(&out->edge_targets, &out->edge_kinds, &ne, &cap_e,
                                                     init_id, KOVA_CGU_AN_EDGE_SPAWN_INIT, fc);
                                }
                            }
                        }
                        pos += 2u;
                    }
                }
            }
        }
    }
    out->edge_offsets[fc] = ne;

    free(sym_to_fn.slots);
    free(sl_counts);
    free(sl_offsets);
    free(sl_cursor);
    free(sl_children);
    if (!ok) return 0;

    out->an.version = 1u;
    out->an.fn_count = fc;
    out->an.edge_count = ne;
    out->an.sym_count = sc;
    out->an.blob_addr = (size_t)blob;
    out->an.blob_len = blob_len;
    out->an.flags = out->flags;
    out->an.symbol_fn = out->symbol_fn;
    out->an.sl_parent = out->sl_parent;
    out->an.edge_offsets = out->edge_offsets;
    out->an.edge_targets = out->edge_targets;
    out->an.edge_kinds = out->edge_kinds;
    return 1;
}

/* -------------------------------------------------------------------------
 * 3. CAbiPlanV1 Builder (mirror of compiler/pir/c_abi_plan.kova)
 * ------------------------------------------------------------------------- */

enum {
    S_LEAF_INT = 0u,
    S_LEAF_F32 = 1u,
    S_LEAF_F64 = 2u,
    S_LEAF_PTR = 3u,
    S_LEAF_I128 = 4u
};

typedef struct {
    uint8_t kind;
    uint64_t offset;
    uint64_t size;
    uint64_t align;
} s_cabi_leaf;

typedef struct {
    CAbiPlanV1 plan;
    CAbiSigV1* sigs;
    CAbiArgV1* args;
    CAbiPieceV1* pieces;
    uint32_t sig_cap;
    uint32_t arg_cap;
    uint32_t piece_cap;
} s_cabi_owner;

static void s_free_cabi(s_cabi_owner* o) {
    free(o->sigs);
    free(o->args);
    free(o->pieces);
    memset(o, 0, sizeof(*o));
}

static int s_cabi_push_piece(s_cabi_owner* o, uint8_t kind, uint8_t count,
                             uint16_t width, uint32_t offset, uint32_t type_id) {
    if (o->plan.piece_count >= o->piece_cap) {
        uint32_t ncap = o->piece_cap ? o->piece_cap * 2u : 64u;
        CAbiPieceV1* np = (CAbiPieceV1*)realloc(o->pieces, (size_t)ncap * sizeof(CAbiPieceV1));
        if (!np) return 0;
        o->pieces = np;
        o->piece_cap = ncap;
    }
    CAbiPieceV1 p;
    p.kind = kind;
    p.count = count;
    p.width = width;
    p.offset = offset;
    p.type_id = type_id;
    o->pieces[o->plan.piece_count++] = p;
    return 1;
}

static int s_cabi_push_arg(s_cabi_owner* o, CAbiArgV1 a) {
    if (o->plan.arg_count >= o->arg_cap) {
        uint32_t ncap = o->arg_cap ? o->arg_cap * 2u : 64u;
        CAbiArgV1* na = (CAbiArgV1*)realloc(o->args, (size_t)ncap * sizeof(CAbiArgV1));
        if (!na) return 0;
        o->args = na;
        o->arg_cap = ncap;
    }
    o->args[o->plan.arg_count++] = a;
    return 1;
}

static int s_cabi_push_sig(s_cabi_owner* o, CAbiSigV1 s) {
    if (o->plan.sig_count >= o->sig_cap) {
        uint32_t ncap = o->sig_cap ? o->sig_cap * 2u : 32u;
        CAbiSigV1* ns = (CAbiSigV1*)realloc(o->sigs, (size_t)ncap * sizeof(CAbiSigV1));
        if (!ns) return 0;
        o->sigs = ns;
        o->sig_cap = ncap;
    }
    o->sigs[o->plan.sig_count++] = s;
    return 1;
}

static int s_cabi_type_supported(const s_view* v, uint32_t tid) {
    if (tid == S_CBPIR_NONE) return 1;
    if (tid >= v->type_count) return 0;
    uint8_t k = v->types[tid].kind;
    if (k == S_TY_INVALID || k == S_TY_MEM || k == S_TY_INTERNAL_ERROR ||
        k == S_TY_UNKNOWN || k == S_TY_TRAIT || k == S_TY_ERRUNION || k >= S_TY_COUNT) {
        return 0;
    }
    return 1;
}

static int s_cabi_is_scalar(uint8_t k) {
    return k == S_TY_BOOL || k == S_TY_I8 || k == S_TY_I16 || k == S_TY_I32 || k == S_TY_I64 ||
           k == S_TY_U8 || k == S_TY_U16 || k == S_TY_U32 || k == S_TY_U64 ||
           k == S_TY_ISIZE || k == S_TY_USIZE || k == S_TY_F32 || k == S_TY_F64 ||
           k == S_TY_CHAR || k == S_TY_PTR || k == S_TY_PTR_MUT || k == S_TY_REF || k == S_TY_FNPTR;
}

static int s_cabi_int_bits(uint8_t k, uint32_t ptr_bits) {
    if (k == S_TY_BOOL) return 1;
    if (k == S_TY_I8 || k == S_TY_U8) return 8;
    if (k == S_TY_I16 || k == S_TY_U16) return 16;
    if (k == S_TY_I32 || k == S_TY_U32 || k == S_TY_CHAR) return 32;
    if (k == S_TY_I64 || k == S_TY_U64) return 64;
    if (k == S_TY_I128 || k == S_TY_U128) return 128;
    if (k == S_TY_ISIZE || k == S_TY_USIZE) return (int)ptr_bits;
    return 0;
}

static int s_cabi_is_unsigned(uint8_t k) {
    return k == S_TY_BOOL || k == S_TY_U8 || k == S_TY_U16 || k == S_TY_U32 ||
           k == S_TY_U64 || k == S_TY_U128 || k == S_TY_USIZE || k == S_TY_CHAR;
}

static uint8_t s_cabi_indirect_mode(uint32_t fam, int is_ret) {
    if (is_ret) return KOVA_CABI_PASS_SRET;
    if (fam == KOVA_CABI_FAM_SYSV || fam == KOVA_CABI_FAM_WASM) return KOVA_CABI_PASS_BYVAL;
    return KOVA_CABI_PASS_CALLER_COPY;
}

static void s_cabi_collect_leaves(const s_layout_calc* lc, uint32_t tid, uint64_t offset,
                                  s_cabi_leaf* leaves, uint32_t* nleaves, uint32_t limit, unsigned depth) {
    if (*nleaves >= limit || depth > 64u || tid >= lc->v->type_count) return;
    const s_view* v = lc->v;
    const s_cbpir_type* t = &v->types[tid];
    const s_type_layout* tl = &lc->layouts[tid];
    if (tl->size == 0u) return;
    uint8_t k = t->kind;
    if (k == S_TY_ARRAY) {
        uint64_t count = (t->second != S_CBPIR_NONE && t->second < v->const_count)
            ? v->consts[t->second].bits_or_off : 0u;
        uint64_t esz = (t->first < v->type_count) ? lc->layouts[t->first].size : 1u;
        if (esz == 0u) esz = 1u;
        for (uint64_t i = 0; i < count && *nleaves < limit; ++i) {
            s_cabi_collect_leaves(lc, t->first, offset + i * esz, leaves, nleaves, limit, depth + 1u);
        }
        return;
    }
    if (k == S_TY_SLICE || k == S_TY_SLICE_MUT || k == S_TY_DYN || k == S_TY_CLOSURE) {
        if (*nleaves < limit) {
            s_cabi_leaf lf = {S_LEAF_PTR, offset, lc->ptr_bytes, lc->ptr_bytes};
            leaves[(*nleaves)++] = lf;
        }
        if (*nleaves < limit) {
            s_cabi_leaf lf = {S_LEAF_INT, offset + lc->ptr_bytes, lc->ptr_bytes, lc->ptr_bytes};
            leaves[(*nleaves)++] = lf;
        }
        return;
    }
    if (k == S_TY_STRING || k == S_TY_BYTES) {
        for (uint64_t off = 0u; off < tl->size && *nleaves < limit; off += lc->ptr_bytes) {
            s_cabi_leaf lf = {S_LEAF_INT, offset + off, lc->ptr_bytes, lc->ptr_bytes};
            leaves[(*nleaves)++] = lf;
        }
        return;
    }
    if (k == S_TY_STRUCT) {
        for (uint32_t oi = 0; oi < tl->payload_or_fields_len && *nleaves < limit; ++oi) {
            const s_field_layout* fl = &lc->fl[tl->payload_or_fields_start + oi];
            if ((fl->flags & S_FLF_OMITTED_ZST) != 0u || fl->size == 0u) continue;
            const s_cbpir_field* fld = &v->fields[t->extra_start + fl->decl_index];
            if ((fl->flags & S_FLF_TRAP_MESSAGE) != 0u) {
                s_cabi_leaf lf = {S_LEAF_PTR, offset + fl->byte_offset, lc->ptr_bytes, lc->ptr_bytes};
                leaves[(*nleaves)++] = lf;
            } else if (s_is_void_ty(v, fld->type_id)) {
                s_cabi_leaf lf = {S_LEAF_INT, offset + fl->byte_offset, 1u, 1u};
                leaves[(*nleaves)++] = lf;
            } else {
                s_cabi_collect_leaves(lc, fld->type_id, offset + fl->byte_offset, leaves, nleaves, limit, depth + 1u);
            }
        }
        return;
    }
    if (k == S_TY_ENUM) {
        uint64_t tsz = s_enum_tag_bytes(t->tag_bits);
        s_cabi_leaf lf0 = {S_LEAF_INT, offset, tsz, tsz};
        leaves[(*nleaves)++] = lf0;
        for (uint32_t i = 0; i < tl->payload_or_fields_start && *nleaves < limit; ++i) {
            s_cabi_leaf lf = {S_LEAF_INT, offset + tsz + i, 1u, 1u};
            leaves[(*nleaves)++] = lf;
        }
        return;
    }
    if (k == S_TY_OPT) {
        if (s_is_nullable_opt(v, t) || s_is_niche_opt(t)) {
            if (s_is_niche_opt(t) && t->first < v->type_count) {
                uint8_t ik = v->types[t->first].kind;
                if (ik == S_TY_BOOL || ik == S_TY_ENUM) {
                    s_cabi_leaf lf = {S_LEAF_INT, offset, tl->size, tl->align};
                    leaves[(*nleaves)++] = lf;
                    return;
                }
            }
            s_cabi_collect_leaves(lc, t->first, offset, leaves, nleaves, limit, depth + 1u);
            return;
        }
        s_cabi_leaf lf0 = {S_LEAF_INT, offset, 1u, 1u};
        leaves[(*nleaves)++] = lf0;
        if (!s_is_void_ty(v, t->first)) {
            s_cabi_collect_leaves(lc, t->first, offset + tl->payload_or_fields_start, leaves, nleaves, limit, depth + 1u);
        }
        return;
    }
    if (k == S_TY_RES) {
        s_cabi_leaf lf0 = {S_LEAF_INT, offset, 1u, 1u};
        leaves[(*nleaves)++] = lf0;
        if (!s_is_void_ty(v, t->first)) {
            s_cabi_collect_leaves(lc, t->first, offset + tl->payload_or_fields_start, leaves, nleaves, limit, depth + 1u);
        }
        if (!s_is_void_ty(v, t->second)) {
            s_cabi_collect_leaves(lc, t->second, offset + tl->payload_or_fields_len, leaves, nleaves, limit, depth + 1u);
        }
        return;
    }
    uint8_t lk = S_LEAF_INT;
    if (k == S_TY_F32) lk = S_LEAF_F32;
    else if (k == S_TY_F64) lk = S_LEAF_F64;
    else if (k == S_TY_I128 || k == S_TY_U128) lk = S_LEAF_I128;
    else if (k == S_TY_PTR || k == S_TY_PTR_MUT || k == S_TY_REF || k == S_TY_FNPTR) lk = S_LEAF_PTR;
    s_cabi_leaf lf = {lk, offset, tl->size, tl->align ? tl->align : 1u};
    leaves[(*nleaves)++] = lf;
}

static int s_cabi_classify_arg(const s_layout_calc* lc, uint32_t fam, int is_macos, uint32_t ptr_bits,
                               uint32_t tid, int is_ret, int* gpr, int* fpr,
                               s_cabi_owner* out, CAbiArgV1* out_arg) {
    const s_view* v = lc->v;
    uint32_t ws = ptr_bits / 8u;
    uint32_t pstart = out->plan.piece_count;
    memset(out_arg, 0, sizeof(*out_arg));
    out_arg->orig_type_id = tid;
    out_arg->layout_align = 1u;
    out_arg->piece_start = pstart;

    if (tid == S_CBPIR_NONE) return 1;
    if (!s_cabi_type_supported(v, tid)) return 0;
    const s_cbpir_type* t = &v->types[tid];
    if (t->kind == S_TY_VOID) return 1;
    if (t->kind == S_TY_STRING || t->kind == S_TY_BYTES) {
        if (!s_cabi_push_piece(out, KOVA_CABI_PIECE_PTR, 1u, (uint16_t)ws, 0u, S_CBPIR_NONE)) return 0;
        if (fam == KOVA_CABI_FAM_SYSV && !is_ret && *gpr > 0) (*gpr)--;
        out_arg->mode = KOVA_CABI_PASS_DIRECT;
        out_arg->flags = KOVA_CABI_FLAG_TEXT;
        out_arg->layout_size = ws;
        out_arg->layout_align = ws;
        out_arg->piece_count = 1u;
        return 1;
    }

    int narrow_ext = (fam == KOVA_CABI_FAM_SYSV || fam == KOVA_CABI_FAM_WASM ||
                      (fam == KOVA_CABI_FAM_AAPCS64 && is_macos));

    if (t->kind == S_TY_OPT && (s_is_nullable_opt(v, t) || s_is_niche_opt(t))) {
        if (s_is_niche_opt(t) && t->first < v->type_count) {
            const s_cbpir_type* it = &v->types[t->first];
            if (it->kind == S_TY_BOOL || it->kind == S_TY_ENUM) {
                uint32_t sz = (it->kind == S_TY_BOOL) ? 1u : (uint32_t)s_enum_tag_bytes(it->tag_bits);
                uint8_t ext = (narrow_ext && (sz == 1u || sz == 2u)) ? KOVA_CABI_EXT_ZEXT : KOVA_CABI_EXT_NONE;
                if (!s_cabi_push_piece(out, KOVA_CABI_PIECE_INT, 1u, (uint16_t)sz, 0u, S_CBPIR_NONE)) return 0;
                if (fam == KOVA_CABI_FAM_SYSV && !is_ret && *gpr > 0) (*gpr)--;
                out_arg->mode = KOVA_CABI_PASS_DIRECT;
                out_arg->extend = ext;
                out_arg->layout_size = sz;
                out_arg->layout_align = sz;
                out_arg->piece_count = 1u;
                return 1;
            }
        }
        if (!s_cabi_classify_arg(lc, fam, is_macos, ptr_bits, t->first, is_ret, gpr, fpr, out, out_arg))
            return 0;
        out_arg->orig_type_id = tid;
        return 1;
    }

    const s_type_layout* tl = &lc->layouts[tid];
    if (t->kind == S_TY_ENUM && tl->payload_or_fields_start == 0u) {
        uint8_t tb = (uint8_t)s_enum_tag_bytes(t->tag_bits);
        uint8_t ext = (narrow_ext && (tb == 1u || tb == 2u)) ? KOVA_CABI_EXT_ZEXT : KOVA_CABI_EXT_NONE;
        if (!s_cabi_push_piece(out, KOVA_CABI_PIECE_INT, 1u, (uint16_t)tb, 0u, S_CBPIR_NONE)) return 0;
        if (fam == KOVA_CABI_FAM_SYSV && !is_ret && *gpr > 0) (*gpr)--;
        out_arg->mode = KOVA_CABI_PASS_DIRECT;
        out_arg->extend = ext;
        out_arg->flags = KOVA_CABI_FLAG_UNIT_ENUM;
        out_arg->enum_tag_bytes = tb;
        out_arg->layout_size = tb;
        out_arg->layout_align = tb;
        out_arg->piece_count = 1u;
        return 1;
    }

    uint64_t sz = tl->size;
    uint32_t al = tl->align;
    out_arg->layout_size = (uint32_t)sz;
    out_arg->layout_align = al;
    if (sz == 0u) return 1;

    if (t->kind == S_TY_STRUCT && (t->flags & S_TYF_TRANSPARENT) != 0u) {
        for (uint32_t fi = 0; fi < t->extra_len; ++fi) {
            uint32_t ftid = v->fields[t->extra_start + fi].type_id;
            if (!s_is_void_ty(v, ftid) && ftid < v->type_count && lc->layouts[ftid].size > 0u) {
                if (!s_cabi_classify_arg(lc, fam, is_macos, ptr_bits, ftid, is_ret, gpr, fpr, out, out_arg))
                    return 0;
                out_arg->orig_type_id = tid;
                return 1;
            }
        }
        return 1;
    }

    if (s_cabi_is_scalar(t->kind)) {
        uint8_t ext = KOVA_CABI_EXT_NONE;
        if (t->kind == S_TY_BOOL) {
            if (narrow_ext || fam == KOVA_CABI_FAM_WIN64) ext = KOVA_CABI_EXT_ZEXT;
        } else {
            int bits = s_cabi_int_bits(t->kind, ptr_bits);
            if (narrow_ext && (bits == 8 || bits == 16)) {
                ext = s_cabi_is_unsigned(t->kind) ? KOVA_CABI_EXT_ZEXT : KOVA_CABI_EXT_SEXT;
            }
        }
        if (!s_cabi_push_piece(out, KOVA_CABI_PIECE_ORIG_TY, 1u, (uint16_t)sz, 0u, tid)) return 0;
        if (fam == KOVA_CABI_FAM_SYSV && !is_ret) {
            if (t->kind == S_TY_F32 || t->kind == S_TY_F64) {
                if (*fpr > 0) (*fpr)--;
            } else if (*gpr > 0) {
                (*gpr)--;
            }
        }
        out_arg->mode = KOVA_CABI_PASS_DIRECT;
        out_arg->extend = ext;
        out_arg->piece_count = 1u;
        return 1;
    }

    int is_i128 = (t->kind == S_TY_I128 || t->kind == S_TY_U128);
    if (fam == KOVA_CABI_FAM_WIN64) {
        if (sz <= 8u && (sz & (sz - 1u)) == 0u) {
            if (!s_cabi_push_piece(out, KOVA_CABI_PIECE_INT, 1u, (uint16_t)sz, 0u, S_CBPIR_NONE)) return 0;
            out_arg->mode = KOVA_CABI_PASS_DIRECT;
            out_arg->piece_count = 1u;
            return 1;
        }
        out_arg->mode = s_cabi_indirect_mode(fam, is_ret);
        return 1;
    }
    if (fam == KOVA_CABI_FAM_WASM && is_i128) {
        if (!s_cabi_push_piece(out, KOVA_CABI_PIECE_ORIG_TY, 1u, (uint16_t)sz, 0u, tid)) return 0;
        out_arg->mode = KOVA_CABI_PASS_DIRECT;
        out_arg->piece_count = 1u;
        return 1;
    }
    if ((fam == KOVA_CABI_FAM_SYSV && sz > 16u) || (fam == KOVA_CABI_FAM_AAPCS64 && sz > 32u)) {
        out_arg->mode = s_cabi_indirect_mode(fam, is_ret);
        if (out_arg->mode == KOVA_CABI_PASS_SRET && fam == KOVA_CABI_FAM_SYSV && *gpr > 0) (*gpr)--;
        return 1;
    }

    s_cabi_leaf leaves[32];
    uint32_t nleaves = 0u;
    uint32_t limit = (fam == KOVA_CABI_FAM_WASM) ? 2u : 32u;
    s_cabi_collect_leaves(lc, tid, 0u, leaves, &nleaves, limit, 0u);

    if (fam == KOVA_CABI_FAM_WASM) {
        if (nleaves == 1u && leaves[0].offset == 0u && leaves[0].size == sz && leaves[0].kind != S_LEAF_I128) {
            uint8_t pk = KOVA_CABI_PIECE_INT;
            if (leaves[0].kind == S_LEAF_F32) pk = KOVA_CABI_PIECE_F32;
            else if (leaves[0].kind == S_LEAF_F64) pk = KOVA_CABI_PIECE_F64;
            else if (leaves[0].kind == S_LEAF_PTR) pk = KOVA_CABI_PIECE_PTR;
            if (!s_cabi_push_piece(out, pk, 1u, (uint16_t)leaves[0].size, 0u, S_CBPIR_NONE)) return 0;
            out_arg->mode = KOVA_CABI_PASS_DIRECT;
            out_arg->piece_count = 1u;
            return 1;
        }
        out_arg->mode = s_cabi_indirect_mode(fam, is_ret);
        return 1;
    }

    if (fam == KOVA_CABI_FAM_AAPCS64) {
        if (nleaves > 0u && nleaves <= 4u) {
            uint8_t k0 = leaves[0].kind;
            int hfa = (k0 == S_LEAF_F32 || k0 == S_LEAF_F64) && (leaves[0].size * nleaves == sz);
            for (uint32_t i = 0; i < nleaves && hfa; ++i) {
                if (leaves[i].kind != k0 || leaves[i].offset != i * leaves[0].size) hfa = 0;
            }
            if (hfa) {
                uint8_t pk = (k0 == S_LEAF_F32) ? KOVA_CABI_PIECE_HFA_F32 : KOVA_CABI_PIECE_HFA_F64;
                if (!s_cabi_push_piece(out, pk, (uint8_t)nleaves, (uint16_t)sz, 0u, tid)) return 0;
                out_arg->mode = KOVA_CABI_PASS_DIRECT;
                out_arg->piece_count = 1u;
                return 1;
            }
        }
        if (sz > 16u) {
            out_arg->mode = s_cabi_indirect_mode(fam, is_ret);
            return 1;
        }
        if (sz <= 8u) {
            uint16_t pw = is_ret ? (uint16_t)sz : 8u;
            if (!s_cabi_push_piece(out, KOVA_CABI_PIECE_INT, 1u, pw, 0u, S_CBPIR_NONE)) return 0;
        } else if (al >= 16u) {
            if (!s_cabi_push_piece(out, KOVA_CABI_PIECE_INT, 1u, 16u, 0u, S_CBPIR_NONE)) return 0;
        } else {
            if (!s_cabi_push_piece(out, KOVA_CABI_PIECE_I64X2, 1u, 16u, 0u, S_CBPIR_NONE)) return 0;
        }
        out_arg->mode = KOVA_CABI_PASS_DIRECT;
        out_arg->piece_count = 1u;
        return 1;
    }

    /* SysV x86_64 */
    for (uint32_t i = 0; i < nleaves; ++i) {
        if (leaves[i].align > 1u && (leaves[i].offset % leaves[i].align) != 0u) {
            out_arg->mode = s_cabi_indirect_mode(fam, is_ret);
            if (out_arg->mode == KOVA_CABI_PASS_SRET && *gpr > 0) (*gpr)--;
            return 1;
        }
    }
    CAbiPieceV1 tmp[4];
    uint32_t ntmp = 0u;
    int need_gpr = 0, need_fpr = 0;
    for (uint64_t eb = 0u; eb < sz; eb += 8u) {
        int has_int = 0, singles = 0;
        uint8_t fp_kind = 0u;
        uint64_t end = eb;
        for (uint32_t i = 0; i < nleaves; ++i) {
            if (leaves[i].offset >= eb + 8u || leaves[i].offset + leaves[i].size <= eb) continue;
            if (leaves[i].offset + leaves[i].size > end) end = leaves[i].offset + leaves[i].size;
            if (leaves[i].kind == S_LEAF_F32 || leaves[i].kind == S_LEAF_F64) {
                fp_kind = leaves[i].kind;
                if (leaves[i].kind == S_LEAF_F32) singles++;
            } else {
                has_int = 1;
            }
        }
        if (has_int) {
            uint64_t pw = end - eb;
            if (pw > 8u) pw = 8u;
            CAbiPieceV1 p = {KOVA_CABI_PIECE_INT, 1u, (uint16_t)pw, (uint32_t)eb, S_CBPIR_NONE};
            tmp[ntmp++] = p;
            need_gpr++;
        } else if (fp_kind != 0u) {
            CAbiPieceV1 p;
            p.count = 1u;
            p.offset = (uint32_t)eb;
            p.type_id = S_CBPIR_NONE;
            if (singles == 2) { p.kind = KOVA_CABI_PIECE_V2F32; p.width = 8u; }
            else if (fp_kind == S_LEAF_F32) { p.kind = KOVA_CABI_PIECE_F32; p.width = 4u; }
            else { p.kind = KOVA_CABI_PIECE_F64; p.width = 8u; }
            tmp[ntmp++] = p;
            need_fpr++;
        }
    }
    if (!is_ret && (*gpr < need_gpr || *fpr < need_fpr)) {
        out_arg->mode = KOVA_CABI_PASS_BYVAL;
        return 1;
    }
    if (!is_ret) {
        *gpr -= need_gpr;
        *fpr -= need_fpr;
    }
    if (is_i128) {
        if (!s_cabi_push_piece(out, KOVA_CABI_PIECE_ORIG_TY, 1u, (uint16_t)sz, 0u, tid)) return 0;
        out_arg->mode = KOVA_CABI_PASS_DIRECT;
        out_arg->piece_count = 1u;
        return 1;
    }
    for (uint32_t i = 0; i < ntmp; ++i) {
        if (!s_cabi_push_piece(out, tmp[i].kind, tmp[i].count, tmp[i].width, tmp[i].offset, tmp[i].type_id))
            return 0;
    }
    out_arg->mode = KOVA_CABI_PASS_DIRECT;
    out_arg->piece_count = ntmp;
    return 1;
}

static int s_cabi_add_sig(const s_layout_calc* lc, uint32_t fam, int is_macos, uint32_t ptr_bits,
                          uint32_t key_id, uint8_t is_fnptr, uint32_t ret_tid,
                          const uint32_t* ptids, uint32_t plen, s_cabi_owner* out) {
    uint32_t saved_a = out->plan.arg_count;
    uint32_t saved_p = out->plan.piece_count;
    int gpr = 6, fpr = 8;
    CAbiArgV1 rarg;
    if (!s_cabi_classify_arg(lc, fam, is_macos, ptr_bits, ret_tid, 1, &gpr, &fpr, out, &rarg) ||
        !s_cabi_push_arg(out, rarg)) {
        out->plan.arg_count = saved_a;
        out->plan.piece_count = saved_p;
        return 0;
    }
    for (uint32_t i = 0; i < plen; ++i) {
        CAbiArgV1 parg;
        if (!s_cabi_classify_arg(lc, fam, is_macos, ptr_bits, ptids[i], 0, &gpr, &fpr, out, &parg) ||
            !s_cabi_push_arg(out, parg)) {
            out->plan.arg_count = saved_a;
            out->plan.piece_count = saved_p;
            return 0;
        }
    }
    CAbiSigV1 sig;
    memset(&sig, 0, sizeof(sig));
    sig.key_id = key_id;
    sig.is_fnptr = is_fnptr;
    sig.arg_start = saved_a;
    sig.param_count = plen;
    if (!s_cabi_push_sig(out, sig)) {
        out->plan.arg_count = saved_a;
        out->plan.piece_count = saved_p;
        return 0;
    }
    return 1;
}

static int s_build_c_abi_plan(const s_layout_calc* lc, const uint32_t* fn_flags,
                              const char* triple, s_cabi_owner* out) {
    memset(out, 0, sizeof(*out));
    const char* tr = triple ? triple : "";
    int is_wasm = (strncmp(tr, "wasm", 4) == 0);
    int is_windows = (strstr(tr, "windows") != NULL || strstr(tr, "msvc") != NULL || strstr(tr, "mingw") != NULL);
    int is_macos = (strstr(tr, "darwin") != NULL || strstr(tr, "apple") != NULL || strstr(tr, "macos") != NULL);
    uint32_t ptr_bits = (strncmp(tr, "wasm32", 6) == 0) ? 32u : 64u;
    uint32_t fam = KOVA_CABI_FAM_SYSV;
    if (is_wasm) fam = KOVA_CABI_FAM_WASM;
    else if (strncmp(tr, "aarch64", 7) == 0 || strncmp(tr, "arm64", 5) == 0) fam = KOVA_CABI_FAM_AAPCS64;
    else if (is_windows) fam = KOVA_CABI_FAM_WIN64;

    out->plan.version = 1u;
    out->plan.family = fam;

    const s_view* v = lc->v;
    uint32_t* ptids = NULL;
    uint32_t pcap = 0u;

    for (uint32_t fi = 0; fi < v->func_count; ++fi) {
        const s_cbpir_func* fd = &v->funcs[fi];
        int is_c = ((fd->flags & (S_FN_EXTERN | S_FN_SL_ENTRY)) == S_FN_EXTERN);
        int is_exp = (fd->export_sym != S_CBPIR_NONE);
        int is_addr = (fn_flags && (fn_flags[fi] & KOVA_CGU_AN_FLAG_ADDRESS_TAKEN) != 0u);
        if (!is_c && !is_exp && !is_addr) continue;
        if ((uint64_t)fd->params_start + fd->params_len > v->field_count) {
            free(ptids);
            return 0;
        }
        if (fd->params_len > pcap) {
            pcap = fd->params_len + 16u;
            uint32_t* np = (uint32_t*)realloc(ptids, (size_t)pcap * sizeof(uint32_t));
            if (!np) { free(ptids); return 0; }
            ptids = np;
        }
        for (uint32_t pi = 0; pi < fd->params_len; ++pi) {
            ptids[pi] = v->fields[fd->params_start + pi].type_id;
        }
        int ok = s_cabi_add_sig(lc, fam, is_macos, ptr_bits, fi, 0u, fd->ret_type, ptids, fd->params_len, out);
        if (!ok && (is_c || is_exp)) {
            free(ptids);
            return 0;
        }
    }

    for (uint32_t ti = 0; ti < v->type_count; ++ti) {
        const s_cbpir_type* t = &v->types[ti];
        if (t->kind != S_TY_FNPTR || (t->flags & S_TYF_C_ABI) == 0u) continue;
        if ((uint64_t)t->extra_start + t->extra_len > v->extra_count) continue;
        if (t->extra_len > pcap) {
            pcap = t->extra_len + 16u;
            uint32_t* np = (uint32_t*)realloc(ptids, (size_t)pcap * sizeof(uint32_t));
            if (!np) { free(ptids); return 0; }
            ptids = np;
        }
        for (uint32_t pi = 0; pi < t->extra_len; ++pi) {
            ptids[pi] = v->extra_u32[t->extra_start + pi];
        }
        (void)s_cabi_add_sig(lc, fam, is_macos, ptr_bits, ti, 1u, t->first, ptids, t->extra_len, out);
    }

    free(ptids);
    out->plan.sigs = out->sigs;
    out->plan.args = out->args;
    out->plan.pieces = out->pieces;
    return 1;
}

/* -------------------------------------------------------------------------
 * Legacy keel_llvm_bridge_* forwarding shims
 * ------------------------------------------------------------------------- */

int32_t keel_llvm_bridge_worker_entry(const char* request_path) {
    return kova_llvm_bridge_worker_entry(request_path);
}

int64_t keel_llvm_bridge_gzip_size(const uint8_t* data, int64_t size) {
    return kova_llvm_bridge_gzip_size(data, size);
}

kova_llvm_bridge_status keel_llvm_bridge_wasm_symbols(
    const char* path, const char* output_path, kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_wasm_symbols(path, output_path, error);
}

kova_llvm_bridge_status keel_llvm_bridge_default_host_triple(char* buf, size_t cap) {
    return kova_llvm_bridge_default_host_triple(buf, cap);
}

kova_llvm_bridge_status keel_llvm_bridge_host_cpu_profile(char* buf, size_t cap) {
    return kova_llvm_bridge_host_cpu_profile(buf, cap);
}

int32_t keel_llvm_bridge_is_host_target(const char* triple) {
    return kova_llvm_bridge_is_host_target(triple);
}

kova_llvm_bridge_status keel_llvm_bridge_canonical_layout_target(
    const char* triple, char* buf, size_t cap) {
    return kova_llvm_bridge_canonical_layout_target(triple, buf, cap);
}

kova_llvm_bridge_status keel_llvm_bridge_layout_query(
    const char* triple,
    const char* ir_decls,
    const char* type_name,
    uint64_t* out_size,
    uint64_t* out_align,
    char* out_field_offsets_json,
    size_t json_cap,
    kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_layout_query(
        triple, ir_decls, type_name, out_size, out_align, out_field_offsets_json, json_cap, error);
}

kova_llvm_bridge_status keel_llvm_bridge_cgu_create(
    const kova_llvm_bridge_cgu_options* options,
    kova_llvm_bridge_cgu** out_cgu,
    kova_llvm_bridge_error* error) {
    if (options && options->codegen_opt_level > 0u) {
        kova_llvm_bridge_cgu_options capped = *options;
        /* Frozen v0.5.0 seed does not shard --self-link modules; running full
         * O2/O3 machine codegen on the monolithic kova_stage1 module spikes
         * RSS by +5 GiB. Use FastISel in Stage-0 seed only; Stage-1+ uses
         * kova_llvm_bridge_cgu_create directly at full optimization. */
        capped.codegen_opt_level = 0u;
        return kova_llvm_bridge_cgu_create(&capped, out_cgu, error);
    }
    return kova_llvm_bridge_cgu_create(options, out_cgu, error);
}

kova_llvm_bridge_status keel_llvm_bridge_cgu_create_with_cpu(
    const kova_llvm_bridge_cgu_options* options,
    const char* target_cpu,
    kova_llvm_bridge_cgu** out_cgu,
    kova_llvm_bridge_error* error) {
    if (options && options->codegen_opt_level > 0u) {
        kova_llvm_bridge_cgu_options capped = *options;
        capped.codegen_opt_level = 0u;
        return kova_llvm_bridge_cgu_create_with_cpu(&capped, target_cpu, out_cgu, error);
    }
    return kova_llvm_bridge_cgu_create_with_cpu(options, target_cpu, out_cgu, error);
}

kova_llvm_bridge_status keel_llvm_bridge_cgu_get_target_info(
    const kova_llvm_bridge_cgu* cgu,
    kova_llvm_bridge_target_info* out_target,
    kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_cgu_get_target_info(cgu, out_target, error);
}

kova_llvm_bridge_status keel_llvm_bridge_cgu_load_ir(
    kova_llvm_bridge_cgu* cgu,
    const char* ir,
    size_t ir_size,
    kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_cgu_load_ir(cgu, ir, ir_size, error);
}

/* Small open-addressed table tracking monolithic v0.5.0 CGUs whose unsharded
 * function count would blow LLVM's NewPM FunctionAnalysisManager memory past
 * the 12 GiB CI aggregate RSS ratchet. Stage-0 seed only. */
enum { S_GIANT_CGU_SLOTS = 64u };
#if S_HAS_C11_ATOMICS
static _Atomic(uintptr_t) g_giant_cgus[S_GIANT_CGU_SLOTS];

static void s_mark_giant_cgu(kova_llvm_bridge_cgu* cgu) {
    uintptr_t key = (uintptr_t)cgu;
    if (key == 0u) return;
    for (uint32_t i = 0u; i < S_GIANT_CGU_SLOTS; ++i) {
        uintptr_t cur = atomic_load_explicit(&g_giant_cgus[i], memory_order_acquire);
        if (cur == key) return;
        if (cur == 0u) {
            uintptr_t expected = 0u;
            if (atomic_compare_exchange_strong_explicit(
                    &g_giant_cgus[i], &expected, key, memory_order_acq_rel, memory_order_acquire)) {
                return;
            }
            if (expected == key) return;
        }
    }
}

static int s_is_giant_cgu(const kova_llvm_bridge_cgu* cgu) {
    uintptr_t key = (uintptr_t)cgu;
    if (key == 0u) return 0;
    for (uint32_t i = 0u; i < S_GIANT_CGU_SLOTS; ++i) {
        if (atomic_load_explicit(&g_giant_cgus[i], memory_order_acquire) == key) return 1;
    }
    return 0;
}

static void s_unmark_giant_cgu(const kova_llvm_bridge_cgu* cgu) {
    uintptr_t key = (uintptr_t)cgu;
    if (key == 0u) return;
    for (uint32_t i = 0u; i < S_GIANT_CGU_SLOTS; ++i) {
        uintptr_t expected = key;
        (void)atomic_compare_exchange_strong_explicit(
            &g_giant_cgus[i], &expected, (uintptr_t)0u, memory_order_acq_rel, memory_order_acquire);
    }
}
#else
static kova_llvm_bridge_cgu* g_giant_cgus[S_GIANT_CGU_SLOTS];

static void s_mark_giant_cgu(kova_llvm_bridge_cgu* cgu) {
    if (!cgu) return;
    for (uint32_t i = 0u; i < S_GIANT_CGU_SLOTS; ++i) {
        if (g_giant_cgus[i] == cgu || g_giant_cgus[i] == NULL) {
            g_giant_cgus[i] = cgu;
            return;
        }
    }
}

static int s_is_giant_cgu(const kova_llvm_bridge_cgu* cgu) {
    if (!cgu) return 0;
    for (uint32_t i = 0u; i < S_GIANT_CGU_SLOTS; ++i) {
        if (g_giant_cgus[i] == cgu) return 1;
    }
    return 0;
}

static void s_unmark_giant_cgu(const kova_llvm_bridge_cgu* cgu) {
    if (!cgu) return;
    for (uint32_t i = 0u; i < S_GIANT_CGU_SLOTS; ++i) {
        if (g_giant_cgus[i] == cgu) g_giant_cgus[i] = NULL;
    }
}
#endif

kova_llvm_bridge_status keel_llvm_bridge_cgu_lower_pir(
    kova_llvm_bridge_cgu* cgu,
    const uint8_t* pir_blob,
    size_t pir_size,
    const kova_llvm_bridge_pir_options* options,
    kova_llvm_bridge_error* error) {
    s_view orig_view;
    if (!s_parse_view(pir_blob, pir_size, &orig_view)) {
        return kova_llvm_bridge_cgu_lower_pir(cgu, pir_blob, pir_size, options, error);
    }

    kova_llvm_bridge_target_info ti = {NULL, NULL};
    kova_llvm_bridge_status st = kova_llvm_bridge_cgu_get_target_info(cgu, &ti, error);
    if (st != KOVA_LLVM_BRIDGE_OK) return st;

    s_layout_calc c64, c32;
    if (!s_build_layout_calc(&orig_view, 8u, &c64) || !s_build_layout_calc(&orig_view, 4u, &c32)) {
        s_free_layout_calc(&c64);
        s_free_layout_calc(&c32);
        s_set_err(error, "seed compat: failed to compute CBPIR type layouts");
        return KOVA_LLVM_BRIDGE_INTERNAL_ERROR;
    }

    uint8_t* upgraded = NULL;
    size_t upgraded_size = 0u;
    if (!s_upgrade_blob_with_layouts(&orig_view, &c64, &c32, &upgraded, &upgraded_size)) {
        s_free_layout_calc(&c64);
        s_free_layout_calc(&c32);
        s_set_err(error, "seed compat: failed to append CBPIR type layout trailer");
        return KOVA_LLVM_BRIDGE_INTERNAL_ERROR;
    }

    const uint8_t* use_blob = upgraded ? upgraded : pir_blob;
    size_t use_size = upgraded ? upgraded_size : pir_size;
    s_view use_view;
    if (!s_parse_view(use_blob, use_size, &use_view)) {
        free(upgraded);
        s_free_layout_calc(&c64);
        s_free_layout_calc(&c32);
        s_set_err(error, "seed compat: failed to re-parse upgraded CBPIR blob");
        return KOVA_LLVM_BRIDGE_INTERNAL_ERROR;
    }
    /* Keep logical extra_count (excluding CLYT trailer) for analysis & C ABI plan. */
    use_view.extra_count = orig_view.extra_count;

    s_cgu_an_owner an;
    if (!s_build_cgu_analysis(&use_view, use_blob, use_size, &an)) {
        s_free_cgu_an(&an);
        free(upgraded);
        s_free_layout_calc(&c64);
        s_free_layout_calc(&c32);
        s_set_err(error, "seed compat: failed to build CguAnalysisV1");
        return KOVA_LLVM_BRIDGE_INTERNAL_ERROR;
    }

    const int use32 = (ti.triple && strncmp(ti.triple, "wasm32", 6) == 0);
    const s_layout_calc* active_lc = use32 ? &c32 : &c64;
    s_cabi_owner cabi;
    if (!s_build_c_abi_plan(active_lc, an.flags, ti.triple, &cabi)) {
        s_free_cabi(&cabi);
        s_free_cgu_an(&an);
        free(upgraded);
        s_free_layout_calc(&c64);
        s_free_layout_calc(&c32);
        s_set_err(error, "seed compat: failed to build CAbiPlanV1");
        return KOVA_LLVM_BRIDGE_INTERNAL_ERROR;
    }

    st = kova_llvm_bridge_cgu_set_c_abi_plan(cgu, &cabi.plan, error);
    if (st == KOVA_LLVM_BRIDGE_OK) {
        st = kova_llvm_bridge_cgu_lower_pir_analyzed(cgu, use_blob, use_size, options, &an.an, error);
        kova_llvm_bridge_error clear_err;
        (void)kova_llvm_bridge_cgu_set_c_abi_plan(cgu, NULL, &clear_err);
    }
    if (st == KOVA_LLVM_BRIDGE_OK && (pir_size >= (4u * 1024u * 1024u) || orig_view.func_count >= 2500u)) {
        s_mark_giant_cgu(cgu);
    }

    s_free_cabi(&cabi);
    s_free_cgu_an(&an);
    free(upgraded);
    s_free_layout_calc(&c64);
    s_free_layout_calc(&c32);
    return st;
}

kova_llvm_bridge_status keel_llvm_bridge_cgu_load_portable_bitcode(
    kova_llvm_bridge_cgu* cgu, const char* path, kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_cgu_load_portable_bitcode(cgu, path, error);
}

kova_llvm_bridge_status keel_llvm_bridge_cgu_optimize(
    kova_llvm_bridge_cgu* cgu, uint32_t opt_level, kova_llvm_bridge_error* error) {
    if (opt_level > 0u && s_is_giant_cgu(cgu)) {
        return KOVA_LLVM_BRIDGE_OK;
    }
    uint32_t capped = (opt_level > 2u) ? 2u : opt_level;
    return kova_llvm_bridge_cgu_optimize(cgu, capped, error);
}

kova_llvm_bridge_status keel_llvm_bridge_cgu_optimize_sanitized(
    kova_llvm_bridge_cgu* cgu,
    uint32_t opt_level,
    uint32_t sanitizer,
    kova_llvm_bridge_error* error) {
    if (sanitizer == 0u && opt_level > 0u && s_is_giant_cgu(cgu)) {
        return KOVA_LLVM_BRIDGE_OK;
    }
    uint32_t capped = (opt_level > 2u) ? 2u : opt_level;
    return kova_llvm_bridge_cgu_optimize_sanitized(cgu, capped, sanitizer, error);
}

kova_llvm_bridge_status keel_llvm_bridge_cgu_run_coroutine_passes(
    kova_llvm_bridge_cgu* cgu, kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_cgu_run_coroutine_passes(cgu, error);
}

kova_llvm_bridge_status keel_llvm_bridge_cgu_emit_ir(
    kova_llvm_bridge_cgu* cgu, const char* output_path, kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_cgu_emit_ir(cgu, output_path, error);
}

kova_llvm_bridge_status keel_llvm_bridge_cgu_emit_bitcode(
    kova_llvm_bridge_cgu* cgu,
    const char* output_path,
    uint32_t thin_lto,
    kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_cgu_emit_bitcode(cgu, output_path, thin_lto, error);
}

kova_llvm_bridge_status keel_llvm_bridge_cgu_emit_object(
    kova_llvm_bridge_cgu* cgu,
    const char* output_path,
    const char* split_dwarf_output_path,
    kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_cgu_emit_object(cgu, output_path, split_dwarf_output_path, error);
}

void keel_llvm_bridge_cgu_destroy(kova_llvm_bridge_cgu* cgu) {
    s_unmark_giant_cgu(cgu);
    kova_llvm_bridge_cgu_destroy(cgu);
#if defined(__GLIBC__)
    (void)malloc_trim(0);
#endif
}

kova_llvm_bridge_status keel_llvm_bridge_write_archive(
    const char* output_path,
    const char* const* member_paths,
    size_t member_count,
    kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_write_archive(output_path, member_paths, member_count, error);
}

kova_llvm_bridge_status keel_llvm_bridge_link_native(
    const kova_llvm_bridge_link_options* options, kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_link_native(options, error);
}

kova_llvm_bridge_status keel_llvm_bridge_link_wasm(
    const kova_llvm_bridge_link_options* options, kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_link_wasm(options, error);
}

kova_llvm_bridge_status keel_llvm_bridge_jitlink_hotpatch(
    const char* object_path,
    const char* uds_socket_path,
    const char* entry_symbol,
    uint32_t slot_index,
    uint64_t addr_hint,
    uint64_t* out_entry_addr,
    uint64_t* out_epoch,
    kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_jitlink_hotpatch(
        object_path,
        uds_socket_path,
        entry_symbol,
        slot_index,
        addr_hint,
        out_entry_addr,
        out_epoch,
        error);
}

kova_llvm_bridge_status keel_llvm_bridge_jit_run_objects(
    const char* const* object_paths,
    size_t object_count,
    const char* runtime_dylib_path,
    int argc,
    const char* const* argv,
    int* out_exit_code,
    char* error_buf) {
    return kova_llvm_bridge_jit_run_objects(
        object_paths, object_count, runtime_dylib_path, argc, argv, out_exit_code, error_buf);
}
