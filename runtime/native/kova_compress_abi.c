#include "kova_compress_abi.h"
#include <stdbool.h>

#if defined(__wasm__)
#include "kova_pal_tls.h"

/* The Zstd cache registers only after native allocation. Wasm never creates
 * a native context, but its shared call sites still reference this symbol. */
void keel_tls_register(void* cell, void (*destroy)(void*)) {
    (void)cell;
    (void)destroy;
}

/* Freestanding / WebAssembly stub: zero native library bloat, forces pure-Kova fallback. */
uint32_t kova_compress_caps(void) { return 0u; }
void kova_compress_set_native_disabled(int32_t disabled) { (void)disabled; }
void kova_compress_free(uint8_t* ptr) { (void)ptr; }
void kova_compress_copy_to_offset(uint8_t* dst, size_t dst_offset, const uint8_t* src, size_t len) {
    if (!dst || !src || len == 0) return;
    for (size_t i = 0; i < len; ++i) {
        dst[dst_offset + i] = src[i];
    }
}

static bool kova_wasm_add_overflow(size_t a, size_t b, size_t* out) {
    if (a > SIZE_MAX - b) return true;
    *out = a + b;
    return false;
}

size_t kova_compress_zstd_bound(size_t in_len) {
    size_t t = 0;
    if (kova_wasm_add_overflow(in_len, in_len >> 8, &t)) return 0u;
    if (kova_wasm_add_overflow(t, 512u, &t)) return 0u;
    return t;
}
size_t kova_compress_lz4_bound(size_t in_len) {
    size_t t = 0;
    if (kova_wasm_add_overflow(in_len, in_len / 255u, &t)) return 0u;
    if (kova_wasm_add_overflow(t, 64u, &t)) return 0u;
    return t;
}
size_t kova_compress_lz4_block_bound(size_t in_len) {
    if (in_len > 0x7E000000u) return 0u;
    size_t t = 0;
    if (kova_wasm_add_overflow(in_len, in_len / 255u, &t)) return 0u;
    if (kova_wasm_add_overflow(t, 16u, &t)) return 0u;
    return t;
}
size_t kova_compress_deflate_bound(size_t in_len) {
    size_t blocks = (in_len / 16384u) + 1u;
    if (blocks > SIZE_MAX / 5u) return 0u;
    size_t t = 0;
    if (kova_wasm_add_overflow(in_len, blocks * 5u, &t)) return 0u;
    if (kova_wasm_add_overflow(t, 32u, &t)) return 0u;
    return t;
}
size_t kova_compress_gzip_bound(size_t in_len) {
    size_t b = kova_compress_deflate_bound(in_len);
    size_t t = 0;
    if (b == 0u || kova_wasm_add_overflow(b, 32u, &t)) return 0u;
    return t;
}
size_t kova_compress_zlib_bound(size_t in_len) {
    size_t b = kova_compress_deflate_bound(in_len);
    size_t t = 0;
    if (b == 0u || kova_wasm_add_overflow(b, 16u, &t)) return 0u;
    return t;
}

static int32_t kova_wasm_unavail_into(size_t* out_len) {
    if (out_len) *out_len = 0;
    return KOVA_COMPRESS_UNAVAILABLE;
}

static int32_t kova_wasm_unavail_alloc(uint8_t** out_ptr, size_t* out_len) {
    if (out_ptr) *out_ptr = NULL;
    if (out_len) *out_len = 0;
    return KOVA_COMPRESS_UNAVAILABLE;
}

int32_t kova_compress_zstd_into(const uint8_t* in, size_t in_len, int32_t level, uint8_t* out, size_t out_cap, size_t* out_len) {
    (void)in; (void)in_len; (void)level; (void)out; (void)out_cap;
    return kova_wasm_unavail_into(out_len);
}
int32_t kova_decompress_zstd_into(const uint8_t* in, size_t in_len, uint8_t* out, size_t out_cap, size_t* out_len) {
    (void)in; (void)in_len; (void)out; (void)out_cap;
    return kova_wasm_unavail_into(out_len);
}
int32_t kova_compress_lz4_into(const uint8_t* in, size_t in_len, int32_t level, uint8_t* out, size_t out_cap, size_t* out_len) {
    (void)in; (void)in_len; (void)level; (void)out; (void)out_cap;
    return kova_wasm_unavail_into(out_len);
}
int32_t kova_decompress_lz4_into(const uint8_t* in, size_t in_len, uint8_t* out, size_t out_cap, size_t* out_len) {
    (void)in; (void)in_len; (void)out; (void)out_cap;
    return kova_wasm_unavail_into(out_len);
}
int32_t kova_compress_lz4_block_into(const uint8_t* in, size_t in_len, int32_t level, uint8_t* out, size_t out_cap, size_t* out_len) {
    (void)in; (void)in_len; (void)level; (void)out; (void)out_cap;
    return kova_wasm_unavail_into(out_len);
}
int32_t kova_decompress_lz4_block_into(const uint8_t* in, size_t in_len, uint8_t* out, size_t out_cap, size_t* out_len) {
    (void)in; (void)in_len; (void)out; (void)out_cap;
    return kova_wasm_unavail_into(out_len);
}
int32_t kova_compress_deflate_into(int32_t format, const uint8_t* in, size_t in_len, int32_t level, uint8_t* out, size_t out_cap, size_t* out_len) {
    (void)format; (void)in; (void)in_len; (void)level; (void)out; (void)out_cap;
    return kova_wasm_unavail_into(out_len);
}
int32_t kova_decompress_deflate_into(int32_t format, const uint8_t* in, size_t in_len, size_t max_members, uint8_t* out, size_t out_cap, size_t* out_len) {
    (void)format; (void)in; (void)in_len; (void)max_members; (void)out; (void)out_cap;
    return kova_wasm_unavail_into(out_len);
}

int32_t kova_compress_zstd_alloc(const uint8_t* in, size_t in_len, int32_t level, uint8_t** out_ptr, size_t* out_len) {
    (void)in; (void)in_len; (void)level;
    return kova_wasm_unavail_alloc(out_ptr, out_len);
}
int32_t kova_decompress_zstd_alloc(const uint8_t* in, size_t in_len, size_t max_output_bytes, uint8_t** out_ptr, size_t* out_len) {
    (void)in; (void)in_len; (void)max_output_bytes;
    return kova_wasm_unavail_alloc(out_ptr, out_len);
}
int32_t kova_compress_lz4_alloc(const uint8_t* in, size_t in_len, int32_t level, uint8_t** out_ptr, size_t* out_len) {
    (void)in; (void)in_len; (void)level;
    return kova_wasm_unavail_alloc(out_ptr, out_len);
}
int32_t kova_decompress_lz4_alloc(const uint8_t* in, size_t in_len, size_t max_output_bytes, uint8_t** out_ptr, size_t* out_len) {
    (void)in; (void)in_len; (void)max_output_bytes;
    return kova_wasm_unavail_alloc(out_ptr, out_len);
}
int32_t kova_compress_deflate_alloc(int32_t format, const uint8_t* in, size_t in_len, int32_t level, uint8_t** out_ptr, size_t* out_len) {
    (void)format; (void)in; (void)in_len; (void)level;
    return kova_wasm_unavail_alloc(out_ptr, out_len);
}
int32_t kova_decompress_deflate_alloc(int32_t format, const uint8_t* in, size_t in_len, size_t max_output_bytes, size_t max_members, uint8_t** out_ptr, size_t* out_len) {
    (void)format; (void)in; (void)in_len; (void)max_output_bytes; (void)max_members;
    return kova_wasm_unavail_alloc(out_ptr, out_len);
}

void* kova_zstd_encoder_new(int32_t level, int32_t* err_out) {
    (void)level;
    if (err_out) *err_out = KOVA_COMPRESS_UNAVAILABLE;
    return NULL;
}
void kova_zstd_encoder_free(void* handle) { (void)handle; }
int32_t kova_zstd_encoder_set_level(void* handle, int32_t level) {
    (void)handle; (void)level;
    return KOVA_COMPRESS_UNAVAILABLE;
}
void kova_zstd_encoder_reset(void* handle) { (void)handle; }
int32_t kova_zstd_encoder_compress_into(void* handle, const uint8_t* in, size_t in_len, uint8_t* out, size_t out_cap, size_t* out_len) {
    (void)handle; (void)in; (void)in_len; (void)out; (void)out_cap;
    return kova_wasm_unavail_into(out_len);
}
int32_t kova_zstd_encoder_compress_alloc(void* handle, const uint8_t* in, size_t in_len, uint8_t** out_ptr, size_t* out_len) {
    (void)handle; (void)in; (void)in_len;
    return kova_wasm_unavail_alloc(out_ptr, out_len);
}

void* kova_zstd_decoder_new(int32_t* err_out) {
    if (err_out) *err_out = KOVA_COMPRESS_UNAVAILABLE;
    return NULL;
}
void kova_zstd_decoder_free(void* handle) { (void)handle; }
void kova_zstd_decoder_reset(void* handle) { (void)handle; }
int32_t kova_zstd_decoder_decompress_into(void* handle, const uint8_t* in, size_t in_len, uint8_t* out, size_t out_cap, size_t* out_len) {
    (void)handle; (void)in; (void)in_len; (void)out; (void)out_cap;
    return kova_wasm_unavail_into(out_len);
}
int32_t kova_zstd_decoder_decompress_alloc(void* handle, const uint8_t* in, size_t in_len, size_t max_output_bytes, uint8_t** out_ptr, size_t* out_len) {
    (void)handle; (void)in; (void)in_len; (void)max_output_bytes;
    return kova_wasm_unavail_alloc(out_ptr, out_len);
}

