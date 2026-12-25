/* Bootstrap-only text, string buffer, and JSON string shims for kova-seed and
 * kova-bootstrap prior to building libkova_rt_core.a. Stripped from final
 * compiler and runtime links by scripts/gen_backend_rsp.py. */
#include "kova/runtime/rt_types.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_audit_internal.h"
#include <stdlib.h>
#include <string.h>

enum { SEED_STR_UNTERM = 0x01, SEED_BUF_INIT_CAP = 64 };
typedef struct { char* data; size_t len, cap; void* arena; bool transferable; } seed_buf_t;
typedef struct { seed_buf_t buf; keel_str_t result; char inline_buf[KEEL_STR_INLINE_CAP + 1]; } seed_sink_t;

static _Atomic(keel_chunk_mgr_t*) seed_text_arena;
static keel_chunk_mgr_t* seed_root_arena(void) {
    keel_chunk_mgr_t* a = atomic_load_explicit(&seed_text_arena, memory_order_acquire);
    if (a) return a;
    keel_chunk_mgr_t* c = keel_chunk_mgr_create(INT64_MAX);
    if (!c) return NULL;
    if (atomic_compare_exchange_strong_explicit(&seed_text_arena, &a, c, memory_order_acq_rel, memory_order_acquire)) return c;
    keel_chunk_mgr_dispose(c);
    return a;
}

static bool s_inline(const keel_str_t* s) { return (s->u.sso.meta & KEEL_STR_TAG_MASK) == KEEL_STR_TAG_SSO; }
static size_t s_len(const keel_str_t* s) { return s_inline(s) ? s->u.sso.meta : s->u.view.len; }
static const uint8_t* s_ptr(const keel_str_t* s) { return s_inline(s) ? s->u.sso.buf : s->u.view.ptr; }
static keel_str_t s_view(const uint8_t* p, uint32_t n, keel_chunk_mgr_t* o, uint8_t t) {
    return (keel_str_t){.u.view = {.ptr = p, .owner_island = o, .len = n, .meta = t}};
}
static keel_str_t s_sso(const uint8_t* p, size_t n) {
    keel_str_t o = {0};
    if (n) memcpy(o.u.sso.buf, p, n);
    o.u.sso.meta = (uint8_t)n;
    return o;
}
static uint8_t* s_alloc(size_t n, keel_chunk_mgr_t** a) {
    if (n == SIZE_MAX || n > UINT32_MAX) return NULL;
    if (!*a) *a = seed_root_arena();
    return *a ? keel_mem_scoped_alloc(*a, n + 1, 16) : NULL;
}
static keel_str_t s_copy(const uint8_t* d, size_t n, keel_chunk_mgr_t* a, bool* ok, bool req) {
    if (ok) *ok = false;
    if (n == SIZE_MAX || n > UINT32_MAX || (!d && n)) return (keel_str_t){0};
    if (!n || (!req && n <= KEEL_STR_INLINE_CAP)) { if (ok) *ok = true; return s_sso(d, n); }
    uint8_t* c = s_alloc(n, &a);
    if (!c) return (keel_str_t){0};
    memcpy(c, d, n); c[n] = 0;
    if (ok) *ok = true;
    return s_view(c, (uint32_t)n, a, KEEL_STR_TAG_ISLAND);
}

bool keel_utf8_validate(const uint8_t* s, size_t len) {
    if (!s && len) return false;
    for (size_t i = 0; i < len;) {
        uint8_t b = s[i++];
        if (b < 0x80) continue;
        if (b < 0xC2 || b > 0xF4) return false;
        size_t w = b < 0xE0 ? 1 : (b < 0xF0 ? 2 : 3);
        if (len - i < w) return false;
        uint8_t f = s[i];
        if ((b == 0xE0 && f < 0xA0) || (b == 0xED && f >= 0xA0) || (b == 0xF0 && f < 0x90) || (b == 0xF4 && f >= 0x90)) return false;
        for (size_t e = i + w; i < e; ++i) if ((s[i] & 0xC0) != 0x80) return false;
    }
    return true;
}

