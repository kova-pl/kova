#include "rt_compress_native.h"
#include "rt_memops_simd.h"
#if !defined(__wasm__) && defined(KOVA_HAS_NATIVE_COMPRESS) && KOVA_HAS_NATIVE_COMPRESS
#include "kova_compress_abi.h"
#endif

#if defined(__wasm__)

/* Freestanding Wasm stub: zero native library bloat, forces pure-Kova fallback. */
uint32_t keel_rt_compress_caps(void) { return 0u; }

void keel_rt_compress_free(uint8_t* ptr) { (void)ptr; }

void keel_rt_compress_copy_to_offset(
    uint8_t* dst, size_t dst_offset, const uint8_t* src, size_t len) {
    if (!dst || !src || len == 0) return;
    for (size_t i = 0; i < len; ++i) {
        dst[dst_offset + i] = src[i];
    }
}

static int32_t compress_wasm_unavailable(uint8_t** out_ptr, size_t* out_len) {
    if (out_ptr) *out_ptr = NULL;
    if (out_len) *out_len = 0;
    return KEEL_COMPRESS_UNAVAILABLE;
}

int32_t keel_rt_zstd_compress(const uint8_t* in, size_t in_len, int32_t level, uint8_t** out_ptr, size_t* out_len) {
    (void)in; (void)in_len; (void)level;
    return compress_wasm_unavailable(out_ptr, out_len);
}
int32_t keel_rt_zstd_decompress(const uint8_t* in, size_t in_len, size_t max_out, uint8_t** out_ptr, size_t* out_len) {
    (void)in; (void)in_len; (void)max_out;
    return compress_wasm_unavailable(out_ptr, out_len);
}
int32_t keel_rt_gzip_compress(const uint8_t* in, size_t in_len, int32_t level, uint8_t** out_ptr, size_t* out_len) {
    (void)in; (void)in_len; (void)level;
    return compress_wasm_unavailable(out_ptr, out_len);
}
int32_t keel_rt_gzip_decompress(const uint8_t* in, size_t in_len, size_t max_out, uint8_t** out_ptr, size_t* out_len) {
    (void)in; (void)in_len; (void)max_out;
    return compress_wasm_unavailable(out_ptr, out_len);
}
int32_t keel_rt_gzip_decompress_limited(const uint8_t* in, size_t in_len, size_t max_out, size_t max_members, uint8_t** out_ptr, size_t* out_len) {
    (void)in; (void)in_len; (void)max_out; (void)max_members;
    return compress_wasm_unavailable(out_ptr, out_len);
}
int32_t keel_rt_zlib_compress(const uint8_t* in, size_t in_len, int32_t level, uint8_t** out_ptr, size_t* out_len) {
    (void)in; (void)in_len; (void)level;
    return compress_wasm_unavailable(out_ptr, out_len);
}
int32_t keel_rt_zlib_decompress(const uint8_t* in, size_t in_len, size_t max_out, uint8_t** out_ptr, size_t* out_len) {
    (void)in; (void)in_len; (void)max_out;
    return compress_wasm_unavailable(out_ptr, out_len);
}
int32_t keel_rt_deflate_compress(const uint8_t* in, size_t in_len, int32_t level, uint8_t** out_ptr, size_t* out_len) {
    (void)in; (void)in_len; (void)level;
    return compress_wasm_unavailable(out_ptr, out_len);
}
int32_t keel_rt_deflate_decompress(const uint8_t* in, size_t in_len, size_t max_out, uint8_t** out_ptr, size_t* out_len) {
    (void)in; (void)in_len; (void)max_out;
    return compress_wasm_unavailable(out_ptr, out_len);
}
int32_t keel_rt_lz4_compress(const uint8_t* in, size_t in_len, int32_t level, uint8_t** out_ptr, size_t* out_len) {
    (void)in; (void)in_len; (void)level;
    return compress_wasm_unavailable(out_ptr, out_len);
}
int32_t keel_rt_lz4_decompress(const uint8_t* in, size_t in_len, size_t max_out, uint8_t** out_ptr, size_t* out_len) {
    (void)in; (void)in_len; (void)max_out;
    return compress_wasm_unavailable(out_ptr, out_len);
}

#else /* Native host build */

#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif

#include <stdbool.h>
#include <stdlib.h>
#include <string.h>

#if !defined(KOVA_HAS_NATIVE_COMPRESS) || !KOVA_HAS_NATIVE_COMPRESS
#if defined(_WIN32)
#include <windows.h>
typedef HMODULE keel_dyn_lib_t;
typedef INIT_ONCE keel_once_t;
#define KEEL_ONCE_INIT INIT_ONCE_STATIC_INIT
#else
#include <dlfcn.h>
#include <pthread.h>
typedef void* keel_dyn_lib_t;
typedef pthread_once_t keel_once_t;
#define KEEL_ONCE_INIT PTHREAD_ONCE_INIT
#endif

#if KEEL_HAS_LIBZSTD
#include <zstd.h>
#endif

#if KEEL_HAS_ZLIB
#include <zlib.h>
#endif

#if KEEL_HAS_LZ4
#include <lz4frame.h>
#endif
#endif /* !KOVA_HAS_NATIVE_COMPRESS */

#if KEEL_HAS_LIBZSTD || KEEL_HAS_ZLIB || KEEL_HAS_LZ4 || (defined(KOVA_HAS_NATIVE_COMPRESS) && KOVA_HAS_NATIVE_COMPRESS)
static bool keel_native_disabled(void) {
    const char* v = getenv("KEEL_COMPRESS_DISABLE_NATIVE");
    if (v && v[0] == '1' && v[1] == '\0') return true;
    const char* kv = getenv("KOVA_COMPRESS_DISABLE_NATIVE");
    return kv && kv[0] == '1' && kv[1] == '\0';
}
#endif

#if defined(KOVA_HAS_NATIVE_COMPRESS) && KOVA_HAS_NATIVE_COMPRESS
static int32_t keel_map_kova_compress_rc(int32_t rc) {
    switch (rc) {
        case KOVA_COMPRESS_OK:               return KEEL_COMPRESS_OK;
        case KOVA_COMPRESS_OUTPUT_TOO_LARGE: return KEEL_COMPRESS_LIMIT_EXCEEDED;
        case KOVA_COMPRESS_UNAVAILABLE:      return KEEL_COMPRESS_UNAVAILABLE;
        case KOVA_COMPRESS_SYSTEM:           return KEEL_COMPRESS_SYSTEM;
        default:                             return KEEL_COMPRESS_INVALID;
    }
}
#endif

