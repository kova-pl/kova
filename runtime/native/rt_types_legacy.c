#include "kova/runtime/rt_mem.h"
#define KEEL_RT_WASM_INTERNAL
#include "kova/runtime/rt_wasm.h"
#include "kova/runtime/rt_audit_internal.h"

#if !defined(__wasm__)
#include "kova/runtime/rt_internal.h"
#include <stdlib.h>
#include <string.h>
#endif

#if !defined(__wasm__)
#include <locale.h>
#include <stdarg.h>
#include <stdio.h>

int keel_format_snprintf(char* output, size_t capacity, const char* format, ...) {
    va_list args;
    va_start(args, format);
    int length = vsnprintf(output, capacity, format, args);
    va_end(args);
    return length;
}

const char* keel_json_format_f64(double value, int64_t address) {
    char* buffer = (char*)(uintptr_t)address;
#if defined(_WIN32)
    /* UCRT _gcvt leaves a trailing decimal point on integral values, including -0. */
    snprintf(buffer, 32, "%.17g", value);
    return buffer;
#else
    return gcvt(value, 17, buffer);
#endif
}

const char* keel_json_decimal_point(void) { return localeconv()->decimal_point; }

double keel_json_parse_f64(const char* text) { return strtod(text, NULL); }
#endif

/* The seed treats both handles as opaque and owns them through its arenas. */
typedef struct {
    void* data;
    size_t len;
    size_t cap;
    void* arena;
} legacy_vector_t;

static int64_t legacy_vector_new(void) {
    void* arena = keel_mem_has_scoped_arena() ? keel_mem_current() : NULL;
    legacy_vector_t* v = arena ? keel_mem_scoped_alloc(arena, sizeof(*v), 16)
                               : keel_rt_audit_calloc(sizeof(*v));
    if (v) {
        *v = (legacy_vector_t){.arena = arena};
        if (!arena) keel_rt_audit_change_handles(1);
    }
    return (int64_t)(uintptr_t)v;
}

static bool legacy_vector_reserve_slot(legacy_vector_t* v, size_t element_size) {
    if (v->len < v->cap) return true;
    if (v->cap > SIZE_MAX / element_size / 2) return false;
    size_t capacity = v->cap ? v->cap * 2 : (v->arena ? 16 : 64);
    size_t old_size = v->cap * element_size;
    size_t size = capacity * element_size;
    void* data = v->arena ? keel_mem_scoped_alloc(v->arena, size, 16)
                         : keel_rt_audit_realloc(v->data, old_size, size);
    if (!data) return false;
    if (v->arena && old_size) memcpy(data, v->data, old_size);
    v->data = data;
    v->cap = capacity;
    return true;
}

static bool legacy_vector_has_index(const legacy_vector_t* v, int64_t idx) {
    /* Even the smallest supported element is a pointer or an int64_t, so
     * len cannot reach the unsigned representation of a negative index. */
    return v && (uint64_t)idx < v->len;
}

int64_t keel_ivec_new(void) { return legacy_vector_new(); }
int64_t keel_svec_new(void) { return legacy_vector_new(); }

int64_t keel_ivec_len(int64_t h) {
    const legacy_vector_t* v = (const legacy_vector_t*)(uintptr_t)h;
    return v ? (int64_t)v->len : 0;
}

int64_t keel_svec_len(int64_t h) { return keel_ivec_len(h); }

int64_t keel_ivec_push(int64_t h, int64_t val) {
    legacy_vector_t* v = (legacy_vector_t*)(uintptr_t)h;
    if (!v || !legacy_vector_reserve_slot(v, sizeof(val))) return -1;
    ((int64_t*)v->data)[v->len] = val;
    return (int64_t)v->len++;
}

int64_t keel_ivec_get(int64_t h, int64_t idx) {
    const legacy_vector_t* v = (const legacy_vector_t*)(uintptr_t)h;
    return legacy_vector_has_index(v, idx) ? ((const int64_t*)v->data)[idx] : 0;
}

int64_t keel_ivec_set(int64_t h, int64_t idx, int64_t val) {
    legacy_vector_t* v = (legacy_vector_t*)(uintptr_t)h;
    if (!legacy_vector_has_index(v, idx)) return -1;
    ((int64_t*)v->data)[idx] = val;
    return 0;
}

static char* copy_string(void* arena, const char* s, size_t size) {
    char* copy = arena ? keel_mem_scoped_alloc(arena, size, 1) : keel_rt_audit_malloc(size);
    if (copy) memcpy(copy, s, size);
    return copy;
}

int64_t keel_svec_push(int64_t h, const char* s) {
    legacy_vector_t* v = (legacy_vector_t*)(uintptr_t)h;
    if (!v || (v->len == v->cap && v->cap > SIZE_MAX / sizeof(char*) / 2)) return -1;
    if (!s) s = "";
    size_t size = strlen(s) + 1;
    char* copy = copy_string(v->arena, s, size);
    if (!copy) return -1;
    if (!legacy_vector_reserve_slot(v, sizeof(copy))) {
        if (!v->arena) keel_rt_audit_free(copy, size);
        return -1;
    }
    ((char**)v->data)[v->len] = copy;
    return (int64_t)v->len++;
}

const char* keel_svec_get(int64_t h, int64_t idx) {
    const legacy_vector_t* v = (const legacy_vector_t*)(uintptr_t)h;
    return legacy_vector_has_index(v, idx) ? ((char* const*)v->data)[idx] : "";
}

int64_t keel_svec_set(int64_t h, int64_t idx, const char* s) {
    legacy_vector_t* v = (legacy_vector_t*)(uintptr_t)h;
    if (!legacy_vector_has_index(v, idx)) return -1;
    if (!s) s = "";
    char* copy = copy_string(v->arena, s, strlen(s) + 1);
    if (!copy) return -1;
    char** slot = &((char**)v->data)[idx];
    if (!v->arena) keel_rt_audit_free(*slot, strlen(*slot) + 1);
    *slot = copy;
    return 0;
}