int64_t keel_str_address(const char* s) { return (int64_t)(uintptr_t)s; }
size_t keel_str_len(keel_str_t s) { return s_len(&s); }
const uint8_t* keel_str_data(const keel_str_t* s) { return s_ptr(s); }
void keel_copy_bytes(void* dst, const void* src, size_t n) { if (n) memcpy(dst, src, n); }
bool keel_str_value_eq(const keel_str_t* a, const keel_str_t* b) {
    size_t n = s_len(a);
    return n == s_len(b) && (!n || memcmp(s_ptr(a), s_ptr(b), n) == 0);
}
bool keel_str_value_try_copy(keel_str_t* out, const uint8_t* d, size_t n, uint32_t req) {
    bool ok; *out = s_copy(d, n, keel_mem_scoped_arena(), &ok, req != 0); return ok;
}
keel_str_snapshot_t keel_str_copy_snapshot(const uint8_t* d, size_t n, int64_t oom) {
    keel_str_snapshot_t r; r.status = keel_str_value_try_copy(&r.text, d, n, 0) ? 0 : oom; return r;
}
void keel_str_value_copy(keel_str_t* out, const uint8_t* d, size_t n, uint32_t req) {
    if (!keel_str_value_try_copy(out, d, n, req)) keel_trap("string allocation failed");
}
void keel_str_value_concat(keel_str_t* out, const keel_str_t* a, const keel_str_t* b) {
    size_t la = s_len(a), lb = s_len(b);
    if (la > UINT32_MAX - lb) keel_trap("string length overflow");
    size_t n = la + lb;
    if (n <= KEEL_STR_INLINE_CAP) {
        keel_str_t v = {0};
        if (la) memcpy(v.u.sso.buf, s_ptr(a), la);
        if (lb) memcpy(v.u.sso.buf + la, s_ptr(b), lb);
        v.u.sso.meta = (uint8_t)n; *out = v; return;
    }
    keel_chunk_mgr_t* ar = keel_mem_scoped_arena();
    uint8_t* d = s_alloc(n, &ar);
    if (!d) keel_trap("string concatenation allocation failed");
    if (la) memcpy(d, s_ptr(a), la);
    if (lb) memcpy(d + la, s_ptr(b), lb);
    d[n] = 0; *out = s_view(d, (uint32_t)n, ar, KEEL_STR_TAG_ISLAND);
}
void keel_str_value_evacuate(keel_str_t* out, const keel_str_t* s) {
    if ((s->u.sso.meta & KEEL_STR_TAG_MASK) != KEEL_STR_TAG_ISLAND) { *out = *s; return; }
    bool ok; *out = s_copy(s->u.view.ptr, s->u.view.len, keel_mem_scoped_arena(), &ok, false);
    if (!ok) keel_trap("string evacuation allocation failed");
}
int64_t keel_str_value_byte_len(const keel_str_t* s) { return (int64_t)s_len(s); }
int64_t keel_str_byte_at_known(const char* s, int64_t len, int64_t idx) {
    return (!s || idx < 0 || idx >= len || (uint64_t)len > SIZE_MAX) ? -1 : (int64_t)(uint8_t)s[idx];
}
int64_t keel_str_value_byte_at(const keel_str_t* s, int64_t idx) {
    return keel_str_byte_at_known((const char*)s_ptr(s), (int64_t)s_len(s), idx);
}
void keel_str_value_slice_bytes(keel_str_t* out, const keel_str_t* s, int64_t st, int64_t en) {
    size_t n = s_len(s);
    if (st < 0 || en <= st || (uint64_t)st >= n) { *out = (keel_str_t){0}; return; }
    if ((uint64_t)en > n) en = (int64_t)n;
    keel_str_value_copy(out, s_ptr(s) + (size_t)st, (size_t)(en - st), 0);
}
void keel_str_value_borrow_cstr(keel_str_t* out, const char* s) {
    size_t n = s ? strlen(s) : 0;
    if (n > UINT32_MAX) keel_trap("foreign string length overflow");
    *out = s_view((const uint8_t*)s, (uint32_t)n, NULL, KEEL_STR_TAG_ISLAND);
}
static const char* s_mat(const uint8_t* p, size_t n) {
    if (!n) return "";
    keel_chunk_mgr_t* ar = keel_mem_scoped_arena();
    uint8_t* d = s_alloc(n, &ar);
    if (!d) keel_trap("string cstr allocation failed");
    memcpy(d, p, n); d[n] = 0; return (const char*)d;
}
const char* keel_str_value_cstr(const keel_str_t* s, char sc[24]) {
    if (s_inline(s)) { size_t n = s->u.sso.meta; if (n) memcpy(sc, s->u.sso.buf, n); sc[n] = 0; return sc; }
    return (s->u.view.meta & SEED_STR_UNTERM) == 0 ? (const char*)s->u.view.ptr : s_mat(s->u.view.ptr, s->u.view.len);
}
const char* keel_str_value_address(const keel_str_t* s) {
    return (!s_inline(s) && (s->u.view.meta & SEED_STR_UNTERM) == 0) ? (const char*)s->u.view.ptr : s_mat(s_ptr(s), s_len(s));
}
const char* keel_str_concat(const char* a, const char* b) {
    size_t la = a && *a ? strlen(a) : 0, lb = b && *b ? strlen(b) : 0;
    char* o = keel_rt_alloc_cstr(la + lb);
    if (!o) keel_trap("out of memory concatenating string");
    if (la) memcpy(o, a, la);
    if (lb) memcpy(o + la, b, lb);
    o[la + lb] = 0; return o;
}
int64_t keel_str_byte_len(const char* s) { return s ? (int64_t)strlen(s) : 0; }
int64_t keel_str_byte_at(const char* s, int64_t i) {
    return (!s || i < 0 || (uint64_t)i >= SIZE_MAX || memchr(s, 0, (size_t)i + 1)) ? -1 : (int64_t)(uint8_t)s[i];
}
const char* keel_str_slice_cstr(const char* s, int64_t st, int64_t en) {
    if (!s || st < 0 || en < st) return "";
    size_t n = strlen(s); if ((size_t)st > n) st = (int64_t)n; if ((size_t)en > n) en = (int64_t)n;
    size_t l = (size_t)(en - st); char* o = keel_rt_alloc_cstr(l);
    if (!o) return "";
    if (l) memcpy(o, s + st, l);
    o[l] = 0; return o;
}
int64_t keel_str_eq_cstr(const char* a, const char* b) { return (!a || !b) ? (a == b) : (strcmp(a, b) == 0); }