#if !defined(KOVA_HAS_NATIVE_COMPRESS) && (KEEL_HAS_LIBZSTD || KEEL_HAS_ZLIB || KEEL_HAS_LZ4)
enum {
    KEEL_COMPRESS_SCRATCH_BYTES = 16384u,
    KEEL_ZLIB_MAX_CHUNK         = 0x40000000u, /* 1 GiB safe uInt chunk */
};

/* ========================================================================== */
/* Bounded Growable Buffer & Common Helpers                                   */
/* ========================================================================== */

typedef struct {
    uint8_t* data;
    size_t   len;
    size_t   cap;
    size_t   max_bytes;
} keel_cbuf_t;

static void keel_cbuf_init(keel_cbuf_t* buf, size_t max_bytes) {
    buf->data = NULL;
    buf->len = 0;
    buf->cap = 0;
    buf->max_bytes = max_bytes;
}

static void keel_cbuf_free(keel_cbuf_t* buf) {
    if (buf->data) {
        free(buf->data);
        buf->data = NULL;
    }
    buf->len = 0;
    buf->cap = 0;
}

static int32_t keel_cbuf_append(keel_cbuf_t* buf, const uint8_t* src, size_t n) {
    if (n == 0) return KEEL_COMPRESS_OK;
    if (n > buf->max_bytes - buf->len) {
        return KEEL_COMPRESS_LIMIT_EXCEEDED;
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
        if (!grown) return KEEL_COMPRESS_SYSTEM;
        buf->data = grown;
        buf->cap = next_cap;
    }
    keel_rt_memcpy_fast(buf->data + buf->len, src, n);
    buf->len = needed;
    return KEEL_COMPRESS_OK;
}

static int32_t keel_cbuf_finish(keel_cbuf_t* buf, uint8_t** out_ptr, size_t* out_len) {
    if (buf->len == 0) {
        keel_cbuf_free(buf);
        *out_ptr = NULL;
        *out_len = 0;
        return KEEL_COMPRESS_OK;
    }
    *out_ptr = buf->data;
    *out_len = buf->len;
    buf->data = NULL;
    buf->len = 0;
    buf->cap = 0;
    return KEEL_COMPRESS_OK;
}

static size_t keel_min_sz(size_t a, size_t b) { return a < b ? a : b; }
#endif

static bool keel_check_args(const uint8_t* in, size_t in_len, uint8_t** out_ptr, size_t* out_len) {
    if (!out_ptr || !out_len) return false;
    *out_ptr = NULL;
    *out_len = 0;
    if (in_len > 0 && !in) return false;
    return true;
}

void keel_rt_compress_free(uint8_t* ptr) {
    if (ptr) free(ptr);
}

void keel_rt_compress_copy_to_offset(
    uint8_t* dst, size_t dst_offset, const uint8_t* src, size_t len) {
    if (len == 0 || !dst || !src) return;
    keel_rt_memcpy_fast(dst + dst_offset, src, len);
}

#if defined(KOVA_HAS_NATIVE_COMPRESS) && KOVA_HAS_NATIVE_COMPRESS
/* Static C99 native compression backend (zstd, libdeflate, lz4) via kova_compress_abi. */

int32_t keel_rt_zstd_compress(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t** out_ptr, size_t* out_len) {
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    if (keel_native_disabled()) return KEEL_COMPRESS_UNAVAILABLE;
    return keel_map_kova_compress_rc(kova_compress_zstd_alloc(in, in_len, level, out_ptr, out_len));
}

int32_t keel_rt_zstd_decompress(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    uint8_t** out_ptr, size_t* out_len) {
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    if (keel_native_disabled()) return KEEL_COMPRESS_UNAVAILABLE;
    return keel_map_kova_compress_rc(kova_decompress_zstd_alloc(in, in_len, max_output_bytes, out_ptr, out_len));
}

static int32_t keel_deflate_legacy_level(int32_t level) {
    if (level <= 0) return 6;
    return (level > 12) ? 12 : level;
}

int32_t keel_rt_gzip_compress(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t** out_ptr, size_t* out_len) {
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    if (keel_native_disabled()) return KEEL_COMPRESS_UNAVAILABLE;
    return keel_map_kova_compress_rc(
        kova_compress_deflate_alloc(KOVA_DEFLATE_FMT_GZIP, in, in_len, keel_deflate_legacy_level(level), out_ptr, out_len));
}

int32_t keel_rt_gzip_decompress(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    uint8_t** out_ptr, size_t* out_len) {
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    if (keel_native_disabled()) return KEEL_COMPRESS_UNAVAILABLE;
    return keel_map_kova_compress_rc(
        kova_decompress_deflate_alloc(KOVA_DEFLATE_FMT_GZIP, in, in_len, max_output_bytes, 0u, out_ptr, out_len));
}

int32_t keel_rt_gzip_decompress_limited(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    size_t max_members, uint8_t** out_ptr, size_t* out_len) {
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    if (keel_native_disabled()) return KEEL_COMPRESS_UNAVAILABLE;
    return keel_map_kova_compress_rc(
        kova_decompress_deflate_alloc(KOVA_DEFLATE_FMT_GZIP, in, in_len, max_output_bytes, max_members, out_ptr, out_len));
}

int32_t keel_rt_zlib_compress(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t** out_ptr, size_t* out_len) {
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    if (keel_native_disabled()) return KEEL_COMPRESS_UNAVAILABLE;
    return keel_map_kova_compress_rc(
        kova_compress_deflate_alloc(KOVA_DEFLATE_FMT_ZLIB, in, in_len, keel_deflate_legacy_level(level), out_ptr, out_len));
}

int32_t keel_rt_zlib_decompress(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    uint8_t** out_ptr, size_t* out_len) {
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    if (keel_native_disabled()) return KEEL_COMPRESS_UNAVAILABLE;
    return keel_map_kova_compress_rc(
        kova_decompress_deflate_alloc(KOVA_DEFLATE_FMT_ZLIB, in, in_len, max_output_bytes, 0u, out_ptr, out_len));
}

