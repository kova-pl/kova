#include "keel/runtime/rt_mem.h"
#include "keel/runtime/rt_types.h"
#include "keel/runtime/rt_internal.h"

#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>

_Static_assert(sizeof(keel_str_t) == 24, "keel_str_t must be exactly 24 bytes");

typedef struct {
    _Atomic uint64_t refcount;
    size_t len;
    uint8_t bytes[];
} keel_arc_buf_t;

bool keel_utf8_validate(const uint8_t* s, size_t len) {
    size_t i = 0;
    while (i < len) {
        uint8_t c = s[i];
        if (c <= 0x7F) {
            i += 1;
        } else if ((c & 0xE0) == 0xC0) {
            if (i + 1 >= len || (s[i + 1] & 0xC0) != 0x80 || c < 0xC2) return false;
            i += 2;
        } else if ((c & 0xF0) == 0xE0) {
            if (i + 2 >= len || (s[i + 1] & 0xC0) != 0x80 || (s[i + 2] & 0xC0) != 0x80) return false;
            i += 3;
        } else if ((c & 0xF8) == 0xF0) {
            if (i + 3 >= len || c > 0xF4 || (s[i + 1] & 0xC0) != 0x80 ||
                (s[i + 2] & 0xC0) != 0x80 || (s[i + 3] & 0xC0) != 0x80) return false;
            i += 4;
        } else {
            return false;
        }
    }
    return true;
}

static bool is_utf8_boundary(const uint8_t* data, size_t len, size_t idx) {
    if (idx == 0 || idx == len) return true;
    if (idx > len) return false;
    return (data[idx] & 0xC0) != 0x80;
}

keel_str_t keel_str_from_utf8(const uint8_t* data, size_t len, bool* ok) {
    keel_str_t out;
    memset(&out, 0, sizeof(out));
    if (!keel_utf8_validate(data, len)) {
        if (ok) *ok = false;
        return out;
    }
    if (ok) *ok = true;
    if (len <= 22) {
        if (len > 0) memcpy(out.u.sso.buf, data, len);
        out.u.sso.meta = (uint8_t)len;
        return out;
    }
    keel_arc_buf_t* arc = (keel_arc_buf_t*)malloc(sizeof(keel_arc_buf_t) + len + 1);
    if (!arc) { if (ok) *ok = false; return out; }
    atomic_init(&arc->refcount, 1);
    arc->len = len;
    memcpy(arc->bytes, data, len);
    arc->bytes[len] = '\0';
    out.u.arc.ptr = arc->bytes;
    out.u.arc.arc_owner = arc;
    out.u.arc.len = (uint32_t)len;
    out.u.arc.meta = 0x80;
    return out;
}

keel_str_t keel_str_retain(keel_str_t s) {
    if (s.u.sso.meta & 0x80) {
        keel_arc_buf_t* arc = (keel_arc_buf_t*)s.u.arc.arc_owner;
        if (arc) atomic_fetch_add_explicit(&arc->refcount, 1, memory_order_relaxed);
    }
    return s;
}

void keel_str_release(keel_str_t s) {
    if (s.u.sso.meta & 0x80) {
        keel_arc_buf_t* arc = (keel_arc_buf_t*)s.u.arc.arc_owner;
        if (arc && atomic_fetch_sub_explicit(&arc->refcount, 1, memory_order_acq_rel) == 1) {
            free(arc);
        }
    }
}

size_t keel_str_len(keel_str_t s) {
    return (s.u.sso.meta & 0x80) ? (size_t)s.u.arc.len : (size_t)(s.u.sso.meta & 0x7F);
}

const uint8_t* keel_str_data(const keel_str_t* s) {
    return (s->u.sso.meta & 0x80) ? s->u.arc.ptr : s->u.sso.buf;
}

keel_str_t keel_str_slice(keel_str_t s, size_t start, size_t end, bool* ok) {
    size_t len = keel_str_len(s);
    const uint8_t* ptr = keel_str_data(&s);
    if (start > end || end > len || !is_utf8_boundary(ptr, len, start) || !is_utf8_boundary(ptr, len, end)) {
        if (ok) *ok = false;
        keel_str_t empty;
        memset(&empty, 0, sizeof(empty));
        return empty;
    }
    if (ok) *ok = true;
    size_t sub_len = end - start;
    if (!(s.u.sso.meta & 0x80) || sub_len <= 22) {
        return keel_str_from_utf8(ptr + start, sub_len, ok);
    }
    // O(1) zero-copy ARC slice
    keel_str_t out = keel_str_retain(s);
    out.u.arc.ptr = ptr + start;
    out.u.arc.len = (uint32_t)sub_len;
    return out;
}