void* kova_deflate_codec_new(int32_t level, int32_t* err_out) {
    (void)level;
    if (err_out) *err_out = KOVA_COMPRESS_UNAVAILABLE;
    return NULL;
}
void kova_deflate_codec_free(void* handle) { (void)handle; }
int32_t kova_deflate_codec_compress_into(void* handle, int32_t format, const uint8_t* in, size_t in_len, uint8_t* out, size_t out_cap, size_t* out_len) {
    (void)handle; (void)format; (void)in; (void)in_len; (void)out; (void)out_cap;
    return kova_wasm_unavail_into(out_len);
}
int32_t kova_deflate_codec_compress_alloc(void* handle, int32_t format, const uint8_t* in, size_t in_len, uint8_t** out_ptr, size_t* out_len) {
    (void)handle; (void)format; (void)in; (void)in_len;
    return kova_wasm_unavail_alloc(out_ptr, out_len);
}
int32_t kova_deflate_codec_decompress_into(void* handle, int32_t format, const uint8_t* in, size_t in_len, size_t max_members, uint8_t* out, size_t out_cap, size_t* out_len) {
    (void)handle; (void)format; (void)in; (void)in_len; (void)max_members; (void)out; (void)out_cap;
    return kova_wasm_unavail_into(out_len);
}
int32_t kova_deflate_codec_decompress_alloc(void* handle, int32_t format, const uint8_t* in, size_t in_len, size_t max_output_bytes, size_t max_members, uint8_t** out_ptr, size_t* out_len) {
    (void)handle; (void)format; (void)in; (void)in_len; (void)max_output_bytes; (void)max_members;
    return kova_wasm_unavail_alloc(out_ptr, out_len);
}

#else /* Native host build */

#include <limits.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#else
#include <pthread.h>
#endif

#if defined(KOVA_HAS_NATIVE_ZSTD) && KOVA_HAS_NATIVE_ZSTD
#include <zstd.h>
#include <zstd_errors.h>
#endif

#if defined(KOVA_HAS_NATIVE_LZ4) && KOVA_HAS_NATIVE_LZ4
#include <lz4.h>
#include <lz4hc.h>
#define LZ4F_STATIC_LINKING_ONLY
#include <lz4frame.h>
/* Align LZ4 block fast vs HC threshold with LZ4F_compressFrame: levels 0..2
 * use fast LZ4_compress_default and levels 3..12 use LZ4_compress_HC (vendored
 * lz4 1.10.0 sets LZ4HC_CLEVEL_MIN=2, which would otherwise route level 2 to HC). */
#define KOVA_LZ4_HC_MIN_LEVEL 3
#endif

#if defined(KOVA_HAS_NATIVE_LIBDEFLATE) && KOVA_HAS_NATIVE_LIBDEFLATE
#include <libdeflate.h>
#endif

enum {
    KOVA_COMPRESS_SCRATCH_BYTES = 16384u,
    KOVA_ZSTD_MIN_LEVEL         = -7,
    KOVA_ZSTD_MAX_LEVEL         = 22,
    KOVA_ZSTD_DEFAULT_LEVEL     = 3,
    KOVA_LZ4_MIN_LEVEL          = 0,
    KOVA_LZ4_MAX_LEVEL          = 12,
    KOVA_DEFLATE_MIN_LEVEL      = 0,
    KOVA_DEFLATE_MAX_LEVEL      = 12,
};

static _Atomic int32_t g_kova_compress_disabled = 0;
static _Atomic int32_t g_kova_compress_env_disabled = 0;

#if defined(_WIN32)
static INIT_ONCE g_kova_compress_env_once = INIT_ONCE_STATIC_INIT;
static BOOL CALLBACK kova_compress_init_env_cb(PINIT_ONCE once, PVOID param, PVOID* ctx) {
    (void)once; (void)param; (void)ctx;
    const char* v = getenv("KOVA_COMPRESS_DISABLE_NATIVE");
    if (v && v[0] == '1' && v[1] == '\0') {
        atomic_store_explicit(&g_kova_compress_env_disabled, 1, memory_order_release);
    }
    return TRUE;
}
#else
static pthread_once_t g_kova_compress_env_once = PTHREAD_ONCE_INIT;
static void kova_compress_init_env_cb(void) {
    const char* v = getenv("KOVA_COMPRESS_DISABLE_NATIVE");
    if (v && v[0] == '1' && v[1] == '\0') {
        atomic_store_explicit(&g_kova_compress_env_disabled, 1, memory_order_release);
    }
}
#endif

void kova_compress_set_native_disabled(int32_t disabled) {
    atomic_store_explicit(&g_kova_compress_disabled, disabled ? 1 : 0, memory_order_relaxed);
}

static bool kova_compress_native_disabled(void) {
    if (atomic_load_explicit(&g_kova_compress_disabled, memory_order_relaxed) != 0) {
        return true;
    }
#if defined(_WIN32)
    (void)InitOnceExecuteOnce(&g_kova_compress_env_once, kova_compress_init_env_cb, NULL, NULL);
#else
    (void)pthread_once(&g_kova_compress_env_once, kova_compress_init_env_cb);
#endif
    return atomic_load_explicit(&g_kova_compress_env_disabled, memory_order_acquire) != 0;
}

#if !defined(KOVA_HAS_NATIVE_ZSTD) || !KOVA_HAS_NATIVE_ZSTD || \
    !defined(KOVA_HAS_NATIVE_LZ4) || !KOVA_HAS_NATIVE_LZ4 || \
    !defined(KOVA_HAS_NATIVE_LIBDEFLATE) || !KOVA_HAS_NATIVE_LIBDEFLATE
static bool kova_add_sz_overflow(size_t a, size_t b, size_t* out) {
    if (a > SIZE_MAX - b) return true;
    *out = a + b;
    return false;
}
#endif

#if defined(KOVA_HAS_NATIVE_LZ4) && KOVA_HAS_NATIVE_LZ4
static size_t kova_compress_min_sz(size_t a, size_t b) {
    return a < b ? a : b;
}
#endif

static bool kova_check_into_args(
    const uint8_t* in, size_t in_len,
    uint8_t* out, size_t out_cap, size_t* out_len) {
    if (!out_len) return false;
    *out_len = 0;
    if (in_len > 0 && !in) return false;
    if (out_cap > 0 && !out) return false;
    return true;
}

static bool kova_check_alloc_args(
    const uint8_t* in, size_t in_len,
    uint8_t** out_ptr, size_t* out_len) {
    if (!out_ptr || !out_len) return false;
    *out_ptr = NULL;
    *out_len = 0;
    if (in_len > 0 && !in) return false;
    return true;
}

void kova_compress_free(uint8_t* ptr) {
    if (ptr) free(ptr);
}

void kova_compress_copy_to_offset(
    uint8_t* dst, size_t dst_offset, const uint8_t* src, size_t len) {
    if (len == 0 || !dst || !src) return;
    memcpy(dst + dst_offset, src, len);
}

#if defined(KOVA_HAS_NATIVE_LZ4) && KOVA_HAS_NATIVE_LZ4
typedef struct {
    uint8_t* data;
    size_t   len;
    size_t   cap;
    size_t   max_bytes;
} kova_cbuf_t;

static void kova_cbuf_init(kova_cbuf_t* buf, size_t max_bytes) {
    buf->data = NULL;
    buf->len = 0;
    buf->cap = 0;
    buf->max_bytes = max_bytes;
}

static void kova_cbuf_free(kova_cbuf_t* buf) {
    if (buf->data) {
        free(buf->data);
        buf->data = NULL;
    }
    buf->len = 0;
    buf->cap = 0;
}

static int32_t kova_cbuf_append(kova_cbuf_t* buf, const uint8_t* src, size_t n) {
    if (n == 0) return KOVA_COMPRESS_OK;
    if (n > buf->max_bytes - buf->len) {
        return KOVA_COMPRESS_OUTPUT_TOO_LARGE;
    }
    size_t needed = buf->len + n;
    if (needed > buf->cap) {
        size_t next_cap = buf->cap ? buf->cap : 4096u;
        while (next_cap < needed) {
            if (next_cap > buf->max_bytes / 2u) {
                next_cap = buf->max_bytes;
                break;
            }
            next_cap *= 2u;
        }
        if (next_cap > buf->max_bytes) next_cap = buf->max_bytes;
        if (next_cap < needed) next_cap = needed;
        uint8_t* grown = (uint8_t*)realloc(buf->data, next_cap);
        if (!grown) return KOVA_COMPRESS_SYSTEM;
        buf->data = grown;
        buf->cap = next_cap;
    }
    memcpy(buf->data + buf->len, src, n);
    buf->len = needed;
    return KOVA_COMPRESS_OK;
}

static int32_t kova_cbuf_finish(kova_cbuf_t* buf, uint8_t** out_ptr, size_t* out_len) {
    if (buf->len == 0) {
        kova_cbuf_free(buf);
        *out_ptr = NULL;
        *out_len = 0;
        return KOVA_COMPRESS_OK;
    }
    *out_ptr = buf->data;
    *out_len = buf->len;
    buf->data = NULL;
    buf->len = 0;
    buf->cap = 0;
    return KOVA_COMPRESS_OK;
}
#endif

/* ========================================================================== */
/* Zstandard Backend                                                          */
/* ========================================================================== */

static bool kova_zstd_level_valid(int32_t level) {
    return level >= KOVA_ZSTD_MIN_LEVEL && level <= KOVA_ZSTD_MAX_LEVEL;
}

#if defined(KOVA_HAS_NATIVE_ZSTD) && KOVA_HAS_NATIVE_ZSTD

static int kova_zstd_effective_level(int32_t level) {
    return (level == 0) ? KOVA_ZSTD_DEFAULT_LEVEL : (int)level;
}

typedef struct {
    ZSTD_CCtx* cctx;
    int32_t level;
} kova_zstd_encoder_t;

typedef struct {
    ZSTD_DCtx* dctx;
} kova_zstd_decoder_t;

static int32_t kova_zstd_map_err(size_t code) {
    ZSTD_ErrorCode ec = ZSTD_getErrorCode(code);
    switch (ec) {
        case ZSTD_error_dstSize_tooSmall:
            return KOVA_COMPRESS_OUTPUT_TOO_LARGE;
        case ZSTD_error_checksum_wrong:
            return KOVA_COMPRESS_CHECKSUM_MISMATCH;
        case ZSTD_error_parameter_outOfBound:
            return KOVA_COMPRESS_INVALID_LEVEL;
        case ZSTD_error_memory_allocation:
            return KOVA_COMPRESS_SYSTEM;
        default:
            return KOVA_COMPRESS_CORRUPT_DATA;
    }
}

size_t kova_compress_zstd_bound(size_t in_len) {
    size_t b = ZSTD_compressBound(in_len);
    if (ZSTD_isError(b) || b < in_len) return 0u;
    return b;
}

