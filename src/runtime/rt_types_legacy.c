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

void keel_vec_i64_init(keel_vec_i64_t* v) { *v = (keel_vec_i64_t){0}; }

void keel_vec_i64_free(keel_vec_i64_t* v) {
    if (!keel_collection_check_unpinned(v->iter_pin)) return;
    uint32_t version = v->version + (v->cap != 0);
    if (v->cap) keel_rt_audit_change_handles(-1);
    keel_rt_audit_free(v->data, v->cap * sizeof(*v->data));
    *v = (keel_vec_i64_t){.version = version};
}

static bool vec_i64_grow(keel_vec_i64_t* v, size_t need) {
    const size_t limit = SIZE_MAX / sizeof(*v->data);
    if (need > limit) return false;
    size_t cap = v->cap ? v->cap : 8;
    while (cap < need) cap = cap > limit / 2 ? need : cap * 2;
    int64_t* data = keel_rt_audit_realloc(v->data, v->cap * sizeof(*data), cap * sizeof(*data));
    if (!data) return false;
    if (!v->cap) keel_rt_audit_change_handles(1);
    v->data = data;
    v->cap = cap;
    return true;
}

bool keel_vec_i64_try_reserve(keel_vec_i64_t* v, size_t extra) {
    if (!keel_collection_check_unpinned(v->iter_pin) || extra > SIZE_MAX - v->len) return false;
    size_t need = v->len + extra;
    if (need <= v->cap) return true;
    if (!vec_i64_grow(v, need)) return false;
    ++v->version;
    return true;
}

bool keel_vec_i64_push(keel_vec_i64_t* v, int64_t val) {
    if (!keel_collection_check_unpinned(v->iter_pin)) return false;
    if (v->len == v->cap && !vec_i64_grow(v, v->len + 1)) return false;
    v->data[v->len++] = val;
    ++v->version;
    return true;
}

void keel_vec_i64_iter_begin(keel_vec_i64_t* v) { keel_collection_begin_pin(&v->iter_pin); }
void keel_vec_i64_iter_end(keel_vec_i64_t* v) { keel_collection_end_pin(&v->iter_pin); }
void keel_vec_i64_check_version(const keel_vec_i64_t* v, uint32_t expected) {
    keel_collection_check_version(v->version, expected);
}

static uint64_t keel_hash_i64(int64_t key, uint64_t seed) {
    uint64_t x = (uint64_t)key ^ seed;
    x ^= x >> 30;
    x *= 0xbf58476d1ce4e5b9ULL;
    x ^= x >> 27;
    x *= 0x94d049bb133111ebULL;
    x ^= x >> 31;
    return x;
}

void keel_map_i64_init(keel_map_i64_t* m, uint64_t rng_seed) {
    memset(m, 0, sizeof(*m));
    m->seed = rng_seed ? rng_seed : 0x9e3779b97f4a7c15ULL;
}

void keel_map_i64_free(keel_map_i64_t* m) {
    if (!keel_collection_check_unpinned(m->iter_pin)) return;
    uint32_t version = m->version + (m->cap != 0);
    if (m->cap) keel_rt_audit_change_handles(-1);
    keel_rt_audit_free(m->keys, m->cap * sizeof(*m->keys));
    keel_rt_audit_free(m->vals, m->cap * sizeof(*m->vals));
    keel_rt_audit_free(m->states, m->cap * sizeof(*m->states));
    *m = (keel_map_i64_t){.version = version};
}

static bool keel_map_i64_rehash(keel_map_i64_t* m, size_t new_cap) {
    const size_t word_bytes = new_cap * sizeof(int64_t);
    int64_t* nk = keel_rt_audit_calloc(word_bytes);
    int64_t* nv = nk ? keel_rt_audit_calloc(word_bytes) : NULL;
    uint8_t* ns = nv ? keel_rt_audit_calloc(new_cap) : NULL;
    if (!ns) {
        keel_rt_audit_free(nk, word_bytes);
        keel_rt_audit_free(nv, word_bytes);
        return false;
    }
    size_t mask = new_cap - 1;
    for (size_t i = 0; i < m->cap; ++i) {
        if (m->states[i] == 1) {
            size_t idx = (size_t)(keel_hash_i64(m->keys[i], m->seed) & mask);
            while (ns[idx] == 1) idx = (idx + 1) & mask;
            nk[idx] = m->keys[i];
            nv[idx] = m->vals[i];
            ns[idx] = 1;
        }
    }
    if (!m->cap) keel_rt_audit_change_handles(1);
    keel_rt_audit_free(m->keys, m->cap * sizeof(*m->keys));
    keel_rt_audit_free(m->vals, m->cap * sizeof(*m->vals));
    keel_rt_audit_free(m->states, m->cap * sizeof(*m->states));
    m->keys = nk; m->vals = nv; m->states = ns; m->cap = new_cap;
    return true;
}