int32_t keel_rt_deflate_compress(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t** out_ptr, size_t* out_len) {
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    if (keel_native_disabled()) return KEEL_COMPRESS_UNAVAILABLE;
    return keel_map_kova_compress_rc(
        kova_compress_deflate_alloc(KOVA_DEFLATE_FMT_RAW, in, in_len, keel_deflate_legacy_level(level), out_ptr, out_len));
}

int32_t keel_rt_deflate_decompress(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    uint8_t** out_ptr, size_t* out_len) {
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    if (keel_native_disabled()) return KEEL_COMPRESS_UNAVAILABLE;
    return keel_map_kova_compress_rc(
        kova_decompress_deflate_alloc(KOVA_DEFLATE_FMT_RAW, in, in_len, max_output_bytes, 0u, out_ptr, out_len));
}

int32_t keel_rt_lz4_compress(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t** out_ptr, size_t* out_len) {
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    if (keel_native_disabled()) return KEEL_COMPRESS_UNAVAILABLE;
    int32_t eff = (level < 0) ? 0 : (level > 12 ? 12 : level);
    return keel_map_kova_compress_rc(kova_compress_lz4_alloc(in, in_len, eff, out_ptr, out_len));
}

int32_t keel_rt_lz4_decompress(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    uint8_t** out_ptr, size_t* out_len) {
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    if (keel_native_disabled()) return KEEL_COMPRESS_UNAVAILABLE;
    return keel_map_kova_compress_rc(kova_decompress_lz4_alloc(in, in_len, max_output_bytes, out_ptr, out_len));
}

uint32_t keel_rt_compress_caps(void) {
    if (keel_native_disabled()) return 0u;
    uint32_t kcaps = kova_compress_caps();
    uint32_t caps = 0u;
    if (kcaps & KOVA_COMPRESS_CAP_ZSTD)    caps |= KEEL_COMPRESS_CAP_ZSTD;
    if (kcaps & KOVA_COMPRESS_CAP_DEFLATE) caps |= KEEL_COMPRESS_CAP_ZLIB;
    if (kcaps & KOVA_COMPRESS_CAP_LZ4)     caps |= KEEL_COMPRESS_CAP_LZ4;
    return caps;
}

#else /* Legacy dynamic-loader fallback when KOVA_NATIVE_COMPRESS=OFF */

/* ========================================================================== */
/* Dynamic Library Loader Helpers (zero extra linker flags on user binaries)  */
/* ========================================================================== */

#if (KEEL_HAS_LIBZSTD && !defined(KEEL_COMPRESS_STATIC_ZSTD)) || \
    (KEEL_HAS_ZLIB    && !defined(KEEL_COMPRESS_STATIC_ZLIB)) || \
    (KEEL_HAS_LZ4     && !defined(KEEL_COMPRESS_STATIC_LZ4))

static keel_dyn_lib_t keel_dyn_open_candidates(const char* env_var, const char* const* candidates) {
    if (env_var) {
        const char* override = getenv(env_var);
        if (override && override[0] != '\0') {
#if defined(_WIN32)
            keel_dyn_lib_t h = LoadLibraryA(override);
#else
            keel_dyn_lib_t h = dlopen(override, RTLD_NOW | RTLD_LOCAL);
#endif
            if (h) return h;
        }
    }
    for (size_t i = 0; candidates[i] != NULL; ++i) {
        if (candidates[i][0] == '\0') continue;
#if defined(_WIN32)
        keel_dyn_lib_t h = LoadLibraryA(candidates[i]);
#else
        keel_dyn_lib_t h = dlopen(candidates[i], RTLD_NOW | RTLD_LOCAL);
#endif
        if (h) return h;
    }
    return NULL;
}

static bool keel_dyn_load_sym(keel_dyn_lib_t lib, const char* name, void* fn_ptr_out) {
#if defined(_WIN32)
    FARPROC sym = GetProcAddress(lib, name);
    if (!sym) return false;
    memcpy(fn_ptr_out, &sym, sizeof(sym));
#else
    void* sym = dlsym(lib, name);
    if (!sym) return false;
    memcpy(fn_ptr_out, &sym, sizeof(sym));
#endif
    return true;
}

static void keel_dyn_close(keel_dyn_lib_t lib) {
    if (!lib) return;
#if defined(_WIN32)
    FreeLibrary(lib);
#else
    dlclose(lib);
#endif
}

#endif

/* ========================================================================== */
/* Backend 1: libzstd (RFC 8878)                                              */
/* ========================================================================== */

#if KEEL_HAS_LIBZSTD

#if defined(KEEL_COMPRESS_STATIC_ZSTD)
#define ZSTD_FN(name) name
static bool keel_zstd_ready(void) { return !keel_native_disabled(); }
#else
typedef struct {
    keel_dyn_lib_t lib;
    bool ready;
    unsigned (*is_error)(size_t);
    size_t (*compress_bound)(size_t);
    ZSTD_CCtx* (*create_cctx)(void);
    size_t (*free_cctx)(ZSTD_CCtx*);
    size_t (*cctx_set_param)(ZSTD_CCtx*, ZSTD_cParameter, int);
    size_t (*compress2)(ZSTD_CCtx*, void*, size_t, const void*, size_t);
    ZSTD_DStream* (*create_dstream)(void);
    size_t (*free_dstream)(ZSTD_DStream*);
    size_t (*init_dstream)(ZSTD_DStream*);
    size_t (*decompress_stream)(ZSTD_DStream*, ZSTD_outBuffer*, ZSTD_inBuffer*);
} keel_zstd_api_t;

static keel_zstd_api_t g_zstd;
static keel_once_t g_zstd_once = KEEL_ONCE_INIT;