static int64_t b_create(size_t pref) {
    void* ar = keel_mem_has_scoped_arena() ? keel_mem_current() : NULL;
    size_t hs = pref + sizeof(seed_buf_t);
    seed_buf_t* b;
    if (ar) {
        char* st = keel_mem_scoped_alloc(ar, hs + SEED_BUF_INIT_CAP, 16);
        if (!st) keel_trap("out of memory creating scoped string buffer");
        b = (seed_buf_t*)(st + pref);
        *b = (seed_buf_t){.data = (char*)(b + 1), .cap = SEED_BUF_INIT_CAP, .arena = ar};
    } else {
        char* st = keel_rt_audit_calloc(hs);
        if (!st) return 0;
        b = (seed_buf_t*)(st + pref);
        b->cap = SEED_BUF_INIT_CAP; b->data = keel_rt_audit_malloc(b->cap);
        if (!b->data) { keel_rt_audit_free(st, hs); return 0; }
        keel_rt_audit_change_handles(1);
    }
    b->data[0] = 0; return (int64_t)(uintptr_t)b;
}
int64_t keel_buf_new(void) { return b_create(0); }
int64_t keel_buf_new_with_prefix(int64_t p) {
    return (p < 0 || p % _Alignof(keel_str_t) || (uint64_t)p > SIZE_MAX - sizeof(seed_buf_t) - SEED_BUF_INIT_CAP) ? 0 : b_create((size_t)p);
}
static bool b_ensure(seed_buf_t* b, size_t ex) {
    if (ex < b->cap - b->len) return true;
    if (b->transferable) return ex <= UINT32_MAX - b->len && keel_buf_text_reserve((int64_t)(uintptr_t)b, (int64_t)(b->len + ex)) != 0;
    size_t need = b->len + ex + 1, cap = b->cap;
    while (cap < need) cap = cap > SIZE_MAX / 2 ? need : cap * 2;
    char* d = b->arena ? keel_mem_scoped_alloc(b->arena, cap, 16) : keel_rt_audit_realloc(b->data, b->cap, cap);
    if (!d) return false;
    if (b->arena) memcpy(d, b->data, b->len + 1);
    b->data = d; b->cap = cap; return true;
}
static int64_t b_app(seed_buf_t* b, const char* s, size_t n) {
    if (n >= b->cap - b->len) {
        uintptr_t off = (uintptr_t)s - (uintptr_t)b->data;
        if (!b_ensure(b, n)) return -1;
        if (off < b->len) s = b->data + off;
    }
    memcpy(b->data + b->len, s, n); b->len += n; b->data[b->len] = 0; return 0;
}
void keel_buf_push_span(int64_t h, const uint8_t* s, size_t n) { seed_buf_t* b = (seed_buf_t*)(intptr_t)h; if (b && n) (void)b_app(b, (const char*)s, n); }
size_t keel_buf_byte_len(int64_t h) { seed_buf_t* b = (seed_buf_t*)(intptr_t)h; return b ? b->len : 0; }
void keel_buf_push_text_slice(int64_t h, const char* t, int64_t st, int64_t en) { if (st >= 0 && en > st) keel_buf_push_span(h, (const uint8_t*)t + (size_t)st, (size_t)(en - st)); }
int64_t keel_buf_data_address(int64_t h) { seed_buf_t* b = (seed_buf_t*)(intptr_t)h; return b ? (int64_t)(uintptr_t)b->data : 0; }
int64_t keel_buf_capacity(int64_t h) { seed_buf_t* b = (seed_buf_t*)(intptr_t)h; return b && b->cap ? (int64_t)(b->cap - 1) : 0; }
void keel_buf_reset(int64_t h) { seed_buf_t* b = (seed_buf_t*)(intptr_t)h; if (b) { b->len = 0; b->data[0] = 0; } }
int64_t keel_buf_text_reserve(int64_t h, int64_t total) {
    if (total < 0 || (uint64_t)total > UINT32_MAX || (uint64_t)total >= SIZE_MAX) return 0;
    seed_sink_t* sk = (seed_sink_t*)(uintptr_t)h;
    if (!sk) {
        sk = keel_rt_audit_calloc(sizeof(*sk)); if (!sk) return 0;
        sk->buf = (seed_buf_t){.data = sk->inline_buf, .cap = sizeof(sk->inline_buf), .transferable = true};
        keel_rt_audit_change_handles(1);
    }
    seed_buf_t* b = &sk->buf;
    if ((size_t)total >= b->cap) {
        size_t cap = (size_t)total + 1; if (b->cap <= UINT32_MAX / 2 && cap < b->cap * 2) cap = b->cap * 2;
        bool sm = b->data == sk->inline_buf;
        char* d = sm ? keel_rt_audit_malloc(cap) : keel_rt_audit_realloc(b->data, b->cap, cap);
        if (!d) { if (!h) keel_buf_free((int64_t)(uintptr_t)b); return 0; }
        if (sm) memcpy(d, sk->inline_buf, b->len + 1);
        b->data = d; b->cap = cap;
    }
    return (int64_t)(uintptr_t)b;
}
int64_t keel_buf_take_text_value(int64_t h) {
    seed_buf_t* b = (seed_buf_t*)(intptr_t)h; if (!b) return 0;
    if (b->transferable) {
        seed_sink_t* sk = (seed_sink_t*)b;
        keel_str_value_copy(&sk->result, (const uint8_t*)b->data, b->len, 0);
        keel_buf_reset(h); return (int64_t)(uintptr_t)&sk->result;
    }
    keel_str_t t; keel_str_value_copy(&t, (const uint8_t*)b->data, b->len, 0);
    keel_buf_reset(h); char* sl = b->data + _Alignof(keel_str_t); memcpy(sl, &t, sizeof(t));
    return (int64_t)(uintptr_t)sl;
}
const char* keel_buf_as_str(int64_t h) { seed_buf_t* b = (seed_buf_t*)(intptr_t)h; return b && b->data ? b->data : ""; }
const char* keel_buf_take_str(int64_t h) {
    seed_buf_t* b = (seed_buf_t*)(intptr_t)h; if (!b || !b->data) return "";
    char* o = keel_rt_alloc_cstr(b->len); if (!o) return "";
    memcpy(o, b->data, b->len); o[b->len] = 0; return o;
}
void keel_buf_free_with_prefix(int64_t h, int64_t pref) {
    seed_buf_t* b = (seed_buf_t*)(intptr_t)h; if (!b) return;
    if (b->transferable) {
        if (b->data != ((seed_sink_t*)b)->inline_buf) keel_rt_audit_free(b->data, b->cap);
        keel_rt_audit_free(b, sizeof(seed_sink_t)); keel_rt_audit_change_handles(-1); return;
    }
    if (b->arena) return;
    keel_rt_audit_free(b->data, b->cap);
    keel_rt_audit_free((char*)b - (size_t)pref, sizeof(*b) + (size_t)pref);
    keel_rt_audit_change_handles(-1);
}
void keel_buf_free(int64_t h) { keel_buf_free_with_prefix(h, 0); }
int64_t keel_buf_push_byte_r(int64_t h, int64_t ch) { char c = (char)(ch & 0xFF); seed_buf_t* b = (seed_buf_t*)(intptr_t)h; return b ? b_app(b, &c, 1) : 0; }
void keel_buf_push_byte(int64_t h, int64_t ch) { (void)keel_buf_push_byte_r(h, ch); }
int64_t keel_buf_push_str_r(int64_t h, const char* s) { seed_buf_t* b = (seed_buf_t*)(intptr_t)h; return b && s ? b_app(b, s, strlen(s)) : 0; }
void keel_buf_push_str(int64_t h, const char* s) { (void)keel_buf_push_str_r(h, s); }
int64_t keel_buf_push_i64_r(int64_t h, int64_t v) {
    seed_buf_t* b = (seed_buf_t*)(intptr_t)h; if (!b) return 0;
    char d[24], *e = d + sizeof(d), *p = e;
    uint64_t m = v < 0 ? 0 - (uint64_t)v : (uint64_t)v;
    do { *--p = (char)('0' + m % 10); m /= 10; } while (m);
    if (v < 0) *--p = '-';
    return b_app(b, p, (size_t)(e - p));
}
void keel_buf_push_i64(int64_t h, int64_t v) { (void)keel_buf_push_i64_r(h, v); }

