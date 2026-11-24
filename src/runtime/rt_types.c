#include "keel/runtime/rt_types.h"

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
        if (arc) atomic_fetch_add(&arc->refcount, 1);
    }
    return s;
}

void keel_str_release(keel_str_t s) {
    if (s.u.sso.meta & 0x80) {
        keel_arc_buf_t* arc = (keel_arc_buf_t*)s.u.arc.arc_owner;
        if (arc && atomic_fetch_sub(&arc->refcount, 1) == 1) {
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

#define KEEL_COPY_MAX_VISITED 256
static _Thread_local const void* g_copy_visited[KEEL_COPY_MAX_VISITED];
static _Thread_local size_t g_copy_depth = 0;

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