static void keel_zstd_init_impl(void) {
    static const char* const candidates[] = {
#if defined(KEEL_ZSTD_DYN_PATH)
        KEEL_ZSTD_DYN_PATH,
#endif
#if defined(__APPLE__)
        "libzstd.1.dylib",
        "libzstd.dylib",
        "/opt/homebrew/opt/zstd/lib/libzstd.1.dylib",
        "/usr/local/opt/zstd/lib/libzstd.1.dylib",
#elif defined(_WIN32)
        "zstd.dll",
        "libzstd.dll",
#else
        "libzstd.so.1",
        "libzstd.so",
#endif
        NULL
    };
    keel_dyn_lib_t lib = keel_dyn_open_candidates("KEEL_ZSTD_LIB", candidates);
    if (!lib) return;
    bool ok =
        keel_dyn_load_sym(lib, "ZSTD_isError", &g_zstd.is_error) &&
        keel_dyn_load_sym(lib, "ZSTD_compressBound", &g_zstd.compress_bound) &&
        keel_dyn_load_sym(lib, "ZSTD_createCCtx", &g_zstd.create_cctx) &&
        keel_dyn_load_sym(lib, "ZSTD_freeCCtx", &g_zstd.free_cctx) &&
        keel_dyn_load_sym(lib, "ZSTD_CCtx_setParameter", &g_zstd.cctx_set_param) &&
        keel_dyn_load_sym(lib, "ZSTD_compress2", &g_zstd.compress2) &&
        keel_dyn_load_sym(lib, "ZSTD_createDStream", &g_zstd.create_dstream) &&
        keel_dyn_load_sym(lib, "ZSTD_freeDStream", &g_zstd.free_dstream) &&
        keel_dyn_load_sym(lib, "ZSTD_initDStream", &g_zstd.init_dstream) &&
        keel_dyn_load_sym(lib, "ZSTD_decompressStream", &g_zstd.decompress_stream);
    if (!ok) {
        keel_dyn_close(lib);
        memset(&g_zstd, 0, sizeof(g_zstd));
        return;
    }
    g_zstd.lib = lib;
    g_zstd.ready = true;
}

#if defined(_WIN32)
static BOOL CALLBACK keel_zstd_init_win(PINIT_ONCE once, PVOID param, PVOID* ctx) {
    (void)once; (void)param; (void)ctx;
    keel_zstd_init_impl();
    return TRUE;
}
#endif

static bool keel_zstd_ready(void) {
    if (keel_native_disabled()) return false;
#if defined(_WIN32)
    InitOnceExecuteOnce(&g_zstd_once, keel_zstd_init_win, NULL, NULL);
#else
    pthread_once(&g_zstd_once, keel_zstd_init_impl);
#endif
    return g_zstd.ready;
}

#define ZSTD_FN(name) (g_zstd.name)
#define ZSTD_isError            ZSTD_FN(is_error)
#define ZSTD_compressBound      ZSTD_FN(compress_bound)
#define ZSTD_createCCtx         ZSTD_FN(create_cctx)
#define ZSTD_freeCCtx           ZSTD_FN(free_cctx)
#define ZSTD_CCtx_setParameter  ZSTD_FN(cctx_set_param)
#define ZSTD_compress2          ZSTD_FN(compress2)
#define ZSTD_createDStream      ZSTD_FN(create_dstream)
#define ZSTD_freeDStream        ZSTD_FN(free_dstream)
#define ZSTD_initDStream        ZSTD_FN(init_dstream)
#define ZSTD_decompressStream   ZSTD_FN(decompress_stream)
#endif /* KEEL_COMPRESS_STATIC_ZSTD */

int32_t keel_rt_zstd_compress(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t** out_ptr, size_t* out_len) {
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    if (!keel_zstd_ready()) return KEEL_COMPRESS_UNAVAILABLE;

    int zlevel = (level == 0) ? 3 : (int)level;
    size_t bound = ZSTD_compressBound(in_len);
    if (ZSTD_isError(bound) || bound == 0) return KEEL_COMPRESS_SYSTEM;

    uint8_t* dst = (uint8_t*)malloc(bound);
    if (!dst) return KEEL_COMPRESS_SYSTEM;

    ZSTD_CCtx* cctx = ZSTD_createCCtx();
    if (!cctx) {
        free(dst);
        return KEEL_COMPRESS_SYSTEM;
    }

    size_t set_lvl = ZSTD_CCtx_setParameter(cctx, ZSTD_c_compressionLevel, zlevel);
    size_t set_chk = ZSTD_CCtx_setParameter(cctx, ZSTD_c_checksumFlag, 1);
    if (ZSTD_isError(set_lvl) || ZSTD_isError(set_chk)) {
        ZSTD_freeCCtx(cctx);
        free(dst);
        return KEEL_COMPRESS_INVALID;
    }

    uint8_t dummy = 0;
    const void* src = (in_len > 0) ? (const void*)in : (const void*)&dummy;
    size_t written = ZSTD_compress2(cctx, dst, bound, src, in_len);
    ZSTD_freeCCtx(cctx);

    if (ZSTD_isError(written)) {
        free(dst);
        return KEEL_COMPRESS_SYSTEM;
    }
    *out_ptr = dst;
    *out_len = written;
    return KEEL_COMPRESS_OK;
}

int32_t keel_rt_zstd_decompress(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    uint8_t** out_ptr, size_t* out_len) {
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    if (!keel_zstd_ready()) return KEEL_COMPRESS_UNAVAILABLE;
    if (in_len == 0) return KEEL_COMPRESS_INVALID;

    ZSTD_DStream* dstream = ZSTD_createDStream();
    if (!dstream) return KEEL_COMPRESS_SYSTEM;
    size_t init_res = ZSTD_initDStream(dstream);
    if (ZSTD_isError(init_res)) {
        ZSTD_freeDStream(dstream);
        return KEEL_COMPRESS_SYSTEM;
    }

    keel_cbuf_t out;
    keel_cbuf_init(&out, max_output_bytes);
    uint8_t scratch[KEEL_COMPRESS_SCRATCH_BYTES];

    ZSTD_inBuffer zin;
    zin.src = in;
    zin.size = in_len;
    zin.pos = 0;

    size_t last_ret = 0;
    bool had_frame = false;
    int32_t status = KEEL_COMPRESS_OK;

    while (zin.pos < zin.size || last_ret > 0) {
        had_frame = true;
        size_t prev_in = zin.pos;
        bool at_limit = (out.len >= max_output_bytes);
        size_t req_out = at_limit ? 1u : keel_min_sz(sizeof(scratch), max_output_bytes - out.len);

        ZSTD_outBuffer zout;
        zout.dst = scratch;
        zout.size = req_out;
        zout.pos = 0;

        last_ret = ZSTD_decompressStream(dstream, &zout, &zin);
        if (ZSTD_isError(last_ret)) {
            status = KEEL_COMPRESS_INVALID;
            break;
        }
        if (zout.pos > 0) {
            if (at_limit) {
                status = KEEL_COMPRESS_LIMIT_EXCEEDED;
                break;
            }
            status = keel_cbuf_append(&out, scratch, zout.pos);
            if (status != KEEL_COMPRESS_OK) break;
        }
        if (zin.pos == prev_in && zout.pos == 0 && last_ret > 0) {
            /* No input consumed and no output produced while frame expects more data. */
            status = KEEL_COMPRESS_INVALID;
            break;
        }
    }

    ZSTD_freeDStream(dstream);

    if (status != KEEL_COMPRESS_OK) {
        keel_cbuf_free(&out);
        return status;
    }
    if (!had_frame || last_ret != 0) {
        keel_cbuf_free(&out);
        return KEEL_COMPRESS_INVALID;
    }
    return keel_cbuf_finish(&out, out_ptr, out_len);
}