static int32_t kova_zstd_cctx_configure(ZSTD_CCtx* cctx, int32_t level) {
    if (!kova_zstd_level_valid(level)) return KOVA_COMPRESS_INVALID_LEVEL;
    (void)ZSTD_CCtx_reset(cctx, ZSTD_reset_session_only);
    size_t r1 = ZSTD_CCtx_setParameter(cctx, ZSTD_c_compressionLevel, kova_zstd_effective_level(level));
    size_t r2 = ZSTD_CCtx_setParameter(cctx, ZSTD_c_checksumFlag, 1);
    if (ZSTD_isError(r1) || ZSTD_isError(r2)) return KOVA_COMPRESS_INVALID_LEVEL;
    return KOVA_COMPRESS_OK;
}

static int32_t kova_zstd_cctx_compress_into_impl(
    ZSTD_CCtx* cctx, const uint8_t* in, size_t in_len,
    uint8_t* out, size_t out_cap, size_t* out_len) {
    uint8_t dummy_in = 0;
    uint8_t dummy_out = 0;
    const void* src = (in_len > 0) ? (const void*)in : (const void*)&dummy_in;
    void* dst = (out_cap > 0) ? (void*)out : (void*)&dummy_out;
    size_t written = ZSTD_compress2(cctx, dst, out_cap, src, in_len);
    if (ZSTD_isError(written)) {
        (void)ZSTD_CCtx_reset(cctx, ZSTD_reset_session_only);
        return kova_zstd_map_err(written);
    }
    *out_len = written;
    return KOVA_COMPRESS_OK;
}

static int32_t kova_zstd_cctx_compress_alloc_impl(
    ZSTD_CCtx* cctx, const uint8_t* in, size_t in_len,
    uint8_t** out_ptr, size_t* out_len) {
    size_t bound = kova_compress_zstd_bound(in_len);
    if (bound == 0u || bound < in_len) return KOVA_COMPRESS_SYSTEM;
    uint8_t* dst = (uint8_t*)malloc(bound);
    if (!dst) return KOVA_COMPRESS_SYSTEM;

    size_t written = 0;
    int32_t rc = kova_zstd_cctx_compress_into_impl(cctx, in, in_len, dst, bound, &written);
    if (rc != KOVA_COMPRESS_OK) {
        free(dst);
        return rc;
    }
    *out_ptr = dst;
    *out_len = written;
    return KOVA_COMPRESS_OK;
}

/* Pre-scan Zstd frame headers without allocating to:
 * 1) Reject frames whose declared content size exceeds `max_output_bytes` immediately (0 alloc).
 * 2) Compute exact total output size when all frames are complete and declare known content sizes. */
static int32_t kova_zstd_scan_frames(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    size_t* known_total_out, bool* all_known_out) {
    size_t pos = 0u;
    size_t total = 0u;
    bool all_known = true;
    while (pos < in_len) {
        size_t rem = in_len - pos;
        unsigned long long fcs = ZSTD_getFrameContentSize(in + pos, rem);
        if (fcs == ZSTD_CONTENTSIZE_ERROR) {
            all_known = false;
            break;
        }
        if (fcs == ZSTD_CONTENTSIZE_UNKNOWN) {
            all_known = false;
        } else {
            if (fcs > (unsigned long long)(max_output_bytes - total)) {
                return KOVA_COMPRESS_OUTPUT_TOO_LARGE;
            }
            total += (size_t)fcs;
        }
        size_t frame_csize = ZSTD_findFrameCompressedSize(in + pos, rem);
        if (ZSTD_isError(frame_csize) || frame_csize == 0u || frame_csize > rem) {
            all_known = false;
            break;
        }
        pos += frame_csize;
    }
    if (known_total_out) *known_total_out = total;
    if (all_known_out) *all_known_out = all_known && (pos == in_len);
    return KOVA_COMPRESS_OK;
}

static int32_t kova_zstd_dctx_decompress_into_impl(
    ZSTD_DCtx* dctx, const uint8_t* in, size_t in_len,
    uint8_t* out, size_t out_cap, size_t* out_len) {
    if (in_len == 0u) return KOVA_COMPRESS_CORRUPT_DATA;

    int32_t scan_rc = kova_zstd_scan_frames(in, in_len, out_cap, NULL, NULL);
    if (scan_rc != KOVA_COMPRESS_OK) return scan_rc;

    size_t r = ZSTD_DCtx_reset(dctx, ZSTD_reset_session_only);
    if (ZSTD_isError(r)) return KOVA_COMPRESS_SYSTEM;

    /* ZSTD_decompressDCtx decodes single and concatenated frames directly into caller `out`
     * without allocating any internal streaming ring buffer in `dctx`. */
    uint8_t dummy_out = 0;
    void* dst = (out_cap > 0u) ? (void*)out : (void*)&dummy_out;
    size_t decoded = ZSTD_decompressDCtx(dctx, dst, out_cap, in, in_len);
    if (ZSTD_isError(decoded)) {
        (void)ZSTD_DCtx_reset(dctx, ZSTD_reset_session_only);
        return kova_zstd_map_err(decoded);
    }
    *out_len = decoded;
    return KOVA_COMPRESS_OK;
}

static int32_t kova_zstd_dctx_decompress_alloc_impl(
    ZSTD_DCtx* dctx, const uint8_t* in, size_t in_len, size_t max_output_bytes,
    uint8_t** out_ptr, size_t* out_len) {
    if (in_len == 0u) return KOVA_COMPRESS_CORRUPT_DATA;

    size_t known_total = 0u;
    bool all_known = false;
    int32_t scan_rc = kova_zstd_scan_frames(in, in_len, max_output_bytes, &known_total, &all_known);
    if (scan_rc != KOVA_COMPRESS_OK) return scan_rc;

    /* Fast path: complete frame(s) with known total content size <= max_output_bytes
     * and plausible expansion ratio (defeats forged complete-frame header over-allocations). */
    bool direct_alloc_safe = all_known &&
        (known_total <= 262144u || (in_len <= SIZE_MAX / 1024u && known_total <= in_len * 1024u));
    if (direct_alloc_safe) {
        if (known_total == 0u) {
            size_t decoded = 0u;
            int32_t rc = kova_zstd_dctx_decompress_into_impl(dctx, in, in_len, NULL, 0u, &decoded);
            if (rc != KOVA_COMPRESS_OK) return rc;
            *out_ptr = NULL;
            *out_len = 0u;
            return KOVA_COMPRESS_OK;
        }
        uint8_t* dst = (uint8_t*)malloc(known_total);
        if (!dst) return KOVA_COMPRESS_SYSTEM;
        size_t decoded = 0u;
        int32_t rc = kova_zstd_dctx_decompress_into_impl(dctx, in, in_len, dst, known_total, &decoded);
        if (rc != KOVA_COMPRESS_OK) {
            free(dst);
            return rc;
        }
        *out_ptr = dst;
        *out_len = decoded;
        return KOVA_COMPRESS_OK;
    }

    if (max_output_bytes == 0u) {
        size_t decoded = 0u;
        int32_t rc = kova_zstd_dctx_decompress_into_impl(dctx, in, in_len, NULL, 0u, &decoded);
        if (rc != KOVA_COMPRESS_OK) return rc;
        *out_ptr = NULL;
        *out_len = 0u;
        return KOVA_COMPRESS_OK;
    }

    /* Streaming / unknown-FCS fallback: bounded geometric growth via ZSTD_decompressDCtx.
     * Never allocates internal window/ring buffers on `dctx`, defeating 10-byte 128 MiB window bombs. */
    size_t cap = 4096u;
    if (in_len <= SIZE_MAX / 4u && in_len * 4u > cap) {
        cap = in_len * 4u;
    }
    if (cap > max_output_bytes) {
        cap = max_output_bytes;
    }

    for (;;) {
        uint8_t* buf = (uint8_t*)malloc(cap);
        if (!buf) return KOVA_COMPRESS_SYSTEM;
        size_t decoded = 0u;
        int32_t rc = kova_zstd_dctx_decompress_into_impl(dctx, in, in_len, buf, cap, &decoded);
        if (rc == KOVA_COMPRESS_OK) {
            if (decoded == 0u) {
                free(buf);
                *out_ptr = NULL;
                *out_len = 0u;
            } else {
                *out_ptr = buf;
                *out_len = decoded;
            }
            return KOVA_COMPRESS_OK;
        }
        free(buf);
        if (rc != KOVA_COMPRESS_OUTPUT_TOO_LARGE || cap >= max_output_bytes) {
            return rc;
        }
        if (cap > max_output_bytes / 2u) {
            cap = max_output_bytes;
        } else {
            cap *= 2u;
        }
    }
}

