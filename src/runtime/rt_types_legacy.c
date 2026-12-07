#include "keel/runtime/rt_mem.h"
#include "keel/runtime/rt_types.h"
#define KEEL_RT_WASM_INTERNAL
#include "keel/runtime/rt_wasm.h"
#include "keel/runtime/rt_audit_internal.h"

#if !defined(__wasm__)
#include "keel/runtime/rt_internal.h"
#include <stdlib.h>
#include <string.h>
#endif

#include "rt_strbuf_internal.h"

#if !defined(__wasm__)
#include <locale.h>

const char* keel_json_format_f64(double value, int64_t address) {
    char* buffer = (char*)(uintptr_t)address;
#if defined(_WIN32)
    return _gcvt(value, 17, buffer);
#else
    return gcvt(value, 17, buffer);
#endif
}

const char* keel_json_decimal_point(void) { return localeconv()->decimal_point; }

double keel_json_parse_f64(const char* text) { return strtod(text, NULL); }
#endif

// ── Bootstrap-friendly handle-based Vec<i64> / Vec<str> & i64-returning buf ops ──

typedef struct {
    int64_t* data;
    size_t len;
    size_t cap;
    void* arena;
} keel_c_ivec_t;

typedef struct {
    char** data;
    size_t len;
    size_t cap;
    void* arena;
} keel_c_svec_t;

static void* legacy_vector_grow(void* arena, void* data, size_t old_size, size_t new_size) {
    if (!arena) return keel_rt_audit_realloc(data, old_size, new_size);
    void* grown = keel_mem_scoped_alloc(arena, new_size, 16);
    if (grown && old_size) memcpy(grown, data, old_size);
    return grown;
}

int64_t keel_ivec_new(void) {
    void* arena = keel_mem_has_scoped_arena() ? keel_mem_current() : NULL;
    keel_c_ivec_t* v = arena ? keel_mem_scoped_alloc(arena, sizeof(*v), 16)
                            : keel_rt_audit_calloc(sizeof(*v));
    if (v) {
        *v = (keel_c_ivec_t){.arena = arena};
        if (!arena) keel_rt_audit_change_handles(1);
    }
    return (int64_t)(uintptr_t)v;
}

int64_t keel_ivec_push(int64_t h, int64_t val) {
    keel_c_ivec_t* v = (keel_c_ivec_t*)(uintptr_t)h;
    if (!v) return -1;
    if (v->len == v->cap) {
        if (v->cap > SIZE_MAX / sizeof(*v->data) / 2) return -1;
        size_t nc = v->cap ? v->cap * 2 : (v->arena ? 16 : 64);
        int64_t* nd = legacy_vector_grow(v->arena, v->data, v->cap * sizeof(*nd), nc * sizeof(*nd));
        if (!nd) return -1;
        v->data = nd;
        v->cap = nc;
    }
    v->data[v->len] = val;
    return (int64_t)(v->len++);
}

int64_t keel_ivec_get(int64_t h, int64_t idx) {
    keel_c_ivec_t* v = (keel_c_ivec_t*)(uintptr_t)h;
    if (!v || idx < 0 || (size_t)idx >= v->len) return 0;
    return v->data[idx];
}

int64_t keel_ivec_set(int64_t h, int64_t idx, int64_t val) {
    keel_c_ivec_t* v = (keel_c_ivec_t*)(uintptr_t)h;
    if (!v || idx < 0 || (size_t)idx >= v->len) return -1;
    v->data[idx] = val;
    return 0;
}

int64_t keel_ivec_len(int64_t h) {
    keel_c_ivec_t* v = (keel_c_ivec_t*)(uintptr_t)h;
    return v ? (int64_t)v->len : 0;
}

int64_t keel_svec_new(void) {
    void* arena = keel_mem_has_scoped_arena() ? keel_mem_current() : NULL;
    keel_c_svec_t* v = arena ? keel_mem_scoped_alloc(arena, sizeof(*v), 16)
                            : keel_rt_audit_calloc(sizeof(*v));
    if (v) {
        *v = (keel_c_svec_t){.arena = arena};
        if (!arena) keel_rt_audit_change_handles(1);
    }
    return (int64_t)(uintptr_t)v;
}

int64_t keel_svec_push(int64_t h, const char* s) {
    keel_c_svec_t* v = (keel_c_svec_t*)(uintptr_t)h;
    if (!v) return -1;
    if (v->cap > SIZE_MAX / sizeof(*v->data) / 2 && v->len == v->cap) return -1;
    size_t n = s ? strlen(s) : 0;
    char* copy = v->arena ? keel_mem_scoped_alloc(v->arena, n + 1, 1) : keel_rt_audit_malloc(n + 1);
    if (!copy) return -1;
    if (n) memcpy(copy, s, n);
    copy[n] = '\0';
    if (v->len == v->cap) {
        size_t nc = v->cap ? v->cap * 2 : (v->arena ? 16 : 64);
        char** nd = legacy_vector_grow(v->arena, v->data, v->cap * sizeof(*nd), nc * sizeof(*nd));
        if (!nd) {
            if (!v->arena) keel_rt_audit_free(copy, n + 1);
            return -1;
        }
        v->data = nd;
        v->cap = nc;
    }
    v->data[v->len] = copy;
    return (int64_t)(v->len++);
}

const char* keel_svec_get(int64_t h, int64_t idx) {
    keel_c_svec_t* v = (keel_c_svec_t*)(uintptr_t)h;
    if (!v || idx < 0 || (size_t)idx >= v->len) return "";
    return v->data[idx];
}

int64_t keel_svec_set(int64_t h, int64_t idx, const char* s) {
    keel_c_svec_t* v = (keel_c_svec_t*)(uintptr_t)h;
    if (!v || idx < 0 || (size_t)idx >= v->len) return -1;
    size_t n = s ? strlen(s) : 0;
    char* copy = v->arena ? keel_mem_scoped_alloc(v->arena, n + 1, 1) : keel_rt_audit_malloc(n + 1);
    if (!copy) return -1;
    if (n) memcpy(copy, s, n);
    copy[n] = '\0';
    if (!v->arena) keel_rt_audit_free(v->data[idx], strlen(v->data[idx]) + 1);
    v->data[idx] = copy;
    return 0;
}

int64_t keel_svec_len(int64_t h) {
    keel_c_svec_t* v = (keel_c_svec_t*)(uintptr_t)h;
    return v ? (int64_t)v->len : 0;
}

int64_t keel_buf_push_byte_r(int64_t h, int64_t ch) {
    return keel_strbuf_push_byte(h, ch);
}

int64_t keel_buf_push_str_r(int64_t h, const char* s) {
    return keel_strbuf_push_str(h, s);
}

int64_t keel_buf_push_i64_r(int64_t h, int64_t v) {
    return keel_strbuf_push_i64(h, v);
}