#else

static bool keel_zstd_ready(void) { return false; }

int32_t keel_rt_zstd_compress(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t** out_ptr, size_t* out_len) {
    (void)level;
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    return KEEL_COMPRESS_UNAVAILABLE;
}

int32_t keel_rt_zstd_decompress(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    uint8_t** out_ptr, size_t* out_len) {
    (void)max_output_bytes;
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    return KEEL_COMPRESS_UNAVAILABLE;
}

#endif /* KEEL_HAS_LIBZSTD */

/* ========================================================================== */
/* Backend 2: zlib (RFC 1952 Gzip, RFC 1950 Zlib, RFC 1951 raw Deflate)       */
/* ========================================================================== */

#if KEEL_HAS_ZLIB

#if defined(KEEL_COMPRESS_STATIC_ZLIB)
static bool keel_zlib_ready(void) { return !keel_native_disabled(); }
#define KEEL_Z_deflateInit2_  deflateInit2_
#define KEEL_Z_deflate        deflate
#define KEEL_Z_deflateEnd     deflateEnd
#define KEEL_Z_inflateInit2_  inflateInit2_
#define KEEL_Z_inflate        inflate
#define KEEL_Z_inflateReset   inflateReset
#define KEEL_Z_inflateEnd     inflateEnd
#else
typedef struct {
    keel_dyn_lib_t lib;
    bool ready;
    int (*deflate_init2)(z_streamp, int, int, int, int, int, const char*, int);
    int (*deflate_fn)(z_streamp, int);
    int (*deflate_end)(z_streamp);
    int (*inflate_init2)(z_streamp, int, const char*, int);
    int (*inflate_fn)(z_streamp, int);
    int (*inflate_reset)(z_streamp);
    int (*inflate_end)(z_streamp);
} keel_zlib_api_t;

static keel_zlib_api_t g_zlib;
static keel_once_t g_zlib_once = KEEL_ONCE_INIT;

static void keel_zlib_init_impl(void) {
    static const char* const candidates[] = {
#if defined(KEEL_ZLIB_DYN_PATH)
        KEEL_ZLIB_DYN_PATH,
#endif
#if defined(__APPLE__)
        "/usr/lib/libz.1.dylib",
        "libz.1.dylib",
        "libz.dylib",
#elif defined(_WIN32)
        "zlib1.dll",
        "zlib.dll",
#else
        "libz.so.1",
        "libz.so",
#endif
        NULL
    };
    keel_dyn_lib_t lib = keel_dyn_open_candidates("KEEL_ZLIB_LIB", candidates);
    if (!lib) return;
    bool ok =
        keel_dyn_load_sym(lib, "deflateInit2_", &g_zlib.deflate_init2) &&
        keel_dyn_load_sym(lib, "deflate", &g_zlib.deflate_fn) &&
        keel_dyn_load_sym(lib, "deflateEnd", &g_zlib.deflate_end) &&
        keel_dyn_load_sym(lib, "inflateInit2_", &g_zlib.inflate_init2) &&
        keel_dyn_load_sym(lib, "inflate", &g_zlib.inflate_fn) &&
        keel_dyn_load_sym(lib, "inflateReset", &g_zlib.inflate_reset) &&
        keel_dyn_load_sym(lib, "inflateEnd", &g_zlib.inflate_end);
    if (!ok) {
        keel_dyn_close(lib);
        memset(&g_zlib, 0, sizeof(g_zlib));
        return;
    }
    g_zlib.lib = lib;
    g_zlib.ready = true;
}

#if defined(_WIN32)
static BOOL CALLBACK keel_zlib_init_win(PINIT_ONCE once, PVOID param, PVOID* ctx) {
    (void)once; (void)param; (void)ctx;
    keel_zlib_init_impl();
    return TRUE;
}
#endif

static bool keel_zlib_ready(void) {
    if (keel_native_disabled()) return false;
#if defined(_WIN32)
    InitOnceExecuteOnce(&g_zlib_once, keel_zlib_init_win, NULL, NULL);
#else
    pthread_once(&g_zlib_once, keel_zlib_init_impl);
#endif
    return g_zlib.ready;
}

#define KEEL_Z_deflateInit2_  (g_zlib.deflate_init2)
#define KEEL_Z_deflate        (g_zlib.deflate_fn)
#define KEEL_Z_deflateEnd     (g_zlib.deflate_end)
#define KEEL_Z_inflateInit2_  (g_zlib.inflate_init2)
#define KEEL_Z_inflate        (g_zlib.inflate_fn)
#define KEEL_Z_inflateReset   (g_zlib.inflate_reset)
#define KEEL_Z_inflateEnd     (g_zlib.inflate_end)
#endif /* KEEL_COMPRESS_STATIC_ZLIB */