bool keel_str_eq(keel_str_t a, keel_str_t b) {
    size_t la = keel_str_len(a), lb = keel_str_len(b);
    if (la != lb) return false;
    return la == 0 || memcmp(keel_str_data(&a), keel_str_data(&b), la) == 0;
}

void keel_vec_i64_init(keel_vec_i64_t* v) { memset(v, 0, sizeof(*v)); }
void keel_vec_i64_free(keel_vec_i64_t* v) { free(v->data); memset(v, 0, sizeof(*v)); }

bool keel_vec_i64_try_reserve(keel_vec_i64_t* v, size_t extra) {
    if (v->iter_borrows > 0) return false;
    size_t need = v->len + extra;
    if (need <= v->cap) return true;
    size_t new_cap = v->cap ? v->cap * 2 : 8;
    while (new_cap < need) new_cap *= 2;
    int64_t* next = (int64_t*)realloc(v->data, new_cap * sizeof(int64_t));
    if (!next) return false;
    v->data = next;
    v->cap = new_cap;
    return true;
}

bool keel_vec_i64_push(keel_vec_i64_t* v, int64_t val) {
    if (v->iter_borrows > 0) return false;  // Prevent mutation during active iteration!
    if (!keel_vec_i64_try_reserve(v, 1)) return false;
    v->data[v->len++] = val;
    return true;
}

void keel_vec_i64_iter_begin(keel_vec_i64_t* v) { ++v->iter_borrows; }
void keel_vec_i64_iter_end(keel_vec_i64_t* v) { if (v->iter_borrows > 0) --v->iter_borrows; }

#if defined(_MSC_VER) && !defined(__clang__)
#define KEEL_THREAD_LOCAL __declspec(thread)
#else
#define KEEL_THREAD_LOCAL _Thread_local
#endif

#define KEEL_COPY_MAX_VISITED 256
static KEEL_THREAD_LOCAL const void* g_copy_visited[KEEL_COPY_MAX_VISITED];
static KEEL_THREAD_LOCAL size_t g_copy_depth = 0;

bool keel_copy_visit_enter(const void* ptr) {
    for (size_t i = 0; i < g_copy_depth; ++i) {
        if (g_copy_visited[i] == ptr) return false;  // Cycle detected!
    }
    if (g_copy_depth >= KEEL_COPY_MAX_VISITED) return false;
    g_copy_visited[g_copy_depth++] = ptr;
    return true;
}

void keel_copy_visit_leave(const void* ptr) {
    if (g_copy_depth > 0 && g_copy_visited[g_copy_depth - 1] == ptr) {
        --g_copy_depth;
    }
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
    free(m->keys);
    free(m->vals);
    free(m->states);
    memset(m, 0, sizeof(*m));
}

static bool keel_map_i64_rehash(keel_map_i64_t* m, size_t new_cap) {
    int64_t* nk = (int64_t*)calloc(new_cap, sizeof(int64_t));
    int64_t* nv = (int64_t*)calloc(new_cap, sizeof(int64_t));
    uint8_t* ns = (uint8_t*)calloc(new_cap, sizeof(uint8_t));
    if (!nk || !nv || !ns) { free(nk); free(nv); free(ns); return false; }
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
    free(m->keys); free(m->vals); free(m->states);
    m->keys = nk; m->vals = nv; m->states = ns; m->cap = new_cap;
    return true;
}

bool keel_map_i64_put(keel_map_i64_t* m, int64_t key, int64_t val) {
    if (m->iter_borrows > 0) return false;
    if (m->cap == 0 || (m->len + 1) * 10 >= m->cap * 7) {
        size_t next = m->cap == 0 ? 16 : m->cap * 2;
        if (!keel_map_i64_rehash(m, next)) return false;
    }
    size_t mask = m->cap - 1;
    size_t idx = (size_t)(keel_hash_i64(key, m->seed) & mask);
    size_t first_tomb = (size_t)-1;
    for (;;) {
        if (m->states[idx] == 0) {
            size_t dst = (first_tomb != (size_t)-1) ? first_tomb : idx;
            m->keys[dst] = key;
            m->vals[dst] = val;
            m->states[dst] = 1;
            m->len++;
            return true;
        }
        if (m->states[idx] == 1 && m->keys[idx] == key) {
            m->vals[idx] = val;
            return true;
        }
        if (m->states[idx] == 2 && first_tomb == (size_t)-1) first_tomb = idx;
        idx = (idx + 1) & mask;
    }
}