int32_t kova_compress_zstd_into(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t* out, size_t out_cap, size_t* out_len) {
    if (!kova_check_into_args(in, in_len, out, out_cap, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!kova_zstd_level_valid(level)) return KOVA_COMPRESS_INVALID_LEVEL;
    if (kova_compress_native_disabled()) return KOVA_COMPRESS_UNAVAILABLE;

    ZSTD_CCtx* cctx = ZSTD_createCCtx();
    if (!cctx) return KOVA_COMPRESS_SYSTEM;
    int32_t rc = kova_zstd_cctx_configure(cctx, level);
    if (rc == KOVA_COMPRESS_OK) {
        rc = kova_zstd_cctx_compress_into_impl(cctx, in, in_len, out, out_cap, out_len);
    }
    ZSTD_freeCCtx(cctx);
    return rc;
}

int32_t kova_decompress_zstd_into(
    const uint8_t* in, size_t in_len,
    uint8_t* out, size_t out_cap, size_t* out_len) {
    if (!kova_check_into_args(in, in_len, out, out_cap, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (kova_compress_native_disabled()) return KOVA_COMPRESS_UNAVAILABLE;

    ZSTD_DCtx* dctx = ZSTD_createDCtx();
    if (!dctx) return KOVA_COMPRESS_SYSTEM;
    int32_t rc = kova_zstd_dctx_decompress_into_impl(dctx, in, in_len, out, out_cap, out_len);
    ZSTD_freeDCtx(dctx);
    return rc;
}

int32_t kova_compress_zstd_alloc(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t** out_ptr, size_t* out_len) {
    if (!kova_check_alloc_args(in, in_len, out_ptr, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!kova_zstd_level_valid(level)) return KOVA_COMPRESS_INVALID_LEVEL;
    if (kova_compress_native_disabled()) return KOVA_COMPRESS_UNAVAILABLE;

    ZSTD_CCtx* cctx = ZSTD_createCCtx();
    if (!cctx) return KOVA_COMPRESS_SYSTEM;
    int32_t rc = kova_zstd_cctx_configure(cctx, level);
    if (rc == KOVA_COMPRESS_OK) {
        rc = kova_zstd_cctx_compress_alloc_impl(cctx, in, in_len, out_ptr, out_len);
    }
    ZSTD_freeCCtx(cctx);
    return rc;
}

int32_t kova_decompress_zstd_alloc(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    uint8_t** out_ptr, size_t* out_len) {
    if (!kova_check_alloc_args(in, in_len, out_ptr, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (kova_compress_native_disabled()) return KOVA_COMPRESS_UNAVAILABLE;

    ZSTD_DCtx* dctx = ZSTD_createDCtx();
    if (!dctx) return KOVA_COMPRESS_SYSTEM;
    int32_t rc = kova_zstd_dctx_decompress_alloc_impl(dctx, in, in_len, max_output_bytes, out_ptr, out_len);
    ZSTD_freeDCtx(dctx);
    return rc;
}

void* kova_zstd_encoder_new(int32_t level, int32_t* err_out) {
    if (err_out) *err_out = KOVA_COMPRESS_OK;
    if (!kova_zstd_level_valid(level)) {
        if (err_out) *err_out = KOVA_COMPRESS_INVALID_LEVEL;
        return NULL;
    }
    if (kova_compress_native_disabled()) {
        if (err_out) *err_out = KOVA_COMPRESS_UNAVAILABLE;
        return NULL;
    }
    kova_zstd_encoder_t* enc = (kova_zstd_encoder_t*)malloc(sizeof(kova_zstd_encoder_t));
    if (!enc) {
        if (err_out) *err_out = KOVA_COMPRESS_SYSTEM;
        return NULL;
    }
    enc->cctx = ZSTD_createCCtx();
    if (!enc->cctx) {
        free(enc);
        if (err_out) *err_out = KOVA_COMPRESS_SYSTEM;
        return NULL;
    }
    int32_t rc = kova_zstd_cctx_configure(enc->cctx, level);
    if (rc != KOVA_COMPRESS_OK) {
        ZSTD_freeCCtx(enc->cctx);
        free(enc);
        if (err_out) *err_out = rc;
        return NULL;
    }
    enc->level = level;
    return enc;
}

void kova_zstd_encoder_free(void* handle) {
    if (!handle) return;
    kova_zstd_encoder_t* enc = (kova_zstd_encoder_t*)handle;
    if (enc->cctx) ZSTD_freeCCtx(enc->cctx);
    free(enc);
}

int32_t kova_zstd_encoder_set_level(void* handle, int32_t level) {
    if (!kova_zstd_level_valid(level)) return KOVA_COMPRESS_INVALID_LEVEL;
    if (!handle) return KOVA_COMPRESS_UNAVAILABLE;
    kova_zstd_encoder_t* enc = (kova_zstd_encoder_t*)handle;
    int32_t rc = kova_zstd_cctx_configure(enc->cctx, level);
    if (rc == KOVA_COMPRESS_OK) enc->level = level;
    return rc;
}

void kova_zstd_encoder_reset(void* handle) {
    if (!handle) return;
    kova_zstd_encoder_t* enc = (kova_zstd_encoder_t*)handle;
    (void)ZSTD_CCtx_reset(enc->cctx, ZSTD_reset_session_only);
}

int32_t kova_zstd_encoder_compress_into(
    void* handle, const uint8_t* in, size_t in_len,
    uint8_t* out, size_t out_cap, size_t* out_len) {
    if (!kova_check_into_args(in, in_len, out, out_cap, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!handle || kova_compress_native_disabled()) return KOVA_COMPRESS_UNAVAILABLE;
    kova_zstd_encoder_t* enc = (kova_zstd_encoder_t*)handle;
    return kova_zstd_cctx_compress_into_impl(enc->cctx, in, in_len, out, out_cap, out_len);
}

int32_t kova_zstd_encoder_compress_alloc(
    void* handle, const uint8_t* in, size_t in_len,
    uint8_t** out_ptr, size_t* out_len) {
    if (!kova_check_alloc_args(in, in_len, out_ptr, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!handle || kova_compress_native_disabled()) return KOVA_COMPRESS_UNAVAILABLE;
    kova_zstd_encoder_t* enc = (kova_zstd_encoder_t*)handle;
    return kova_zstd_cctx_compress_alloc_impl(enc->cctx, in, in_len, out_ptr, out_len);
}

void* kova_zstd_decoder_new(int32_t* err_out) {
    if (err_out) *err_out = KOVA_COMPRESS_OK;
    if (kova_compress_native_disabled()) {
        if (err_out) *err_out = KOVA_COMPRESS_UNAVAILABLE;
        return NULL;
    }
    kova_zstd_decoder_t* dec = (kova_zstd_decoder_t*)malloc(sizeof(kova_zstd_decoder_t));
    if (!dec) {
        if (err_out) *err_out = KOVA_COMPRESS_SYSTEM;
        return NULL;
    }
    dec->dctx = ZSTD_createDCtx();
    if (!dec->dctx) {
        free(dec);
        if (err_out) *err_out = KOVA_COMPRESS_SYSTEM;
        return NULL;
    }
    return dec;
}

void kova_zstd_decoder_free(void* handle) {
    if (!handle) return;
    kova_zstd_decoder_t* dec = (kova_zstd_decoder_t*)handle;
    if (dec->dctx) ZSTD_freeDCtx(dec->dctx);
    free(dec);
}

void kova_zstd_decoder_reset(void* handle) {
    if (!handle) return;
    kova_zstd_decoder_t* dec = (kova_zstd_decoder_t*)handle;
    (void)ZSTD_DCtx_reset(dec->dctx, ZSTD_reset_session_only);
}

int32_t kova_zstd_decoder_decompress_into(
    void* handle, const uint8_t* in, size_t in_len,
    uint8_t* out, size_t out_cap, size_t* out_len) {
    if (!kova_check_into_args(in, in_len, out, out_cap, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!handle || kova_compress_native_disabled()) return KOVA_COMPRESS_UNAVAILABLE;
    kova_zstd_decoder_t* dec = (kova_zstd_decoder_t*)handle;
    return kova_zstd_dctx_decompress_into_impl(dec->dctx, in, in_len, out, out_cap, out_len);
}

int32_t kova_zstd_decoder_decompress_alloc(
    void* handle, const uint8_t* in, size_t in_len, size_t max_output_bytes,
    uint8_t** out_ptr, size_t* out_len) {
    if (!kova_check_alloc_args(in, in_len, out_ptr, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!handle || kova_compress_native_disabled()) return KOVA_COMPRESS_UNAVAILABLE;
    kova_zstd_decoder_t* dec = (kova_zstd_decoder_t*)handle;
    return kova_zstd_dctx_decompress_alloc_impl(dec->dctx, in, in_len, max_output_bytes, out_ptr, out_len);
}

#else

size_t kova_compress_zstd_bound(size_t in_len) {
    size_t t = 0;
    if (kova_add_sz_overflow(in_len, in_len >> 8, &t)) return 0u;
    if (kova_add_sz_overflow(t, 512u, &t)) return 0u;
    return t;
}
int32_t kova_compress_zstd_into(const uint8_t* in, size_t in_len, int32_t level, uint8_t* out, size_t out_cap, size_t* out_len) {
    if (!kova_check_into_args(in, in_len, out, out_cap, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!kova_zstd_level_valid(level)) return KOVA_COMPRESS_INVALID_LEVEL;
    return KOVA_COMPRESS_UNAVAILABLE;
}
int32_t kova_decompress_zstd_into(const uint8_t* in, size_t in_len, uint8_t* out, size_t out_cap, size_t* out_len) {
    if (!kova_check_into_args(in, in_len, out, out_cap, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    return KOVA_COMPRESS_UNAVAILABLE;
}
int32_t kova_compress_zstd_alloc(const uint8_t* in, size_t in_len, int32_t level, uint8_t** out_ptr, size_t* out_len) {
    if (!kova_check_alloc_args(in, in_len, out_ptr, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!kova_zstd_level_valid(level)) return KOVA_COMPRESS_INVALID_LEVEL;
    return KOVA_COMPRESS_UNAVAILABLE;
}
int32_t kova_decompress_zstd_alloc(const uint8_t* in, size_t in_len, size_t max_output_bytes, uint8_t** out_ptr, size_t* out_len) {
    (void)max_output_bytes;
    if (!kova_check_alloc_args(in, in_len, out_ptr, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    return KOVA_COMPRESS_UNAVAILABLE;
}
void* kova_zstd_encoder_new(int32_t level, int32_t* err_out) {
    if (err_out) *err_out = kova_zstd_level_valid(level) ? KOVA_COMPRESS_UNAVAILABLE : KOVA_COMPRESS_INVALID_LEVEL;
    return NULL;
}
void kova_zstd_encoder_free(void* handle) { (void)handle; }
int32_t kova_zstd_encoder_set_level(void* handle, int32_t level) {
    (void)handle;
    return kova_zstd_level_valid(level) ? KOVA_COMPRESS_UNAVAILABLE : KOVA_COMPRESS_INVALID_LEVEL;
}
void kova_zstd_encoder_reset(void* handle) { (void)handle; }
int32_t kova_zstd_encoder_compress_into(void* handle, const uint8_t* in, size_t in_len, uint8_t* out, size_t out_cap, size_t* out_len) {
    (void)handle;
    if (!kova_check_into_args(in, in_len, out, out_cap, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    return KOVA_COMPRESS_UNAVAILABLE;
}
int32_t kova_zstd_encoder_compress_alloc(void* handle, const uint8_t* in, size_t in_len, uint8_t** out_ptr, size_t* out_len) {
    (void)handle;
    if (!kova_check_alloc_args(in, in_len, out_ptr, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    return KOVA_COMPRESS_UNAVAILABLE;
}
void* kova_zstd_decoder_new(int32_t* err_out) {
    if (err_out) *err_out = KOVA_COMPRESS_UNAVAILABLE;
    return NULL;
}
void kova_zstd_decoder_free(void* handle) { (void)handle; }
void kova_zstd_decoder_reset(void* handle) { (void)handle; }
int32_t kova_zstd_decoder_decompress_into(void* handle, const uint8_t* in, size_t in_len, uint8_t* out, size_t out_cap, size_t* out_len) {
    (void)handle;
    if (!kova_check_into_args(in, in_len, out, out_cap, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    return KOVA_COMPRESS_UNAVAILABLE;
}
int32_t kova_zstd_decoder_decompress_alloc(void* handle, const uint8_t* in, size_t in_len, size_t max_output_bytes, uint8_t** out_ptr, size_t* out_len) {
    (void)handle; (void)max_output_bytes;
    if (!kova_check_alloc_args(in, in_len, out_ptr, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    return KOVA_COMPRESS_UNAVAILABLE;
}

#endif /* KOVA_HAS_NATIVE_ZSTD */

/* ========================================================================== */
/* LZ4 Backend (Frame Format + Raw Block)                                     */
/* ========================================================================== */

static bool kova_lz4_level_valid(int32_t level) {
    return level >= KOVA_LZ4_MIN_LEVEL && level <= KOVA_LZ4_MAX_LEVEL;
}

#if defined(KOVA_HAS_NATIVE_LZ4) && KOVA_HAS_NATIVE_LZ4

static LZ4F_preferences_t kova_lz4_make_prefs(size_t in_len, int32_t level) {
    LZ4F_preferences_t prefs;
    memset(&prefs, 0, sizeof(prefs));
    /* Match pure-Kova LZ4 wire profile: 64 KiB independent blocks + content size + XXH32 checksum. */
    prefs.frameInfo.blockSizeID = LZ4F_max64KB;
    prefs.frameInfo.blockMode = LZ4F_blockIndependent;
    prefs.frameInfo.contentChecksumFlag = LZ4F_contentChecksumEnabled;
    prefs.frameInfo.contentSize = (unsigned long long)in_len;
    prefs.compressionLevel = (int)level;
    return prefs;
}

static int32_t kova_lz4f_map_err(size_t code) {
    LZ4F_errorCodes ec = LZ4F_getErrorCode(code);
    switch (ec) {
        case LZ4F_ERROR_headerChecksum_invalid:
        case LZ4F_ERROR_blockChecksum_invalid:
        case LZ4F_ERROR_contentChecksum_invalid:
            return KOVA_COMPRESS_CHECKSUM_MISMATCH;
        case LZ4F_ERROR_allocation_failed:
            return KOVA_COMPRESS_SYSTEM;
        default:
            return KOVA_COMPRESS_CORRUPT_DATA;
    }
}

size_t kova_compress_lz4_bound(size_t in_len) {
    /* Guard against 32-bit unsigned nbFullBlocks truncation (srcSize >= 2^48)
     * in LZ4F_compressFrameBound and size_t wraparound on 32/64-bit hosts. */
    const size_t max_safe_blocks = (size_t)UINT32_MAX - 2u;
    if (in_len > SIZE_MAX / 2u || (in_len / 65536u) > max_safe_blocks) {
        return 0u;
    }
    LZ4F_preferences_t prefs = kova_lz4_make_prefs(in_len, 0);
    size_t b = LZ4F_compressFrameBound(in_len, &prefs);
    return (b < in_len) ? 0u : b;
}

size_t kova_compress_lz4_block_bound(size_t in_len) {
    if (in_len > (size_t)LZ4_MAX_INPUT_SIZE) return 0u;
    int b = LZ4_compressBound((int)in_len);
    return (b > 0) ? (size_t)b : 0u;
}

int32_t kova_compress_lz4_into(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t* out, size_t out_cap, size_t* out_len) {
    if (!kova_check_into_args(in, in_len, out, out_cap, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!kova_lz4_level_valid(level)) return KOVA_COMPRESS_INVALID_LEVEL;
    if (kova_compress_native_disabled()) return KOVA_COMPRESS_UNAVAILABLE;

    LZ4F_preferences_t prefs = kova_lz4_make_prefs(in_len, level);
    size_t bound = kova_compress_lz4_bound(in_len);
    if (bound == 0u || bound < in_len) return KOVA_COMPRESS_SYSTEM;
    if (out_cap < bound) {
        /* LZ4F_compressFrame requires dstCapacity >= LZ4F_compressFrameBound.
         * Compress into temporary buffer and copy only if actual output fits in out_cap. */
        uint8_t* tmp = (uint8_t*)malloc(bound);
        if (!tmp) return KOVA_COMPRESS_SYSTEM;
        uint8_t dummy = 0;
        const void* src = (in_len > 0) ? (const void*)in : (const void*)&dummy;
        size_t written = LZ4F_compressFrame(tmp, bound, src, in_len, &prefs);
        if (LZ4F_isError(written)) {
            free(tmp);
            return KOVA_COMPRESS_SYSTEM;
        }
        if (written > out_cap) {
            free(tmp);
            return KOVA_COMPRESS_OUTPUT_TOO_LARGE;
        }
        if (written > 0) memcpy(out, tmp, written);
        free(tmp);
        *out_len = written;
        return KOVA_COMPRESS_OK;
    }

    uint8_t dummy = 0;
    const void* src = (in_len > 0) ? (const void*)in : (const void*)&dummy;
    size_t written = LZ4F_compressFrame(out, out_cap, src, in_len, &prefs);
    if (LZ4F_isError(written)) {
        return KOVA_COMPRESS_SYSTEM;
    }
    *out_len = written;
    return KOVA_COMPRESS_OK;
}

int32_t kova_compress_lz4_alloc(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t** out_ptr, size_t* out_len) {
    if (!kova_check_alloc_args(in, in_len, out_ptr, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!kova_lz4_level_valid(level)) return KOVA_COMPRESS_INVALID_LEVEL;
    if (kova_compress_native_disabled()) return KOVA_COMPRESS_UNAVAILABLE;

    LZ4F_preferences_t prefs = kova_lz4_make_prefs(in_len, level);
    size_t bound = kova_compress_lz4_bound(in_len);
    if (bound == 0u || bound < in_len) return KOVA_COMPRESS_SYSTEM;

    uint8_t* dst = (uint8_t*)malloc(bound);
    if (!dst) return KOVA_COMPRESS_SYSTEM;

    uint8_t dummy = 0;
    const void* src = (in_len > 0) ? (const void*)in : (const void*)&dummy;
    size_t written = LZ4F_compressFrame(dst, bound, src, in_len, &prefs);
    if (LZ4F_isError(written)) {
        free(dst);
        return KOVA_COMPRESS_SYSTEM;
    }
    *out_ptr = dst;
    *out_len = written;
    return KOVA_COMPRESS_OK;
}

int32_t kova_decompress_lz4_into(
    const uint8_t* in, size_t in_len,
    uint8_t* out, size_t out_cap, size_t* out_len) {
    if (!kova_check_into_args(in, in_len, out, out_cap, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (kova_compress_native_disabled()) return KOVA_COMPRESS_UNAVAILABLE;
    if (in_len == 0) return KOVA_COMPRESS_CORRUPT_DATA;

    LZ4F_dctx* dctx = NULL;
    LZ4F_errorCode_t create_rc = LZ4F_createDecompressionContext(&dctx, LZ4F_VERSION);
    if (LZ4F_isError(create_rc) || !dctx) return KOVA_COMPRESS_SYSTEM;

    LZ4F_decompressOptions_t opts;
    memset(&opts, 0, sizeof(opts));

    size_t in_pos = 0;
    size_t out_pos = 0;
    size_t hint = 0;
    bool had_frame = false;
    int32_t status = KOVA_COMPRESS_OK;
    uint8_t probe_byte = 0;

    while (in_pos < in_len || hint > 0) {
        had_frame = true;
        bool at_limit = (out_pos >= out_cap);
        size_t dst_sz = at_limit ? 1u : (out_cap - out_pos);
        void* dst_ptr = at_limit ? (void*)&probe_byte : (void*)(out + out_pos);
        size_t src_sz = in_len - in_pos;

        hint = LZ4F_decompress(dctx, dst_ptr, &dst_sz, in + in_pos, &src_sz, &opts);
        if (LZ4F_isError(hint)) {
            status = kova_lz4f_map_err(hint);
            break;
        }
        in_pos += src_sz;
        if (dst_sz > 0) {
            if (at_limit) {
                status = KOVA_COMPRESS_OUTPUT_TOO_LARGE;
                break;
            }
            out_pos += dst_sz;
        }
        if (src_sz == 0 && dst_sz == 0 && hint > 0) {
            status = KOVA_COMPRESS_CORRUPT_DATA;
            break;
        }
    }

    LZ4F_freeDecompressionContext(dctx);
    if (status != KOVA_COMPRESS_OK) return status;
    if (!had_frame || hint != 0) return KOVA_COMPRESS_CORRUPT_DATA;
    *out_len = out_pos;
    return KOVA_COMPRESS_OK;
}

int32_t kova_decompress_lz4_alloc(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    uint8_t** out_ptr, size_t* out_len) {
    if (!kova_check_alloc_args(in, in_len, out_ptr, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (kova_compress_native_disabled()) return KOVA_COMPRESS_UNAVAILABLE;
    if (in_len == 0) return KOVA_COMPRESS_CORRUPT_DATA;

    LZ4F_dctx* dctx = NULL;
    LZ4F_errorCode_t create_rc = LZ4F_createDecompressionContext(&dctx, LZ4F_VERSION);
    if (LZ4F_isError(create_rc) || !dctx) return KOVA_COMPRESS_SYSTEM;

    kova_cbuf_t out;
    kova_cbuf_init(&out, max_output_bytes);
    uint8_t scratch[KOVA_COMPRESS_SCRATCH_BYTES];
    LZ4F_decompressOptions_t opts;
    memset(&opts, 0, sizeof(opts));

    size_t in_pos = 0;
    size_t hint = 0;
    bool had_frame = false;
    int32_t status = KOVA_COMPRESS_OK;

    while (in_pos < in_len || hint > 0) {
        had_frame = true;
        bool at_limit = (out.len >= max_output_bytes);
        size_t dst_sz = at_limit ? 1u : kova_compress_min_sz(sizeof(scratch), max_output_bytes - out.len);
        size_t src_sz = in_len - in_pos;

        hint = LZ4F_decompress(dctx, scratch, &dst_sz, in + in_pos, &src_sz, &opts);
        if (LZ4F_isError(hint)) {
            status = kova_lz4f_map_err(hint);
            break;
        }
        in_pos += src_sz;
        if (dst_sz > 0) {
            if (at_limit) {
                status = KOVA_COMPRESS_OUTPUT_TOO_LARGE;
                break;
            }
            status = kova_cbuf_append(&out, scratch, dst_sz);
            if (status != KOVA_COMPRESS_OK) break;
        }
        if (src_sz == 0 && dst_sz == 0 && hint > 0) {
            status = KOVA_COMPRESS_CORRUPT_DATA;
            break;
        }
    }

    LZ4F_freeDecompressionContext(dctx);

    if (status != KOVA_COMPRESS_OK) {
        kova_cbuf_free(&out);
        return status;
    }
    if (!had_frame || hint != 0) {
        kova_cbuf_free(&out);
        return KOVA_COMPRESS_CORRUPT_DATA;
    }
    return kova_cbuf_finish(&out, out_ptr, out_len);
}

int32_t kova_compress_lz4_block_into(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t* out, size_t out_cap, size_t* out_len) {
    if (!kova_check_into_args(in, in_len, out, out_cap, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!kova_lz4_level_valid(level)) return KOVA_COMPRESS_INVALID_LEVEL;
    if (kova_compress_native_disabled()) return KOVA_COMPRESS_UNAVAILABLE;
    if (in_len == 0) {
        *out_len = 0;
        return KOVA_COMPRESS_OK;
    }
    if (in_len > (size_t)LZ4_MAX_INPUT_SIZE) return KOVA_COMPRESS_OUTPUT_TOO_LARGE;
    int dst_cap = (out_cap > (size_t)INT_MAX) ? INT_MAX : (int)out_cap;
    if (dst_cap == 0) return KOVA_COMPRESS_OUTPUT_TOO_LARGE;

    int written = 0;
    if (level < KOVA_LZ4_HC_MIN_LEVEL) {
        written = LZ4_compress_default((const char*)in, (char*)out, (int)in_len, dst_cap);
    } else {
        written = LZ4_compress_HC((const char*)in, (char*)out, (int)in_len, dst_cap, (int)level);
    }
    if (written <= 0) return KOVA_COMPRESS_OUTPUT_TOO_LARGE;
    *out_len = (size_t)written;
    return KOVA_COMPRESS_OK;
}

int32_t kova_decompress_lz4_block_into(
    const uint8_t* in, size_t in_len,
    uint8_t* out, size_t out_cap, size_t* out_len) {
    if (!kova_check_into_args(in, in_len, out, out_cap, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (kova_compress_native_disabled()) return KOVA_COMPRESS_UNAVAILABLE;
    if (in_len == 0) {
        *out_len = 0;
        return KOVA_COMPRESS_OK;
    }
    if (in_len > (size_t)INT_MAX) return KOVA_COMPRESS_CORRUPT_DATA;
    int dst_cap = (out_cap > (size_t)INT_MAX) ? INT_MAX : (int)out_cap;
    uint8_t dummy_out = 0;
    char* dst = (dst_cap > 0) ? (char*)out : (char*)&dummy_out;
    int decoded = LZ4_decompress_safe((const char*)in, dst, (int)in_len, dst_cap);
    if (decoded < 0) return KOVA_COMPRESS_CORRUPT_DATA;
    *out_len = (size_t)decoded;
    return KOVA_COMPRESS_OK;
}

#else

size_t kova_compress_lz4_bound(size_t in_len) {
    size_t t = 0;
    if (kova_add_sz_overflow(in_len, in_len / 255u, &t)) return 0u;
    if (kova_add_sz_overflow(t, 64u, &t)) return 0u;
    return t;
}
size_t kova_compress_lz4_block_bound(size_t in_len) {
    if (in_len > 0x7E000000u) return 0u;
    size_t t = 0;
    if (kova_add_sz_overflow(in_len, in_len / 255u, &t)) return 0u;
    if (kova_add_sz_overflow(t, 16u, &t)) return 0u;
    return t;
}
int32_t kova_compress_lz4_into(const uint8_t* in, size_t in_len, int32_t level, uint8_t* out, size_t out_cap, size_t* out_len) {
    if (!kova_check_into_args(in, in_len, out, out_cap, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!kova_lz4_level_valid(level)) return KOVA_COMPRESS_INVALID_LEVEL;
    return KOVA_COMPRESS_UNAVAILABLE;
}
int32_t kova_decompress_lz4_into(const uint8_t* in, size_t in_len, uint8_t* out, size_t out_cap, size_t* out_len) {
    if (!kova_check_into_args(in, in_len, out, out_cap, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    return KOVA_COMPRESS_UNAVAILABLE;
}
int32_t kova_compress_lz4_alloc(const uint8_t* in, size_t in_len, int32_t level, uint8_t** out_ptr, size_t* out_len) {
    if (!kova_check_alloc_args(in, in_len, out_ptr, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!kova_lz4_level_valid(level)) return KOVA_COMPRESS_INVALID_LEVEL;
    return KOVA_COMPRESS_UNAVAILABLE;
}
int32_t kova_decompress_lz4_alloc(const uint8_t* in, size_t in_len, size_t max_output_bytes, uint8_t** out_ptr, size_t* out_len) {
    (void)max_output_bytes;
    if (!kova_check_alloc_args(in, in_len, out_ptr, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    return KOVA_COMPRESS_UNAVAILABLE;
}
int32_t kova_compress_lz4_block_into(const uint8_t* in, size_t in_len, int32_t level, uint8_t* out, size_t out_cap, size_t* out_len) {
    if (!kova_check_into_args(in, in_len, out, out_cap, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!kova_lz4_level_valid(level)) return KOVA_COMPRESS_INVALID_LEVEL;
    return KOVA_COMPRESS_UNAVAILABLE;
}
int32_t kova_decompress_lz4_block_into(const uint8_t* in, size_t in_len, uint8_t* out, size_t out_cap, size_t* out_len) {
    if (!kova_check_into_args(in, in_len, out, out_cap, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    return KOVA_COMPRESS_UNAVAILABLE;
}

#endif /* KOVA_HAS_NATIVE_LZ4 */

/* ========================================================================== */
/* Deflate / Gzip / Zlib Backend (libdeflate)                                 */
/* ========================================================================== */

static bool kova_deflate_level_valid(int32_t level) {
    return level >= KOVA_DEFLATE_MIN_LEVEL && level <= KOVA_DEFLATE_MAX_LEVEL;
}

static bool kova_deflate_format_valid(int32_t format) {
    return format == KOVA_DEFLATE_FMT_RAW ||
           format == KOVA_DEFLATE_FMT_GZIP ||
           format == KOVA_DEFLATE_FMT_ZLIB;
}

#if defined(KOVA_HAS_NATIVE_LIBDEFLATE) && KOVA_HAS_NATIVE_LIBDEFLATE

typedef struct {
    struct libdeflate_compressor* compressor;
    struct libdeflate_decompressor* decompressor;
    int32_t level;
} kova_deflate_codec_t;

static size_t kova_deflate_bound_for(struct libdeflate_compressor* comp, int32_t format, size_t in_len) {
    /* Guard against size_t wraparound inside libdeflate_*_compress_bound. */
    if (in_len > SIZE_MAX - (SIZE_MAX / 1000u) - 128u) {
        return 0u;
    }
    size_t b = 0u;
    switch (format) {
        case KOVA_DEFLATE_FMT_GZIP: b = libdeflate_gzip_compress_bound(comp, in_len); break;
        case KOVA_DEFLATE_FMT_ZLIB: b = libdeflate_zlib_compress_bound(comp, in_len); break;
        default:                    b = libdeflate_deflate_compress_bound(comp, in_len); break;
    }
    return (b < in_len) ? 0u : b;
}

size_t kova_compress_deflate_bound(size_t in_len) {
    return kova_deflate_bound_for(NULL, KOVA_DEFLATE_FMT_RAW, in_len);
}

size_t kova_compress_gzip_bound(size_t in_len) {
    return kova_deflate_bound_for(NULL, KOVA_DEFLATE_FMT_GZIP, in_len);
}

size_t kova_compress_zlib_bound(size_t in_len) {
    return kova_deflate_bound_for(NULL, KOVA_DEFLATE_FMT_ZLIB, in_len);
}

static int32_t kova_deflate_comp_into_impl(
    struct libdeflate_compressor* comp, int32_t format,
    const uint8_t* in, size_t in_len,
    uint8_t* out, size_t out_cap, size_t* out_len) {
    if (!kova_deflate_format_valid(format)) return KOVA_COMPRESS_CORRUPT_DATA;
    uint8_t dummy_in = 0;
    uint8_t dummy_out = 0;
    const void* src = (in_len > 0) ? (const void*)in : (const void*)&dummy_in;
    void* dst = (out_cap > 0) ? (void*)out : (void*)&dummy_out;

    size_t written = 0;
    if (format == KOVA_DEFLATE_FMT_GZIP) {
        written = libdeflate_gzip_compress(comp, src, in_len, dst, out_cap);
    } else if (format == KOVA_DEFLATE_FMT_ZLIB) {
        written = libdeflate_zlib_compress(comp, src, in_len, dst, out_cap);
    } else {
        written = libdeflate_deflate_compress(comp, src, in_len, dst, out_cap);
    }
    if (written == 0) {
        return KOVA_COMPRESS_OUTPUT_TOO_LARGE;
    }
    *out_len = written;
    return KOVA_COMPRESS_OK;
}

static int32_t kova_deflate_comp_alloc_impl(
    struct libdeflate_compressor* comp, int32_t format,
    const uint8_t* in, size_t in_len,
    uint8_t** out_ptr, size_t* out_len) {
    if (!kova_deflate_format_valid(format)) return KOVA_COMPRESS_CORRUPT_DATA;
    size_t bound = kova_deflate_bound_for(comp, format, in_len);
    if (bound == 0u || bound < in_len) return KOVA_COMPRESS_SYSTEM;
    uint8_t* dst = (uint8_t*)malloc(bound);
    if (!dst) return KOVA_COMPRESS_SYSTEM;

    size_t written = 0;
    int32_t rc = kova_deflate_comp_into_impl(comp, format, in, in_len, dst, bound, &written);
    if (rc != KOVA_COMPRESS_OK) {
        free(dst);
        return rc;
    }
    *out_ptr = dst;
    *out_len = written;
    return KOVA_COMPRESS_OK;
}

/* RFC 1952 optional FHCRC (header CRC16) verification, since libdeflate skips FHCRC. */
static int32_t kova_gzip_verify_fhcrc(const uint8_t* member, size_t rem) {
    if (rem < 10u) return KOVA_COMPRESS_CORRUPT_DATA;
    if (member[0] != 0x1fu || member[1] != 0x8bu) return KOVA_COMPRESS_CORRUPT_DATA;
    uint8_t flg = member[3];
    if ((flg & 0xe0u) != 0u) return KOVA_COMPRESS_CORRUPT_DATA;
    if ((flg & 0x02u) == 0u) return KOVA_COMPRESS_OK; /* Fast path: no FHCRC */
    size_t pos = 10u;
    if ((flg & 0x04u) != 0u) { /* FEXTRA */
        if (rem - pos < 2u) return KOVA_COMPRESS_CORRUPT_DATA;
        size_t xlen = (size_t)member[pos] | ((size_t)member[pos + 1u] << 8);
        pos += 2u;
        if (rem - pos < xlen) return KOVA_COMPRESS_CORRUPT_DATA;
        pos += xlen;
    }
    if ((flg & 0x08u) != 0u) { /* FNAME */
        while (pos < rem && member[pos] != 0u) pos += 1u;
        if (pos >= rem) return KOVA_COMPRESS_CORRUPT_DATA;
        pos += 1u;
    }
    if ((flg & 0x10u) != 0u) { /* FCOMMENT */
        while (pos < rem && member[pos] != 0u) pos += 1u;
        if (pos >= rem) return KOVA_COMPRESS_CORRUPT_DATA;
        pos += 1u;
    }
    if (rem - pos < 2u) return KOVA_COMPRESS_CORRUPT_DATA;
    uint32_t expected = (uint32_t)member[pos] | ((uint32_t)member[pos + 1u] << 8);
    uint32_t actual = libdeflate_crc32(0u, member, pos) & 0xffffu;
    if (expected != actual) return KOVA_COMPRESS_CHECKSUM_MISMATCH;
    return KOVA_COMPRESS_OK;
}

static int32_t kova_deflate_decomp_into_impl(
    struct libdeflate_decompressor* decomp, int32_t format,
    const uint8_t* in, size_t in_len, size_t max_members,
    uint8_t* out, size_t out_cap, size_t* out_len,
    bool* member_limit_hit) {
    if (member_limit_hit) *member_limit_hit = false;
    if (!kova_deflate_format_valid(format) || in_len == 0) {
        return KOVA_COMPRESS_CORRUPT_DATA;
    }
    uint8_t dummy_out = 0;

    if (format == KOVA_DEFLATE_FMT_GZIP) {
        size_t in_pos = 0;
        size_t out_pos = 0;
        size_t members = 0;
        while (in_pos < in_len) {
            members += 1u;
            if (max_members > 0u && members > max_members) {
                if (member_limit_hit) *member_limit_hit = true;
                return KOVA_COMPRESS_OUTPUT_TOO_LARGE;
            }
            int32_t hdr_rc = kova_gzip_verify_fhcrc(in + in_pos, in_len - in_pos);
            if (hdr_rc != KOVA_COMPRESS_OK) {
                return hdr_rc;
            }
            size_t avail = out_cap - out_pos;
            void* dst = (avail > 0u) ? (void*)(out + out_pos) : (void*)&dummy_out;
            size_t in_used = 0;
            size_t out_used = 0;
            enum libdeflate_result r = libdeflate_gzip_decompress_ex(
                decomp, in + in_pos, in_len - in_pos, dst, avail, &in_used, &out_used);
            if (r == LIBDEFLATE_INSUFFICIENT_SPACE) {
                return KOVA_COMPRESS_OUTPUT_TOO_LARGE;
            }
            if (r != LIBDEFLATE_SUCCESS || in_used == 0) {
                return KOVA_COMPRESS_CORRUPT_DATA;
            }
            in_pos += in_used;
            out_pos += out_used;
        }
        *out_len = out_pos;
        return KOVA_COMPRESS_OK;
    }

    void* dst = (out_cap > 0u) ? (void*)out : (void*)&dummy_out;
    size_t in_used = 0;
    size_t out_used = 0;
    enum libdeflate_result r;
    if (format == KOVA_DEFLATE_FMT_ZLIB) {
        r = libdeflate_zlib_decompress_ex(decomp, in, in_len, dst, out_cap, &in_used, &out_used);
    } else {
        r = libdeflate_deflate_decompress_ex(decomp, in, in_len, dst, out_cap, &in_used, &out_used);
    }
    if (r == LIBDEFLATE_INSUFFICIENT_SPACE) {
        return KOVA_COMPRESS_OUTPUT_TOO_LARGE;
    }
    if (r != LIBDEFLATE_SUCCESS || in_used != in_len) {
        return KOVA_COMPRESS_CORRUPT_DATA;
    }
    *out_len = out_used;
    return KOVA_COMPRESS_OK;
}

static int32_t kova_deflate_decomp_alloc_impl(
    struct libdeflate_decompressor* decomp, int32_t format,
    const uint8_t* in, size_t in_len, size_t max_output_bytes, size_t max_members,
    uint8_t** out_ptr, size_t* out_len) {
    if (!kova_deflate_format_valid(format) || in_len == 0) {
        return KOVA_COMPRESS_CORRUPT_DATA;
    }

    if (max_output_bytes == 0u) {
        size_t decoded = 0;
        int32_t rc = kova_deflate_decomp_into_impl(
            decomp, format, in, in_len, max_members, NULL, 0u, &decoded, NULL);
        if (rc != KOVA_COMPRESS_OK) return rc;
        *out_ptr = NULL;
        *out_len = 0u;
        return KOVA_COMPRESS_OK;
    }

    /* Bounded geometric growth: never trust stream headers and never allocate > max_output_bytes. */
    size_t cap = 4096u;
    if (in_len <= SIZE_MAX / 4u && in_len * 4u > cap) {
        cap = in_len * 4u;
    }
    if (cap > max_output_bytes) {
        cap = max_output_bytes;
    }

    for (;;) {
        uint8_t* buf = (uint8_t*)malloc(cap);
        if (!buf) return KOVA_COMPRESS_SYSTEM;
        size_t decoded = 0;
        bool member_limit_hit = false;
        int32_t rc = kova_deflate_decomp_into_impl(
            decomp, format, in, in_len, max_members, buf, cap, &decoded, &member_limit_hit);
        if (rc == KOVA_COMPRESS_OK) {
            if (decoded == 0u) {
                free(buf);
                *out_ptr = NULL;
                *out_len = 0u;
            } else {
                *out_ptr = buf;
                *out_len = decoded;
            }
            return KOVA_COMPRESS_OK;
        }
        free(buf);
        if (rc != KOVA_COMPRESS_OUTPUT_TOO_LARGE || member_limit_hit || cap >= max_output_bytes) {
            return rc;
        }
        if (cap > max_output_bytes / 2u) {
            cap = max_output_bytes;
        } else {
            cap *= 2u;
        }
    }
}

int32_t kova_compress_deflate_into(
    int32_t format, const uint8_t* in, size_t in_len, int32_t level,
    uint8_t* out, size_t out_cap, size_t* out_len) {
    if (!kova_check_into_args(in, in_len, out, out_cap, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!kova_deflate_level_valid(level)) return KOVA_COMPRESS_INVALID_LEVEL;
    if (!kova_deflate_format_valid(format)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (kova_compress_native_disabled()) return KOVA_COMPRESS_UNAVAILABLE;

    struct libdeflate_compressor* comp = libdeflate_alloc_compressor((int)level);
    if (!comp) return KOVA_COMPRESS_SYSTEM;
    int32_t rc = kova_deflate_comp_into_impl(comp, format, in, in_len, out, out_cap, out_len);
    libdeflate_free_compressor(comp);
    return rc;
}

int32_t kova_decompress_deflate_into(
    int32_t format, const uint8_t* in, size_t in_len, size_t max_members,
    uint8_t* out, size_t out_cap, size_t* out_len) {
    if (!kova_check_into_args(in, in_len, out, out_cap, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!kova_deflate_format_valid(format)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (kova_compress_native_disabled()) return KOVA_COMPRESS_UNAVAILABLE;

    struct libdeflate_decompressor* decomp = libdeflate_alloc_decompressor();
    if (!decomp) return KOVA_COMPRESS_SYSTEM;
    int32_t rc = kova_deflate_decomp_into_impl(decomp, format, in, in_len, max_members, out, out_cap, out_len, NULL);
    libdeflate_free_decompressor(decomp);
    return rc;
}

int32_t kova_compress_deflate_alloc(
    int32_t format, const uint8_t* in, size_t in_len, int32_t level,
    uint8_t** out_ptr, size_t* out_len) {
    if (!kova_check_alloc_args(in, in_len, out_ptr, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!kova_deflate_level_valid(level)) return KOVA_COMPRESS_INVALID_LEVEL;
    if (!kova_deflate_format_valid(format)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (kova_compress_native_disabled()) return KOVA_COMPRESS_UNAVAILABLE;

    struct libdeflate_compressor* comp = libdeflate_alloc_compressor((int)level);
    if (!comp) return KOVA_COMPRESS_SYSTEM;
    int32_t rc = kova_deflate_comp_alloc_impl(comp, format, in, in_len, out_ptr, out_len);
    libdeflate_free_compressor(comp);
    return rc;
}

int32_t kova_decompress_deflate_alloc(
    int32_t format, const uint8_t* in, size_t in_len,
    size_t max_output_bytes, size_t max_members,
    uint8_t** out_ptr, size_t* out_len) {
    if (!kova_check_alloc_args(in, in_len, out_ptr, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!kova_deflate_format_valid(format)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (kova_compress_native_disabled()) return KOVA_COMPRESS_UNAVAILABLE;

    struct libdeflate_decompressor* decomp = libdeflate_alloc_decompressor();
    if (!decomp) return KOVA_COMPRESS_SYSTEM;
    int32_t rc = kova_deflate_decomp_alloc_impl(decomp, format, in, in_len, max_output_bytes, max_members, out_ptr, out_len);
    libdeflate_free_decompressor(decomp);
    return rc;
}

void* kova_deflate_codec_new(int32_t level, int32_t* err_out) {
    if (err_out) *err_out = KOVA_COMPRESS_OK;
    if (!kova_deflate_level_valid(level)) {
        if (err_out) *err_out = KOVA_COMPRESS_INVALID_LEVEL;
        return NULL;
    }
    if (kova_compress_native_disabled()) {
        if (err_out) *err_out = KOVA_COMPRESS_UNAVAILABLE;
        return NULL;
    }
    kova_deflate_codec_t* codec = (kova_deflate_codec_t*)malloc(sizeof(kova_deflate_codec_t));
    if (!codec) {
        if (err_out) *err_out = KOVA_COMPRESS_SYSTEM;
        return NULL;
    }
    codec->compressor = libdeflate_alloc_compressor((int)level);
    codec->decompressor = libdeflate_alloc_decompressor();
    if (!codec->compressor || !codec->decompressor) {
        if (codec->compressor) libdeflate_free_compressor(codec->compressor);
        if (codec->decompressor) libdeflate_free_decompressor(codec->decompressor);
        free(codec);
        if (err_out) *err_out = KOVA_COMPRESS_SYSTEM;
        return NULL;
    }
    codec->level = level;
    return codec;
}

void kova_deflate_codec_free(void* handle) {
    if (!handle) return;
    kova_deflate_codec_t* codec = (kova_deflate_codec_t*)handle;
    if (codec->compressor) libdeflate_free_compressor(codec->compressor);
    if (codec->decompressor) libdeflate_free_decompressor(codec->decompressor);
    free(codec);
}

int32_t kova_deflate_codec_compress_into(
    void* handle, int32_t format, const uint8_t* in, size_t in_len,
    uint8_t* out, size_t out_cap, size_t* out_len) {
    if (!kova_check_into_args(in, in_len, out, out_cap, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!handle || kova_compress_native_disabled()) return KOVA_COMPRESS_UNAVAILABLE;
    kova_deflate_codec_t* codec = (kova_deflate_codec_t*)handle;
    return kova_deflate_comp_into_impl(codec->compressor, format, in, in_len, out, out_cap, out_len);
}

int32_t kova_deflate_codec_compress_alloc(
    void* handle, int32_t format, const uint8_t* in, size_t in_len,
    uint8_t** out_ptr, size_t* out_len) {
    if (!kova_check_alloc_args(in, in_len, out_ptr, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!handle || kova_compress_native_disabled()) return KOVA_COMPRESS_UNAVAILABLE;
    kova_deflate_codec_t* codec = (kova_deflate_codec_t*)handle;
    return kova_deflate_comp_alloc_impl(codec->compressor, format, in, in_len, out_ptr, out_len);
}

int32_t kova_deflate_codec_decompress_into(
    void* handle, int32_t format, const uint8_t* in, size_t in_len, size_t max_members,
    uint8_t* out, size_t out_cap, size_t* out_len) {
    if (!kova_check_into_args(in, in_len, out, out_cap, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!handle || kova_compress_native_disabled()) return KOVA_COMPRESS_UNAVAILABLE;
    kova_deflate_codec_t* codec = (kova_deflate_codec_t*)handle;
    return kova_deflate_decomp_into_impl(codec->decompressor, format, in, in_len, max_members, out, out_cap, out_len, NULL);
}

int32_t kova_deflate_codec_decompress_alloc(
    void* handle, int32_t format, const uint8_t* in, size_t in_len,
    size_t max_output_bytes, size_t max_members,
    uint8_t** out_ptr, size_t* out_len) {
    if (!kova_check_alloc_args(in, in_len, out_ptr, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!handle || kova_compress_native_disabled()) return KOVA_COMPRESS_UNAVAILABLE;
    kova_deflate_codec_t* codec = (kova_deflate_codec_t*)handle;
    return kova_deflate_decomp_alloc_impl(codec->decompressor, format, in, in_len, max_output_bytes, max_members, out_ptr, out_len);
}

#else

size_t kova_compress_deflate_bound(size_t in_len) {
    size_t blocks = (in_len / 16384u) + 1u;
    if (blocks > SIZE_MAX / 5u) return 0u;
    size_t t = 0;
    if (kova_add_sz_overflow(in_len, blocks * 5u, &t)) return 0u;
    if (kova_add_sz_overflow(t, 32u, &t)) return 0u;
    return t;
}
size_t kova_compress_gzip_bound(size_t in_len) {
    size_t b = kova_compress_deflate_bound(in_len);
    size_t t = 0;
    if (b == 0u || kova_add_sz_overflow(b, 32u, &t)) return 0u;
    return t;
}
size_t kova_compress_zlib_bound(size_t in_len) {
    size_t b = kova_compress_deflate_bound(in_len);
    size_t t = 0;
    if (b == 0u || kova_add_sz_overflow(b, 16u, &t)) return 0u;
    return t;
}
int32_t kova_compress_deflate_into(int32_t format, const uint8_t* in, size_t in_len, int32_t level, uint8_t* out, size_t out_cap, size_t* out_len) {
    if (!kova_check_into_args(in, in_len, out, out_cap, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!kova_deflate_level_valid(level)) return KOVA_COMPRESS_INVALID_LEVEL;
    if (!kova_deflate_format_valid(format)) return KOVA_COMPRESS_CORRUPT_DATA;
    return KOVA_COMPRESS_UNAVAILABLE;
}
int32_t kova_decompress_deflate_into(int32_t format, const uint8_t* in, size_t in_len, size_t max_members, uint8_t* out, size_t out_cap, size_t* out_len) {
    (void)max_members;
    if (!kova_check_into_args(in, in_len, out, out_cap, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!kova_deflate_format_valid(format)) return KOVA_COMPRESS_CORRUPT_DATA;
    return KOVA_COMPRESS_UNAVAILABLE;
}
int32_t kova_compress_deflate_alloc(int32_t format, const uint8_t* in, size_t in_len, int32_t level, uint8_t** out_ptr, size_t* out_len) {
    if (!kova_check_alloc_args(in, in_len, out_ptr, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!kova_deflate_level_valid(level)) return KOVA_COMPRESS_INVALID_LEVEL;
    if (!kova_deflate_format_valid(format)) return KOVA_COMPRESS_CORRUPT_DATA;
    return KOVA_COMPRESS_UNAVAILABLE;
}
int32_t kova_decompress_deflate_alloc(int32_t format, const uint8_t* in, size_t in_len, size_t max_output_bytes, size_t max_members, uint8_t** out_ptr, size_t* out_len) {
    (void)max_output_bytes; (void)max_members;
    if (!kova_check_alloc_args(in, in_len, out_ptr, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    if (!kova_deflate_format_valid(format)) return KOVA_COMPRESS_CORRUPT_DATA;
    return KOVA_COMPRESS_UNAVAILABLE;
}
void* kova_deflate_codec_new(int32_t level, int32_t* err_out) {
    if (err_out) *err_out = kova_deflate_level_valid(level) ? KOVA_COMPRESS_UNAVAILABLE : KOVA_COMPRESS_INVALID_LEVEL;
    return NULL;
}
void kova_deflate_codec_free(void* handle) { (void)handle; }
int32_t kova_deflate_codec_compress_into(void* handle, int32_t format, const uint8_t* in, size_t in_len, uint8_t* out, size_t out_cap, size_t* out_len) {
    (void)handle; (void)format;
    if (!kova_check_into_args(in, in_len, out, out_cap, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    return KOVA_COMPRESS_UNAVAILABLE;
}
int32_t kova_deflate_codec_compress_alloc(void* handle, int32_t format, const uint8_t* in, size_t in_len, uint8_t** out_ptr, size_t* out_len) {
    (void)handle; (void)format;
    if (!kova_check_alloc_args(in, in_len, out_ptr, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    return KOVA_COMPRESS_UNAVAILABLE;
}
int32_t kova_deflate_codec_decompress_into(void* handle, int32_t format, const uint8_t* in, size_t in_len, size_t max_members, uint8_t* out, size_t out_cap, size_t* out_len) {
    (void)handle; (void)format; (void)max_members;
    if (!kova_check_into_args(in, in_len, out, out_cap, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    return KOVA_COMPRESS_UNAVAILABLE;
}
int32_t kova_deflate_codec_decompress_alloc(void* handle, int32_t format, const uint8_t* in, size_t in_len, size_t max_output_bytes, size_t max_members, uint8_t** out_ptr, size_t* out_len) {
    (void)handle; (void)format; (void)max_output_bytes; (void)max_members;
    if (!kova_check_alloc_args(in, in_len, out_ptr, out_len)) return KOVA_COMPRESS_CORRUPT_DATA;
    return KOVA_COMPRESS_UNAVAILABLE;
}

#endif /* KOVA_HAS_NATIVE_LIBDEFLATE */

/* ========================================================================== */
/* Capabilities Bitmask                                                       */
/* ========================================================================== */

uint32_t kova_compress_caps(void) {
    if (kova_compress_native_disabled()) return 0u;
    uint32_t caps = 0u;
#if defined(KOVA_HAS_NATIVE_ZSTD) && KOVA_HAS_NATIVE_ZSTD
    caps |= KOVA_COMPRESS_CAP_ZSTD;
#endif
#if defined(KOVA_HAS_NATIVE_LIBDEFLATE) && KOVA_HAS_NATIVE_LIBDEFLATE
    caps |= KOVA_COMPRESS_CAP_DEFLATE;
#endif
#if defined(KOVA_HAS_NATIVE_LZ4) && KOVA_HAS_NATIVE_LZ4
    caps |= KOVA_COMPRESS_CAP_LZ4;
#endif
    return caps;
}

#endif /* __wasm__ */