static int32_t keel_zlib_compress_window(
    const uint8_t* in, size_t in_len, int32_t level, int window_bits,
    uint8_t** out_ptr, size_t* out_len) {
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    if (!keel_zlib_ready()) return KEEL_COMPRESS_UNAVAILABLE;

    int zlevel = Z_DEFAULT_COMPRESSION;
    if (level > 0) {
        zlevel = (level > 9) ? 9 : (int)level;
    }

    z_stream zs;
    memset(&zs, 0, sizeof(zs));
    int rc = KEEL_Z_deflateInit2_(
        &zs, zlevel, Z_DEFLATED, window_bits, 8, Z_DEFAULT_STRATEGY,
        ZLIB_VERSION, (int)sizeof(z_stream));
    if (rc != Z_OK) return KEEL_COMPRESS_SYSTEM;

    keel_cbuf_t out;
    keel_cbuf_init(&out, SIZE_MAX);
    uint8_t scratch[KEEL_COMPRESS_SCRATCH_BYTES];

    size_t in_off = 0;
    uint8_t dummy = 0;
    int32_t status = KEEL_COMPRESS_OK;

    for (;;) {
        if (zs.avail_in == 0 && in_off < in_len) {
            size_t chunk = keel_min_sz(in_len - in_off, (size_t)KEEL_ZLIB_MAX_CHUNK);
            zs.next_in = (Bytef*)(uintptr_t)(in + in_off);
            zs.avail_in = (uInt)chunk;
            in_off += chunk;
        } else if (in_len == 0 && zs.next_in == NULL) {
            zs.next_in = (Bytef*)&dummy;
            zs.avail_in = 0;
        }
        int flush = (in_off >= in_len) ? Z_FINISH : Z_NO_FLUSH;

        zs.next_out = (Bytef*)scratch;
        zs.avail_out = (uInt)sizeof(scratch);

        rc = KEEL_Z_deflate(&zs, flush);
        size_t produced = sizeof(scratch) - (size_t)zs.avail_out;
        if (produced > 0) {
            status = keel_cbuf_append(&out, scratch, produced);
            if (status != KEEL_COMPRESS_OK) break;
        }
        if (rc == Z_STREAM_END) {
            break;
        }
        if (rc != Z_OK && rc != Z_BUF_ERROR) {
            status = KEEL_COMPRESS_SYSTEM;
            break;
        }
        if (rc == Z_BUF_ERROR && produced == 0 && in_off >= in_len && zs.avail_in == 0) {
            status = KEEL_COMPRESS_SYSTEM;
            break;
        }
    }

    KEEL_Z_deflateEnd(&zs);
    if (status != KEEL_COMPRESS_OK) {
        keel_cbuf_free(&out);
        return status;
    }
    return keel_cbuf_finish(&out, out_ptr, out_len);
}

static int32_t keel_zlib_decompress_window(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    int window_bits, bool allow_multi_member, size_t max_members,
    uint8_t** out_ptr, size_t* out_len) {
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    if (!keel_zlib_ready()) return KEEL_COMPRESS_UNAVAILABLE;
    if (in_len == 0) return KEEL_COMPRESS_INVALID;

    z_stream zs;
    memset(&zs, 0, sizeof(zs));
    int rc = KEEL_Z_inflateInit2_(&zs, window_bits, ZLIB_VERSION, (int)sizeof(z_stream));
    if (rc != Z_OK) return KEEL_COMPRESS_SYSTEM;

    keel_cbuf_t out;
    keel_cbuf_init(&out, max_output_bytes);
    uint8_t scratch[KEEL_COMPRESS_SCRATCH_BYTES];

    size_t in_off = 0;
    size_t members = 1u;
    int32_t status = KEEL_COMPRESS_OK;
    bool done = false;

    while (!done) {
        if (zs.avail_in == 0 && in_off < in_len) {
            size_t chunk = keel_min_sz(in_len - in_off, (size_t)KEEL_ZLIB_MAX_CHUNK);
            zs.next_in = (Bytef*)(uintptr_t)(in + in_off);
            zs.avail_in = (uInt)chunk;
            in_off += chunk;
        }

        bool at_limit = (out.len >= max_output_bytes);
        uInt req_out = at_limit
            ? 1u
            : (uInt)keel_min_sz(sizeof(scratch), max_output_bytes - out.len);
        zs.next_out = (Bytef*)scratch;
        zs.avail_out = req_out;

        uInt prev_in = zs.avail_in;
        rc = KEEL_Z_inflate(&zs, Z_NO_FLUSH);
        size_t produced = (size_t)(req_out - zs.avail_out);

        if (produced > 0) {
            if (at_limit) {
                status = KEEL_COMPRESS_LIMIT_EXCEEDED;
                break;
            }
            status = keel_cbuf_append(&out, scratch, produced);
            if (status != KEEL_COMPRESS_OK) break;
        }

        if (rc == Z_STREAM_END) {
            size_t rem_in = (in_len - in_off) + (size_t)zs.avail_in;
            if (rem_in == 0) {
                done = true;
                break;
            }
            if (allow_multi_member) {
                if (max_members > 0u && members >= max_members) {
                    status = KEEL_COMPRESS_LIMIT_EXCEEDED;
                    break;
                }
                members += 1u;
                if (KEEL_Z_inflateReset(&zs) != Z_OK) {
                    status = KEEL_COMPRESS_SYSTEM;
                    break;
                }
                continue;
            }
            /* Single-member zlib/raw-deflate rejects trailing garbage. */
            status = KEEL_COMPRESS_INVALID;
            break;
        }
        if (rc == Z_OK) {
            continue;
        }
        if (rc == Z_BUF_ERROR) {
            if (produced == 0 && zs.avail_in == prev_in && in_off >= in_len && zs.avail_in == 0) {
                status = KEEL_COMPRESS_INVALID;
                break;
            }
            if (produced == 0 && zs.avail_in == prev_in && at_limit) {
                /* Cannot make progress without writing past limit. */
                status = KEEL_COMPRESS_LIMIT_EXCEEDED;
                break;
            }
            continue;
        }
        if (rc == Z_MEM_ERROR) {
            status = KEEL_COMPRESS_SYSTEM;
            break;
        }
        status = KEEL_COMPRESS_INVALID;
        break;
    }

    KEEL_Z_inflateEnd(&zs);
    if (status != KEEL_COMPRESS_OK || !done) {
        keel_cbuf_free(&out);
        return (status != KEEL_COMPRESS_OK) ? status : KEEL_COMPRESS_INVALID;
    }
    return keel_cbuf_finish(&out, out_ptr, out_len);
}

int32_t keel_rt_gzip_compress(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t** out_ptr, size_t* out_len) {
    return keel_zlib_compress_window(in, in_len, level, 15 + 16, out_ptr, out_len);
}

int32_t keel_rt_gzip_decompress(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    uint8_t** out_ptr, size_t* out_len) {
    return keel_zlib_decompress_window(in, in_len, max_output_bytes, 15 + 16, true, 0u, out_ptr, out_len);
}

int32_t keel_rt_gzip_decompress_limited(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    size_t max_members,
    uint8_t** out_ptr, size_t* out_len) {
    return keel_zlib_decompress_window(in, in_len, max_output_bytes, 15 + 16, true, max_members, out_ptr, out_len);
}