bool keel_map_i64_get(const keel_map_i64_t* m, int64_t key, int64_t* out) {
    if (m->cap == 0) return false;
    size_t mask = m->cap - 1;
    size_t idx = (size_t)(keel_hash_i64(key, m->seed) & mask);
    for (size_t probe = 0; probe < m->cap; ++probe) {
        if (m->states[idx] == 0) return false;
        if (m->states[idx] == 1 && m->keys[idx] == key) {
            if (out) *out = m->vals[idx];
            return true;
        }
        idx = (idx + 1) & mask;
    }
    return false;
}

bool keel_map_i64_remove(keel_map_i64_t* m, int64_t key) {
    if (m->iter_borrows > 0 || m->cap == 0) return false;
    size_t mask = m->cap - 1;
    size_t idx = (size_t)(keel_hash_i64(key, m->seed) & mask);
    for (size_t probe = 0; probe < m->cap; ++probe) {
        if (m->states[idx] == 0) return false;
        if (m->states[idx] == 1 && m->keys[idx] == key) {
            m->states[idx] = 2;
            m->len--;
            return true;
        }
        idx = (idx + 1) & mask;
    }
    return false;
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

/* Minimal byte/string/buffer primitives for pure-Keel std.json / std.net / std.sql */
int64_t keel_str_byte_len(const char* s) {
    return s ? (int64_t)strlen(s) : 0;
}

int64_t keel_str_byte_at(const char* s, int64_t idx) {
    if (!s || idx < 0) return -1;
    size_t n = strlen(s);
    if ((size_t)idx >= n) return -1;
    return (int64_t)(uint8_t)s[idx];
}

int64_t keel_str_byte_at_known(const char* s, int64_t len, int64_t idx) {
    if (!s || len < 0 || idx < 0 || idx >= len) return -1;
    return (int64_t)(uint8_t)s[idx];
}

const char* keel_str_slice_cstr(const char* s, int64_t start, int64_t end) {
    if (!s || start < 0 || end < start) return "";
    size_t n = strlen(s);
    if ((size_t)start > n) start = (int64_t)n;
    if ((size_t)end > n) end = (int64_t)n;
    size_t len = (size_t)(end - start);
    char* out = keel_rt_alloc_cstr(len);
    if (!out) return "";
    if (len > 0) memcpy(out, s + start, len);
    out[len] = '\0';
    return out;
}

int64_t keel_str_eq_cstr(const char* a, const char* b) {
    if (!a || !b) return (a == b) ? 1 : 0;
    return strcmp(a, b) == 0 ? 1 : 0;
}

typedef struct {
    char* data;
    size_t len;
    size_t cap;
    void* arena;
} keel_c_strbuf_t;

extern void keel_trap(const char* msg);

int64_t keel_buf_new(void) {
    void* arena = keel_mem_has_scoped_arena() ? keel_mem_current() : NULL;
    keel_c_strbuf_t* b;
    if (arena) {
        const size_t cap = 512;
        b = keel_mem_scoped_alloc(arena, sizeof(*b) + cap, 16);
        if (!b) {
            keel_trap("out of memory creating scoped string buffer");
            return 0;
        }
        *b = (keel_c_strbuf_t){.data = (char*)(b + 1), .cap = cap, .arena = arena};
    } else {
        b = calloc(1, sizeof(*b));
        if (!b) return 0;
        b->cap = 64;
        b->data = malloc(b->cap);
        if (!b->data) { free(b); return 0; }
    }
    b->data[0] = '\0';
    return (int64_t)(intptr_t)b;
}

static bool keel_buf_ensure(keel_c_strbuf_t* b, size_t extra) {
    if (extra < b->cap - b->len) return true;
    if (extra >= SIZE_MAX - b->len) return false;
    size_t need = b->len + extra + 1;
    size_t cap = b->cap;
    while (cap < need) cap = cap > SIZE_MAX / 2 ? need : cap * 2;
    char* data;
    if (b->arena) {
        data = keel_mem_scoped_alloc(b->arena, cap, 16);
        if (!data) return false;
        memcpy(data, b->data, b->len + 1);
    } else {
        data = realloc(b->data, cap);
        if (!data) return false;
    }
    b->data = data;
    b->cap = cap;
    return true;
}

void keel_buf_push_byte(int64_t h, int64_t ch) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    if (!b) return;
    if (!keel_buf_ensure(b, 1)) {
        keel_trap("out of memory growing string buffer");
        return;
    }
    b->data[b->len++] = (char)(ch & 0xFF);
    b->data[b->len] = '\0';
}