/* An unsuccessful lookup returns the preferred insertion slot. Probing
 * must terminate even if churn has left every empty bucket a tombstone. */
static size_t map_i64_find(const keel_map_i64_t* m, int64_t key, bool* found) {
    *found = false;
    if (!m->cap) return SIZE_MAX;
    size_t mask = m->cap - 1;
    size_t idx = (size_t)(keel_hash_i64(key, m->seed) & mask);
    size_t tombstone = SIZE_MAX;
    for (size_t probe = 0; probe < m->cap; ++probe) {
        if (!m->states[idx]) return tombstone == SIZE_MAX ? idx : tombstone;
        if (m->states[idx] == 1 && m->keys[idx] == key) {
            *found = true;
            return idx;
        }
        if (m->states[idx] == 2 && tombstone == SIZE_MAX) tombstone = idx;
        idx = (idx + 1) & mask;
    }
    return tombstone;
}

bool keel_map_i64_put(keel_map_i64_t* m, int64_t key, int64_t val) {
    if (!keel_collection_check_unpinned(m->iter_pin)) return false;
    bool found;
    size_t idx = map_i64_find(m, key, &found);
    if (found) {
        m->vals[idx] = val;
        return true;
    }

    size_t threshold = m->cap / 10 * 7 + (m->cap % 10 * 7 + 9) / 10;
    if (!m->cap || m->len + 1 >= threshold) {
        if (m->cap > SIZE_MAX / sizeof(*m->keys) / 2) return false;
        size_t next = m->cap ? m->cap * 2 : 16;
        if (!keel_map_i64_rehash(m, next)) return false;
        idx = map_i64_find(m, key, &found);
    }
    m->keys[idx] = key;
    m->vals[idx] = val;
    m->states[idx] = 1;
    ++m->len;
    ++m->version;
    return true;
}

bool keel_map_i64_get(const keel_map_i64_t* m, int64_t key, int64_t* out) {
    bool found;
    size_t idx = map_i64_find(m, key, &found);
    if (found && out) *out = m->vals[idx];
    return found;
}

bool keel_map_i64_remove(keel_map_i64_t* m, int64_t key) {
    if (!keel_collection_check_unpinned(m->iter_pin)) return false;
    bool found;
    size_t idx = map_i64_find(m, key, &found);
    if (!found) return false;
    m->states[idx] = 2;
    --m->len;
    ++m->version;
    return true;
}

void keel_map_i64_iter_begin(keel_map_i64_t* m) { keel_collection_begin_pin(&m->iter_pin); }
void keel_map_i64_iter_end(keel_map_i64_t* m) { keel_collection_end_pin(&m->iter_pin); }
void keel_map_i64_check_version(const keel_map_i64_t* m, uint32_t expected) {
    keel_collection_check_version(m->version, expected);
}

void keel_set_i64_init(keel_set_i64_t* s, uint64_t rng_seed) { keel_map_i64_init(&s->inner, rng_seed); }
void keel_set_i64_free(keel_set_i64_t* s) { keel_map_i64_free(&s->inner); }
bool keel_set_i64_insert(keel_set_i64_t* s, int64_t key) { return keel_map_i64_put(&s->inner, key, 1); }
bool keel_set_i64_contains(const keel_set_i64_t* s, int64_t key) { return keel_map_i64_get(&s->inner, key, NULL); }

void keel_fixed_vec_i64_init(keel_fixed_vec_i64_t* v, size_t cap) {
    v->len = 0;
    v->cap = cap <= KEEL_FIXED_VEC_MAX ? cap : KEEL_FIXED_VEC_MAX;
}

bool keel_fixed_vec_i64_try_push(keel_fixed_vec_i64_t* v, int64_t val) {
    if (v->len >= v->cap) return false;
    v->data[v->len++] = val;
    return true;
}

bool keel_fixed_vec_i64_pop(keel_fixed_vec_i64_t* v, int64_t* out) {
    if (v->len == 0) return false;
    int64_t val = v->data[--v->len];
    if (out) *out = val;
    return true;
}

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

int64_t keel_buf_clear(int64_t h) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(uintptr_t)h;
    if (!b) return -1;
    b->len = 0;
    if (b->data) b->data[0] = '\0';
    return 0;
}