int32_t keel_rt_zlib_compress(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t** out_ptr, size_t* out_len) {
    return keel_zlib_compress_window(in, in_len, level, 15, out_ptr, out_len);
}

int32_t keel_rt_zlib_decompress(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    uint8_t** out_ptr, size_t* out_len) {
    return keel_zlib_decompress_window(in, in_len, max_output_bytes, 15, false, 0u, out_ptr, out_len);
}

int32_t keel_rt_deflate_compress(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t** out_ptr, size_t* out_len) {
    return keel_zlib_compress_window(in, in_len, level, -15, out_ptr, out_len);
}

int32_t keel_rt_deflate_decompress(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    uint8_t** out_ptr, size_t* out_len) {
    return keel_zlib_decompress_window(in, in_len, max_output_bytes, -15, false, 0u, out_ptr, out_len);
}

#else

static bool keel_zlib_ready(void) { return false; }

int32_t keel_rt_gzip_compress(const uint8_t* in, size_t in_len, int32_t level, uint8_t** out_ptr, size_t* out_len) {
    (void)level;
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    return KEEL_COMPRESS_UNAVAILABLE;
}
int32_t keel_rt_gzip_decompress(const uint8_t* in, size_t in_len, size_t max_out, uint8_t** out_ptr, size_t* out_len) {
    (void)max_out;
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    return KEEL_COMPRESS_UNAVAILABLE;
}
int32_t keel_rt_gzip_decompress_limited(const uint8_t* in, size_t in_len, size_t max_out, size_t max_members, uint8_t** out_ptr, size_t* out_len) {
    (void)max_out;
    (void)max_members;
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    return KEEL_COMPRESS_UNAVAILABLE;
}
int32_t keel_rt_zlib_compress(const uint8_t* in, size_t in_len, int32_t level, uint8_t** out_ptr, size_t* out_len) {
    (void)level;
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    return KEEL_COMPRESS_UNAVAILABLE;
}
int32_t keel_rt_zlib_decompress(const uint8_t* in, size_t in_len, size_t max_out, uint8_t** out_ptr, size_t* out_len) {
    (void)max_out;
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    return KEEL_COMPRESS_UNAVAILABLE;
}
int32_t keel_rt_deflate_compress(const uint8_t* in, size_t in_len, int32_t level, uint8_t** out_ptr, size_t* out_len) {
    (void)level;
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    return KEEL_COMPRESS_UNAVAILABLE;
}
int32_t keel_rt_deflate_decompress(const uint8_t* in, size_t in_len, size_t max_out, uint8_t** out_ptr, size_t* out_len) {
    (void)max_out;
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    return KEEL_COMPRESS_UNAVAILABLE;
}

#endif /* KEEL_HAS_ZLIB */

/* ========================================================================== */
/* Backend 3: liblz4 (LZ4 Frame Format v1.6+, magic 0x184D2204)               */
/* ========================================================================== */

#if KEEL_HAS_LZ4

#if defined(KEEL_COMPRESS_STATIC_LZ4)
static bool keel_lz4_ready(void) { return !keel_native_disabled(); }
#define KEEL_LZ4F_isError              LZ4F_isError
#define KEEL_LZ4F_compressFrameBound   LZ4F_compressFrameBound
#define KEEL_LZ4F_compressFrame        LZ4F_compressFrame
#define KEEL_LZ4F_createDecompCtx      LZ4F_createDecompressionContext
#define KEEL_LZ4F_freeDecompCtx        LZ4F_freeDecompressionContext
#define KEEL_LZ4F_decompress           LZ4F_decompress
#else
typedef struct {
    keel_dyn_lib_t lib;
    bool ready;
    unsigned (*is_error)(LZ4F_errorCode_t);
    size_t (*compress_frame_bound)(size_t, const LZ4F_preferences_t*);
    size_t (*compress_frame)(void*, size_t, const void*, size_t, const LZ4F_preferences_t*);
    LZ4F_errorCode_t (*create_dctx)(LZ4F_dctx**, unsigned);
    LZ4F_errorCode_t (*free_dctx)(LZ4F_dctx*);
    size_t (*decompress)(LZ4F_dctx*, void*, size_t*, const void*, size_t*, const LZ4F_decompressOptions_t*);
} keel_lz4_api_t;

static keel_lz4_api_t g_lz4;
static keel_once_t g_lz4_once = KEEL_ONCE_INIT;

static void keel_lz4_init_impl(void) {
    static const char* const candidates[] = {
#if defined(KEEL_LZ4_DYN_PATH)
        KEEL_LZ4_DYN_PATH,
#endif
#if defined(__APPLE__)
        "liblz4.1.dylib",
        "liblz4.dylib",
        "/opt/homebrew/opt/lz4/lib/liblz4.1.dylib",
        "/usr/local/opt/lz4/lib/liblz4.1.dylib",
#elif defined(_WIN32)
        "lz4.dll",
        "liblz4.dll",
#else
        "liblz4.so.1",
        "liblz4.so",
#endif
        NULL
    };
    keel_dyn_lib_t lib = keel_dyn_open_candidates("KEEL_LZ4_LIB", candidates);
    if (!lib) return;
    bool ok =
        keel_dyn_load_sym(lib, "LZ4F_isError", &g_lz4.is_error) &&
        keel_dyn_load_sym(lib, "LZ4F_compressFrameBound", &g_lz4.compress_frame_bound) &&
        keel_dyn_load_sym(lib, "LZ4F_compressFrame", &g_lz4.compress_frame) &&
        keel_dyn_load_sym(lib, "LZ4F_createDecompressionContext", &g_lz4.create_dctx) &&
        keel_dyn_load_sym(lib, "LZ4F_freeDecompressionContext", &g_lz4.free_dctx) &&
        keel_dyn_load_sym(lib, "LZ4F_decompress", &g_lz4.decompress);
    if (!ok) {
        keel_dyn_close(lib);
        memset(&g_lz4, 0, sizeof(g_lz4));
        return;
    }
    g_lz4.lib = lib;
    g_lz4.ready = true;
}

#if defined(_WIN32)
static BOOL CALLBACK keel_lz4_init_win(PINIT_ONCE once, PVOID param, PVOID* ctx) {
    (void)once; (void)param; (void)ctx;
    keel_lz4_init_impl();
    return TRUE;
}
#endif