static void keel_buf_append(keel_c_strbuf_t* b, const char* s, size_t n) {
    if (n >= b->cap - b->len) {
        uintptr_t offset = (uintptr_t)s - (uintptr_t)b->data;
        if (!keel_buf_ensure(b, n)) {
            keel_trap("out of memory growing string buffer");
            return;
        }
        if (offset < b->len) s = b->data + offset;
    }
    memcpy(b->data + b->len, s, n);
    b->len += n;
    b->data[b->len] = '\0';
}

void keel_buf_push_str(int64_t h, const char* s) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    if (b && s) keel_buf_append(b, s, strlen(s));
}

void keel_buf_push_i64(int64_t h, int64_t v) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    if (!b) return;
    char digits[20];
    char* end = digits + sizeof(digits);
    char* start = end;
    uint64_t magnitude = v < 0 ? 0 - (uint64_t)v : (uint64_t)v;
    do {
        *--start = (char)('0' + magnitude % 10);
        magnitude /= 10;
    } while (magnitude);
    if (v < 0) *--start = '-';
    keel_buf_append(b, start, (size_t)(end - start));
}

const char* keel_buf_as_str(int64_t h) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    return (b && b->data) ? b->data : "";
}

const char* keel_buf_take_str(int64_t h) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    if (!b || !b->data) return "";
    char* out = keel_rt_alloc_cstr(b->len);
    if (!out) return "";
    memcpy(out, b->data, b->len);
    out[b->len] = '\0';
    return out;
}

void keel_buf_free(int64_t h) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    if (!b || b->arena) return;
    free(b->data);
    free(b);
}

// ── Bootstrap-friendly handle-based Vec<i64> / Vec<str> & i64-returning buf ops ──

typedef struct {
    int64_t* data;
    size_t len;
    size_t cap;
} keel_c_ivec_t;

typedef struct {
    char** data;
    size_t len;
    size_t cap;
} keel_c_svec_t;

int64_t keel_ivec_new(void) {
    keel_c_ivec_t* v = (keel_c_ivec_t*)calloc(1, sizeof(keel_c_ivec_t));
    return (int64_t)(uintptr_t)v;
}

int64_t keel_ivec_push(int64_t h, int64_t val) {
    keel_c_ivec_t* v = (keel_c_ivec_t*)(uintptr_t)h;
    if (!v) return -1;
    if (v->len == v->cap) {
        size_t nc = v->cap ? v->cap * 2 : 64;
        int64_t* nd = (int64_t*)realloc(v->data, nc * sizeof(int64_t));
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
    keel_c_svec_t* v = (keel_c_svec_t*)calloc(1, sizeof(keel_c_svec_t));
    return (int64_t)(uintptr_t)v;
}

int64_t keel_svec_push(int64_t h, const char* s) {
    keel_c_svec_t* v = (keel_c_svec_t*)(uintptr_t)h;
    if (!v) return -1;
    if (v->len == v->cap) {
        size_t nc = v->cap ? v->cap * 2 : 64;
        char** nd = (char**)realloc(v->data, nc * sizeof(char*));
        if (!nd) return -1;
        v->data = nd;
        v->cap = nc;
    }
    size_t n = s ? strlen(s) : 0;
    char* copy = (char*)malloc(n + 1);
    if (!copy) return -1;
    if (n) memcpy(copy, s, n);
    copy[n] = '\0';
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
    free(v->data[idx]);
    size_t n = s ? strlen(s) : 0;
    char* copy = (char*)malloc(n + 1);
    if (!copy) return -1;
    if (n) memcpy(copy, s, n);
    copy[n] = '\0';
    v->data[idx] = copy;
    return 0;
}

int64_t keel_svec_len(int64_t h) {
    keel_c_svec_t* v = (keel_c_svec_t*)(uintptr_t)h;
    return v ? (int64_t)v->len : 0;
}

int64_t keel_buf_push_byte_r(int64_t h, int64_t ch) {
    keel_buf_push_byte(h, ch);
    return 0;
}

int64_t keel_buf_push_str_r(int64_t h, const char* s) {
    keel_buf_push_str(h, s);
    return 0;
}

int64_t keel_buf_push_i64_r(int64_t h, int64_t v) {
    keel_buf_push_i64(h, v);
    return 0;
}

int64_t keel_buf_clear(int64_t h) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(uintptr_t)h;
    if (!b) return -1;
    b->len = 0;
    if (b->data) b->data[0] = '\0';
    return 0;
}