static size_t j_plain(const uint8_t* t, size_t n) {
    size_t i = 0; while (i < n && t[i] >= 0x20 && t[i] != '"' && t[i] != '\\') ++i; return i;
}
int64_t keel_json_scan_unescaped(int64_t a, int64_t n) {
    return (n < 0 || (uint64_t)n > SIZE_MAX || (!a && n)) ? -1 : (int64_t)j_plain((const uint8_t*)(intptr_t)a, (size_t)n);
}
int64_t keel_json_scan_string_run(int64_t a, int64_t sz, int64_t pos) {
    if (pos < 0 || sz < 0 || (uint64_t)sz > SIZE_MAX || (!a && sz)) return -2;
    if (pos >= sz) return -1;
    const uint8_t* st = (const uint8_t*)(intptr_t)a + (size_t)pos;
    size_t cnt = (size_t)(sz - pos), l = j_plain(st, cnt);
    if (!keel_utf8_validate(st, l)) return -2;
    if (l == cnt) return -1;
    return st[l] < 0x20 ? -2 : pos + (int64_t)l;
}
void keel_buf_push_json_scanned(int64_t h, int64_t va, bool key, int64_t pref) {
    static const char hx[] = "0123456789ABCDEF";
    const keel_str_t* v = (const keel_str_t*)(intptr_t)va;
    const uint8_t* t = s_ptr(v); size_t n = s_len(v), i = 0;
    keel_buf_push_byte(h, '"');
    while (i < n) {
        size_t r = (i == 0 && pref >= 0 && (uint64_t)pref <= n) ? (size_t)pref : j_plain(t + i, n - i);
        keel_buf_push_span(h, t + i, r); i += r; if (i == n) break;
        uint8_t c = t[i++];
        const char* esc = c == '"' ? "\\\"" : c == '\\' ? "\\\\" : c == '\b' ? "\\b" : c == '\f' ? "\\f" : c == '\n' ? "\\n" : c == '\r' ? "\\r" : c == '\t' ? "\\t" : NULL;
        if (esc) { keel_buf_push_str(h, esc); }
        else { char u[6] = {'\\','u','0','0', hx[c >> 4], hx[c & 15]}; keel_buf_push_span(h, (const uint8_t*)u, 6); }
    }
    keel_buf_push_byte(h, '"'); if (key) keel_buf_push_byte(h, ':');
}
void keel_buf_push_json_quoted(int64_t h, int64_t va, bool key) { keel_buf_push_json_scanned(h, va, key, -1); }
void keel_json_push_integer(int64_t h, uint64_t bits, bool neg) {
    char d[24], *e = d + sizeof(d), *p = e;
    uint64_t n = neg ? 0 - bits : bits;
    do { *--p = (char)('0' + n % 10); n /= 10; } while (n);
    if (neg) *--p = '-';
    keel_buf_push_span(h, (const uint8_t*)p, (size_t)(e - p));
}
int64_t keel_json_buf_new(int64_t pref) { return keel_buf_new_with_prefix(pref); }
void keel_json_buf_finish(int64_t h, int64_t slot) {
    *(keel_str_t*)(uintptr_t)slot = *(const keel_str_t*)(uintptr_t)keel_buf_take_text_value(h);
}
void keel_json_buf_reset(int64_t h) { keel_buf_reset(h); }