static bool keel_lz4_ready(void) {
    if (keel_native_disabled()) return false;
#if defined(_WIN32)
    InitOnceExecuteOnce(&g_lz4_once, keel_lz4_init_win, NULL, NULL);
#else
    pthread_once(&g_lz4_once, keel_lz4_init_impl);
#endif
    return g_lz4.ready;
}

#define KEEL_LZ4F_isError              (g_lz4.is_error)
#define KEEL_LZ4F_compressFrameBound   (g_lz4.compress_frame_bound)
#define KEEL_LZ4F_compressFrame        (g_lz4.compress_frame)
#define KEEL_LZ4F_createDecompCtx      (g_lz4.create_dctx)
#define KEEL_LZ4F_freeDecompCtx        (g_lz4.free_dctx)
#define KEEL_LZ4F_decompress           (g_lz4.decompress)
#endif /* KEEL_COMPRESS_STATIC_LZ4 */

int32_t keel_rt_lz4_compress(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t** out_ptr, size_t* out_len) {
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    if (!keel_lz4_ready()) return KEEL_COMPRESS_UNAVAILABLE;

    /* Match std/compress/lz4.kova wire profile: 64 KiB independent blocks +
     * content size + content XXH32 checksum so pure-Kova & CLI interop 100%. */
    LZ4F_preferences_t prefs;
    memset(&prefs, 0, sizeof(prefs));
    prefs.frameInfo.blockSizeID = LZ4F_max64KB;
    prefs.frameInfo.blockMode = LZ4F_blockIndependent;
    prefs.frameInfo.contentChecksumFlag = LZ4F_contentChecksumEnabled;
    prefs.frameInfo.contentSize = (unsigned long long)in_len;
    prefs.compressionLevel = (int)level;

    size_t bound = KEEL_LZ4F_compressFrameBound(in_len, &prefs);
    if (bound == 0) return KEEL_COMPRESS_SYSTEM;

    uint8_t* dst = (uint8_t*)malloc(bound);
    if (!dst) return KEEL_COMPRESS_SYSTEM;

    uint8_t dummy = 0;
    const void* src = (in_len > 0) ? (const void*)in : (const void*)&dummy;
    size_t written = KEEL_LZ4F_compressFrame(dst, bound, src, in_len, &prefs);
    if (KEEL_LZ4F_isError(written)) {
        free(dst);
        return KEEL_COMPRESS_SYSTEM;
    }
    *out_ptr = dst;
    *out_len = written;
    return KEEL_COMPRESS_OK;
}

int32_t keel_rt_lz4_decompress(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    uint8_t** out_ptr, size_t* out_len) {
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    if (!keel_lz4_ready()) return KEEL_COMPRESS_UNAVAILABLE;
    if (in_len == 0) return KEEL_COMPRESS_INVALID;

    LZ4F_dctx* dctx = NULL;
    LZ4F_errorCode_t create_rc = KEEL_LZ4F_createDecompCtx(&dctx, LZ4F_VERSION);
    if (KEEL_LZ4F_isError(create_rc) || !dctx) return KEEL_COMPRESS_SYSTEM;

    keel_cbuf_t out;
    keel_cbuf_init(&out, max_output_bytes);
    uint8_t scratch[KEEL_COMPRESS_SCRATCH_BYTES];
    LZ4F_decompressOptions_t opts;
    memset(&opts, 0, sizeof(opts));

    size_t in_pos = 0;
    size_t hint = 0;
    bool had_frame = false;
    int32_t status = KEEL_COMPRESS_OK;

    while (in_pos < in_len || hint > 0) {
        had_frame = true;
        bool at_limit = (out.len >= max_output_bytes);
        size_t dst_sz = at_limit ? 1u : keel_min_sz(sizeof(scratch), max_output_bytes - out.len);
        size_t src_sz = in_len - in_pos;

        hint = KEEL_LZ4F_decompress(dctx, scratch, &dst_sz, in + in_pos, &src_sz, &opts);
        if (KEEL_LZ4F_isError(hint)) {
            status = KEEL_COMPRESS_INVALID;
            break;
        }
        in_pos += src_sz;
        if (dst_sz > 0) {
            if (at_limit) {
                status = KEEL_COMPRESS_LIMIT_EXCEEDED;
                break;
            }
            status = keel_cbuf_append(&out, scratch, dst_sz);
            if (status != KEEL_COMPRESS_OK) break;
        }
        if (src_sz == 0 && dst_sz == 0 && hint > 0) {
            status = KEEL_COMPRESS_INVALID;
            break;
        }
    }

    KEEL_LZ4F_freeDecompCtx(dctx);

    if (status != KEEL_COMPRESS_OK) {
        keel_cbuf_free(&out);
        return status;
    }
    if (!had_frame || hint != 0) {
        keel_cbuf_free(&out);
        return KEEL_COMPRESS_INVALID;
    }
    return keel_cbuf_finish(&out, out_ptr, out_len);
}

#else

static bool keel_lz4_ready(void) { return false; }

int32_t keel_rt_lz4_compress(
    const uint8_t* in, size_t in_len, int32_t level,
    uint8_t** out_ptr, size_t* out_len) {
    (void)level;
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    return KEEL_COMPRESS_UNAVAILABLE;
}

int32_t keel_rt_lz4_decompress(
    const uint8_t* in, size_t in_len, size_t max_output_bytes,
    uint8_t** out_ptr, size_t* out_len) {
    (void)max_output_bytes;
    if (!keel_check_args(in, in_len, out_ptr, out_len)) return KEEL_COMPRESS_INVALID;
    return KEEL_COMPRESS_UNAVAILABLE;
}

#endif /* KEEL_HAS_LZ4 */

/* ========================================================================== */
/* Capabilities Bitmask (Brotli intentionally excluded from lean core!)       */
/* ========================================================================== */

uint32_t keel_rt_compress_caps(void) {
    uint32_t caps = 0u;
    if (keel_zstd_ready()) caps |= KEEL_COMPRESS_CAP_ZSTD;
    if (keel_zlib_ready()) caps |= KEEL_COMPRESS_CAP_ZLIB;
    if (keel_lz4_ready())  caps |= KEEL_COMPRESS_CAP_LZ4;
    /* KEEL_COMPRESS_CAP_BROTLI (8) is intentionally NOT set in lean core. */
    return caps;
}

#endif /* KOVA_HAS_NATIVE_COMPRESS */

#endif /* __wasm__ */
