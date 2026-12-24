#if !defined(KEEL_WASM_MINIMAL)
#include "kova/runtime/rt_perf_counters.h"
#endif
#include "kova/runtime/rt_mem.h"
#include "kova/runtime/rt_types.h"
#define KEEL_RT_WASM_INTERNAL
#include "kova/runtime/rt_wasm.h"
#include "kova/runtime/rt_audit_internal.h"

#if !defined(__wasm__)
#include "kova/runtime/rt_internal.h"
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

int keel_format_snprintf(char* output, size_t capacity, const char* format, ...) {
    va_list args;
    va_start(args, format);
    int length = vsnprintf(output, capacity, format, args);
    va_end(args);
    return length;
}
#endif

/* Standalone archives also serve C callers of the bootstrap pointer ABI.
 * Layered Keel modules import the value operations. */
#if defined(KEEL_WASM_LAYERED)
#define KEEL_LEGACY_TEXT_ABI
#else
#define KEEL_LEGACY_TEXT_ABI KEEL_WASM_ABI
#endif

KEEL_LEGACY_TEXT_ABI int64_t keel_str_address(const char* str) { return (int64_t)(uintptr_t)str; }

_Static_assert(sizeof(keel_str_t) == 24, "keel_str_t must be exactly 24 bytes");
_Static_assert(sizeof(keel_german_bytes_t) == 24, "German bytes must be exactly 24 bytes");
_Static_assert(_Alignof(keel_str_t) == 8, "German values must be 8-byte aligned");
_Static_assert(offsetof(keel_str_t, u.view.ptr) == 0, "data slot must start at byte 0");
_Static_assert(offsetof(keel_str_t, u.view.owner_island) == 8, "owner slot must start at byte 8");
_Static_assert(offsetof(keel_str_t, u.view.len) == 16, "view length must be at byte 16");
_Static_assert(offsetof(keel_str_t, u.sso.meta) == 23, "SSO tag must be at byte 23");
_Static_assert(offsetof(keel_str_t, u.view.meta) == 23, "view tag must be at byte 23");
enum { KEEL_STR_VIEW_UNTERMINATED = 0x01 };
_Static_assert((KEEL_STR_VIEW_UNTERMINATED & KEEL_STR_TAG_MASK) == 0,
               "view termination flag must not overlap tag bits");

static KEEL_RT_ATOMIC(keel_chunk_mgr_t*) process_text_arena;

static keel_chunk_mgr_t* text_root_arena(void) {
    keel_chunk_mgr_t* arena = keel_rt_atomic_load(&process_text_arena, memory_order_acquire);
    if (arena) return arena;
    keel_chunk_mgr_t* created = keel_chunk_mgr_create(INT64_MAX);
    if (!created) return NULL;
    if (keel_rt_atomic_cas(&process_text_arena, &arena, created,
                                                memory_order_acq_rel, memory_order_acquire)) {
        return created;
    }
    keel_chunk_mgr_dispose(created);
    return arena;
}

KEEL_WASM_ABI bool keel_utf8_validate(const uint8_t* s, size_t len) {
    if (!s && len) return false;
    size_t i = 0;
    while (i < len) {
        uint8_t lead = s[i++];
        if (lead < 0x80) continue;
        if (lead < 0xC2 || lead > 0xF4) return false;
        size_t width = lead < 0xE0 ? 1 : (lead < 0xF0 ? 2 : 3);
        if (len - i < width) return false;
        uint8_t first = s[i];
        if ((lead == 0xE0 && first < 0xA0) || (lead == 0xED && first >= 0xA0) ||
            (lead == 0xF0 && first < 0x90) || (lead == 0xF4 && first >= 0x90)) return false;
        size_t end = i + width;
        while (i < end) {
            if ((s[i++] & 0xC0) != 0x80) return false;
        }
    }
    return true;
}

static bool is_utf8_boundary(const uint8_t* data, size_t len, size_t idx) {
    if (idx == 0 || idx == len) return true;
    if (idx > len) return false;
    return (data[idx] & 0xC0) != 0x80;
}

static keel_str_t inline_text(const uint8_t* data, size_t len) {
    keel_str_t out = {0};
    uint8_t* bytes = out.u.sso.buf;
#if !defined(__wasm__)
    // Fixed-width copies inline without reading past the input's last byte.
    if (len >= 16) {
        memcpy(bytes, data, 16);
        memcpy(bytes + len - 8, data + len - 8, 8);
    } else if (len >= 8) {
        memcpy(bytes, data, 8);
        memcpy(bytes + len - 8, data + len - 8, 8);
    } else if (len >= 4) {
        memcpy(bytes, data, 4);
        memcpy(bytes + len - 4, data + len - 4, 4);
    } else if (len >= 2) {
        memcpy(bytes, data, 2);
        bytes[len - 1] = data[len - 1];
    } else if (len) {
        bytes[0] = data[0];
    }
#else
    if (len) memcpy(bytes, data, len);
#endif
    out.u.sso.meta = (uint8_t)len;
    return out;
}

static keel_str_t text_view(const uint8_t* data, uint32_t len,
                            keel_chunk_mgr_t* owner, uint8_t tag) {
    return (keel_str_t){.u.view = {.ptr = data, .owner_island = owner, .len = len, .meta = tag}};
}

static uint8_t* allocate_text(size_t len, keel_chunk_mgr_t** arena) {
    if (len == SIZE_MAX || len > UINT32_MAX) return NULL;
    if (!*arena) *arena = text_root_arena();
    return *arena ? keel_mem_scoped_alloc(*arena, len + 1, 16) : NULL;
}

static keel_str_t copy_text(const uint8_t* data, size_t len, keel_chunk_mgr_t* arena, bool* ok,
                            bool require_backing) {
    if (ok) *ok = false;
    if (len == SIZE_MAX || len > UINT32_MAX || (!data && len)) return (keel_str_t){0};
    if (!len || (!require_backing && len <= KEEL_STR_INLINE_CAP)) {
        if (ok) *ok = true;
        return inline_text(data, len);
    }
    uint8_t* copy = allocate_text(len, &arena);
    if (!copy) return (keel_str_t){0};
    memcpy(copy, data, len);
    copy[len] = 0;
    if (ok) *ok = true;
    return text_view(copy, (uint32_t)len, arena, KEEL_STR_TAG_ISLAND);
}

KEEL_WASM_ABI keel_str_t keel_str_from_utf8(const uint8_t* data, size_t len, bool* ok) {
    if (len > UINT32_MAX || !keel_utf8_validate(data, len)) {
        if (ok) *ok = false;
        return (keel_str_t){0};
    }
    return copy_text(data, len, keel_mem_scoped_arena(), ok, false);
}

KEEL_WASM_ABI keel_str_t keel_str_from_static(const char* lit, size_t len) {
    if (!lit || len > UINT32_MAX) {
        keel_trap(KEEL_RT_TRAP_TEXT("invalid static string"));
        return (keel_str_t){0};
    }
    return text_view((const uint8_t*)lit, (uint32_t)len, NULL, KEEL_STR_TAG_STATIC);
}

KEEL_WASM_ABI keel_str_t keel_str_evacuate(keel_str_t s, keel_chunk_mgr_t* dst_island) {
#if !defined(KEEL_WASM_MINIMAL)
    /* German Bytes delegates here, so both ABI entry points count once. */
    keel_perf_count(KEEL_PERF_evacuate_calls, 1);
#endif
    if (!keel_str_is_island(s)) return s;
    bool ok;
    keel_str_t copy = copy_text(s.u.view.ptr, s.u.view.len, dst_island, &ok, false);
    if (!ok) keel_trap(KEEL_RT_TRAP_TEXT("string evacuation allocation failed"));
#if !defined(KEEL_WASM_MINIMAL)
    if (ok) keel_perf_count(KEEL_PERF_evacuate_bytes, s.u.view.len);
#endif
    return copy;
}

#if !defined(KEEL_WASM_MINIMAL)
keel_str_t keel_str_retain(keel_str_t s) { return s; }
void keel_str_release(keel_str_t s) { (void)s; }
#endif

bool keel_str_is_sso(keel_str_t s) { return (s.u.sso.meta & KEEL_STR_TAG_MASK) == KEEL_STR_TAG_SSO; }

#if !defined(KEEL_WASM_MINIMAL)
bool keel_str_is_static(keel_str_t s) { return (s.u.sso.meta & KEEL_STR_TAG_MASK) == KEEL_STR_TAG_STATIC; }
#endif

bool keel_str_is_island(keel_str_t s) { return (s.u.sso.meta & KEEL_STR_TAG_MASK) == KEEL_STR_TAG_ISLAND; }
static bool text_is_inline(const keel_str_t* s) { return (s->u.sso.meta & KEEL_STR_TAG_MASK) == KEEL_STR_TAG_SSO; }
static bool text_view_is_terminated(const keel_str_t* s) {
    return (s->u.view.meta & KEEL_STR_VIEW_UNTERMINATED) == 0;
}
static size_t text_length(const keel_str_t* s) { return text_is_inline(s) ? s->u.sso.meta : s->u.view.len; }
KEEL_WASM_ABI size_t keel_str_len(keel_str_t s) { return text_length(&s); }

KEEL_WASM_ABI const uint8_t* keel_str_data(const keel_str_t* s) {
    return text_is_inline(s) ? s->u.sso.buf : s->u.view.ptr;
}

KEEL_WASM_ABI keel_str_t keel_str_slice(keel_str_t s, size_t start, size_t end, bool* ok) {
    size_t len = keel_str_len(s);
    const uint8_t* ptr = keel_str_data(&s);
    if (start > end || end > len || !is_utf8_boundary(ptr, len, start) || !is_utf8_boundary(ptr, len, end)) {
        if (ok) *ok = false;
        return (keel_str_t){0};
    }
    if (ok) *ok = true;
    size_t sub_len = end - start;
    if (sub_len <= KEEL_STR_INLINE_CAP) return inline_text(ptr + start, sub_len);
    s.u.view.ptr = ptr + start;
    s.u.view.len = (uint32_t)sub_len;
    if (end < len) s.u.view.meta |= KEEL_STR_VIEW_UNTERMINATED;
    return s;
}

KEEL_WASM_ABI bool keel_str_eq(keel_str_t a, keel_str_t b) { return keel_str_value_eq(&a, &b); }

KEEL_WASM_ABI bool keel_str_value_eq(const keel_str_t* a, const keel_str_t* b) {
#if !defined(__wasm__)
    if (a == b) return true;
    bool a_inline = text_is_inline(a), b_inline = text_is_inline(b);
    size_t len = a_inline ? a->u.sso.meta : a->u.view.len;
    if (len != (b_inline ? b->u.sso.meta : b->u.view.len)) return false;
    if (!len) return true;
    const uint8_t* left = a_inline ? a->u.sso.buf : a->u.view.ptr;
    const uint8_t* right = b_inline ? b->u.sso.buf : b->u.view.ptr;
    if (left == right) return true;
    // Constant-width comparisons inline on native. Compare the head and tail
    // so short views never read beyond their length, even when unaligned.
    if (len <= 16) {
        if (len >= 8) {
            return memcmp(left, right, 8) == 0 && memcmp(left + len - 8, right + len - 8, 8) == 0;
        }
        if (len >= 4) {
            return memcmp(left, right, 4) == 0 && memcmp(left + len - 4, right + len - 4, 4) == 0;
        }
        if (len >= 2) {
            return memcmp(left, right, 2) == 0 && memcmp(left + len - 2, right + len - 2, 2) == 0;
        }
        return *left == *right;
    }
    return memcmp(left, right, len) == 0;
#else
    size_t len = text_length(a);
    return len == text_length(b) && (!len || memcmp(keel_str_data(a), keel_str_data(b), len) == 0);
#endif
}

KEEL_WASM_ABI void keel_copy_bytes(void* dst, const void* src, size_t len) { if (len) memcpy(dst, src, len); }

KEEL_WASM_ABI bool keel_str_value_try_copy(keel_str_t* out, const uint8_t* data, size_t len, uint32_t require_backing) {
    bool ok;
    *out = copy_text(data, len, keel_mem_scoped_arena(), &ok, require_backing);
    return ok;
}

KEEL_WASM_ABI keel_str_snapshot_t keel_str_copy_snapshot(const uint8_t* data, size_t len, int64_t oom_status) {
    keel_str_snapshot_t result;
    result.status = keel_str_value_try_copy(&result.text, data, len, false) ? 0 : oom_status;
    return result;
}

KEEL_WASM_ABI void keel_str_value_copy(keel_str_t* out, const uint8_t* data, size_t len, uint32_t require_backing) {
    if (!keel_str_value_try_copy(out, data, len, require_backing)) {
        keel_trap(KEEL_RT_TRAP_TEXT("string allocation failed"));
    }
}

KEEL_WASM_ABI void keel_str_value_concat(keel_str_t* out, const keel_str_t* a, const keel_str_t* b) {
    size_t left = text_length(a), right = text_length(b);
    if (left > UINT32_MAX - right) keel_trap(KEEL_RT_TRAP_TEXT("string length overflow"));
    size_t len = left + right;
    if (len <= KEEL_STR_INLINE_CAP) {
        keel_str_t value = {0};
        if (left) memcpy(value.u.sso.buf, keel_str_data(a), left);
        if (right) memcpy(value.u.sso.buf + left, keel_str_data(b), right);
        value.u.sso.meta = (uint8_t)len;
        *out = value;
        return;
    }
    keel_chunk_mgr_t* arena = keel_mem_scoped_arena();
    uint8_t* data = allocate_text(len, &arena);
    if (!data) keel_trap(KEEL_RT_TRAP_TEXT("string concatenation allocation failed"));
    if (left) memcpy(data, keel_str_data(a), left);
    if (right) memcpy(data + left, keel_str_data(b), right);
    data[len] = 0;
    *out = text_view(data, (uint32_t)len, arena, KEEL_STR_TAG_ISLAND);
}

KEEL_WASM_ABI void keel_str_value_evacuate(keel_str_t* out, const keel_str_t* s) {
    *out = keel_str_evacuate(*s, keel_mem_scoped_arena());
}

KEEL_WASM_ABI int64_t keel_str_value_byte_len(const keel_str_t* s) { return (int64_t)text_length(s); }

KEEL_WASM_ABI int64_t keel_str_value_byte_at(const keel_str_t* s, int64_t index) {
    return keel_str_byte_at_known((const char*)keel_str_data(s), keel_str_value_byte_len(s), index);
}

KEEL_WASM_ABI void keel_str_value_slice_bytes(keel_str_t* out, const keel_str_t* s, int64_t start, int64_t end) {
    size_t len = text_length(s);
    if (start < 0 || end <= start || (uint64_t)start >= len) {
        *out = (keel_str_t){0};
        return;
    }
    if ((uint64_t)end > len) end = (int64_t)len;
    const uint8_t* data = keel_str_data(s) + (size_t)start;
    size_t slice_len = (size_t)(end - start);
#if !defined(__wasm__)
    if (slice_len <= KEEL_STR_INLINE_CAP) {
        *out = inline_text(data, slice_len);
        return;
    }
#endif
    keel_str_value_copy(out, data, slice_len, false);
}

KEEL_WASM_ABI void keel_str_value_borrow_cstr(keel_str_t* out, const char* s) {
    size_t len = s ? strlen(s) : 0;
    if (len > UINT32_MAX) keel_trap(KEEL_RT_TRAP_TEXT("foreign string length overflow"));
    *out = text_view((const uint8_t*)s, (uint32_t)len, NULL, KEEL_STR_TAG_ISLAND);
}

static const char* materialize_cstr(const uint8_t* ptr, size_t len, const char* trap_msg) {
    if (!len) return "";
    keel_chunk_mgr_t* arena = keel_mem_scoped_arena();
    uint8_t* data = allocate_text(len, &arena);
    if (!data) keel_trap(trap_msg);
    memcpy(data, ptr, len);
    data[len] = 0;
    return (const char*)data;
}

KEEL_WASM_ABI const char* keel_str_value_cstr(const keel_str_t* s, char scratch[24]) {
    if (text_is_inline(s)) {
        size_t len = s->u.sso.meta;
        if (len) memcpy(scratch, s->u.sso.buf, len);
        scratch[len] = 0;
        return scratch;
    }
    if (text_view_is_terminated(s)) return (const char*)s->u.view.ptr;
    return materialize_cstr(s->u.view.ptr, s->u.view.len,
                            KEEL_RT_TRAP_TEXT("string cstr allocation failed"));
}

KEEL_WASM_ABI const char* keel_str_value_address(const keel_str_t* s) {
    if (!text_is_inline(s) && text_view_is_terminated(s)) return (const char*)s->u.view.ptr;
    return materialize_cstr(keel_str_data(s), text_length(s),
                            KEEL_RT_TRAP_TEXT("string address allocation failed"));
}

KEEL_WASM_ABI keel_german_bytes_t keel_gbytes_from(const uint8_t* data, size_t len) {
    bool ok;
    keel_german_bytes_t out = copy_text(data, len, keel_mem_scoped_arena(), &ok, false);
    if (!ok) keel_trap(KEEL_RT_TRAP_TEXT("byte value allocation failed"));
    return out;
}

KEEL_WASM_ABI keel_german_bytes_t keel_gbytes_evacuate(keel_german_bytes_t b, keel_chunk_mgr_t* dst_island) {
    return keel_str_evacuate(b, dst_island);
}

KEEL_WASM_ABI size_t keel_gbytes_len(keel_german_bytes_t b) { return keel_str_len(b); }
KEEL_WASM_ABI const uint8_t* keel_gbytes_data(const keel_german_bytes_t* b) { return keel_str_data(b); }

/* Minimal byte/string/buffer primitives for pure-Keel std.json / std.net / std.sql */
KEEL_LEGACY_TEXT_ABI const char* keel_str_concat(const char* a, const char* b) {
    const size_t la = a && *a ? strlen(a) : 0;
    const size_t lb = b && *b ? strlen(b) : 0;
    if (la > SIZE_MAX - lb) keel_trap(KEEL_RT_TRAP_TEXT("out of memory concatenating string"));
    char* out = keel_rt_alloc_cstr(la + lb);
    if (!out) keel_trap(KEEL_RT_TRAP_TEXT("out of memory concatenating string"));
    if (la > 0) memcpy(out, a, la);
    if (lb > 0) memcpy(out + la, b, lb);
    out[la + lb] = '\0';
    return out;
}

KEEL_LEGACY_TEXT_ABI int64_t keel_str_byte_len(const char* s) { return s ? (int64_t)strlen(s) : 0; }

KEEL_LEGACY_TEXT_ABI int64_t keel_str_byte_at(const char* s, int64_t idx) {
    if (!s || idx < 0 || (uint64_t)idx >= SIZE_MAX) return -1;
    /* The legacy C string ABI must stop at NUL. Inspect only the prefix
     * needed to establish that idx is in bounds. */
    if (memchr(s, '\0', (size_t)idx + 1)) return -1;
    return (int64_t)(uint8_t)s[idx];
}

KEEL_WASM_ABI int64_t keel_str_byte_at_known(const char* s, int64_t len, int64_t idx) {
    /* The caller borrows len initialized bytes. NUL is an ordinary byte. */
    if (!s || idx < 0 || idx >= len || (uint64_t)len > SIZE_MAX) return -1;
    return (int64_t)(uint8_t)s[idx];
}

KEEL_LEGACY_TEXT_ABI const char* keel_str_slice_cstr(const char* s, int64_t start, int64_t end) {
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

KEEL_LEGACY_TEXT_ABI int64_t keel_str_eq_cstr(const char* a, const char* b) {
    if (!a || !b) return (a == b) ? 1 : 0;
    return strcmp(a, b) == 0 ? 1 : 0;
}

typedef struct {
    char* data;
    size_t len;
    size_t cap;
    void* arena;
    bool transferable;
} keel_c_strbuf_t;

enum { KEEL_STRBUF_INITIAL_CAPACITY = 64 };
_Static_assert(KEEL_STRBUF_INITIAL_CAPACITY >= _Alignof(keel_str_t) + sizeof(keel_str_t),
               "string buffer must hold a taken text descriptor");

static int64_t keel_buf_create(size_t prefix) {
    void* arena = keel_mem_has_scoped_arena() ? keel_mem_current() : NULL;
    keel_c_strbuf_t* b;
    size_t header_size = prefix + sizeof(*b);
    if (arena) {
        /* Scoped buffers retain their initial storage until the arena ends.
         * Most compiler formatting buffers hold only a short token. */
        const size_t cap = KEEL_STRBUF_INITIAL_CAPACITY;
        char* storage = keel_mem_scoped_alloc(arena, header_size + cap, 16);
        if (!storage) {
            keel_trap(KEEL_RT_TRAP_TEXT("out of memory creating scoped string buffer"));
            return 0;
        }
        b = (keel_c_strbuf_t*)(storage + prefix);
        *b = (keel_c_strbuf_t){.data = (char*)(b + 1), .cap = cap, .arena = arena};
    } else {
        char* storage = keel_rt_audit_calloc(header_size);
        if (!storage) return 0;
        b = (keel_c_strbuf_t*)(storage + prefix);
        b->cap = KEEL_STRBUF_INITIAL_CAPACITY;
        b->data = keel_rt_audit_malloc(b->cap);
        if (!b->data) {
            keel_rt_audit_free(storage, header_size);
            return 0;
        }
        keel_rt_audit_change_handles(1);
    }
    b->data[0] = '\0';
    return (int64_t)(uintptr_t)b;
}

KEEL_WASM_ABI int64_t keel_buf_new(void) { return keel_buf_create(0); }

KEEL_WASM_ABI int64_t keel_buf_new_with_prefix(int64_t bytes) {
    if (bytes < 0 || bytes % _Alignof(keel_str_t) != 0 ||
        (uint64_t)bytes > SIZE_MAX - sizeof(keel_c_strbuf_t) - KEEL_STRBUF_INITIAL_CAPACITY) return 0;
    return keel_buf_create((size_t)bytes);
}

static bool keel_buf_ensure(keel_c_strbuf_t* b, size_t extra) {
    if (extra < b->cap - b->len) return true;
    if (b->transferable) {
        if (extra > UINT32_MAX - b->len) return false;
        return keel_buf_text_reserve((int64_t)(uintptr_t)b, (int64_t)(b->len + extra)) != 0;
    }
    if (extra >= SIZE_MAX - b->len) keel_trap(KEEL_RT_TRAP_TEXT("out of memory growing string buffer"));
    size_t need = b->len + extra + 1;
    size_t cap = b->cap;
    while (cap < need) cap = cap > SIZE_MAX / 2 ? need : cap * 2;
    char* data;
    if (b->arena) {
        data = keel_mem_scoped_alloc(b->arena, cap, 16);
        if (!data) keel_trap(KEEL_RT_TRAP_TEXT("out of memory growing string buffer"));
        memcpy(data, b->data, b->len + 1);
    } else {
        /* The void ABI traps on real OOM. An injected failure leaves the
         * buffer intact and is observable through the audit or the _r ABI. */
        if (!keel_rt_audit_allow_alloc()) return false;
        data = realloc(b->data, cap);
        if (!data) keel_trap(KEEL_RT_TRAP_TEXT("out of memory growing string buffer"));
        keel_rt_audit_resize(b->cap, cap);
    }
    b->data = data;
    b->cap = cap;
    return true;
}

static int64_t keel_buf_append(keel_c_strbuf_t* b, const char* s, size_t n) {
    if (n >= b->cap - b->len) {
        uintptr_t offset = (uintptr_t)s - (uintptr_t)b->data;
        if (!keel_buf_ensure(b, n)) return -1;
        if (offset < b->len) s = b->data + offset;
    }
    memcpy(b->data + b->len, s, n);
    b->len += n;
    b->data[b->len] = '\0';
    return 0;
}

KEEL_WASM_ABI void keel_buf_push_span(int64_t h, const uint8_t* s, size_t n) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    if (b && n) (void)keel_buf_append(b, (const char*)s, n);
}

KEEL_WASM_ABI size_t keel_buf_byte_len(int64_t h) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    return b ? b->len : 0;
}

KEEL_WASM_ABI void keel_buf_push_text_slice(int64_t h, const char* text, int64_t start, int64_t end) {
    if (start >= 0 && end > start)
        keel_buf_push_span(h, (const uint8_t*)text + (size_t)start, (size_t)(end - start));
}

KEEL_WASM_ABI int64_t keel_buf_data_address(int64_t h) {
    const keel_c_strbuf_t* b = (const keel_c_strbuf_t*)(intptr_t)h;
    return b ? (int64_t)(uintptr_t)b->data : 0;
}

KEEL_WASM_ABI int64_t keel_buf_capacity(int64_t h) {
    const keel_c_strbuf_t* b = (const keel_c_strbuf_t*)(intptr_t)h;
    return b && b->cap ? (int64_t)(b->cap - 1) : 0;
}

KEEL_WASM_ABI void keel_buf_reset(int64_t h) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    if (!b) return;
    b->len = 0;
    b->data[0] = '\0';
}

/* Formatting scratch belongs to the sink until conversion. Only the final
 * string needs to survive destruction of the sink. */
typedef struct {
    keel_c_strbuf_t buf;
    keel_str_t result;
    char small[KEEL_STR_INLINE_CAP + 1];
} keel_text_sink_t;

KEEL_WASM_ABI int64_t keel_buf_text_reserve(int64_t h, int64_t total) {
    if (total < 0 || (uint64_t)total > UINT32_MAX || (uint64_t)total >= SIZE_MAX) return 0;
    keel_text_sink_t* sink = (keel_text_sink_t*)(uintptr_t)h;
    if (!sink) {
        sink = keel_rt_audit_calloc(sizeof(*sink));
        if (!sink) return 0;
        sink->buf = (keel_c_strbuf_t){.data = sink->small, .cap = sizeof(sink->small),
                                     .transferable = true};
        keel_rt_audit_change_handles(1);
    }
    keel_c_strbuf_t* b = &sink->buf;
    if ((size_t)total >= b->cap) {
        size_t cap = (size_t)total + 1;
        if (b->cap <= UINT32_MAX / 2 && cap < b->cap * 2) cap = b->cap * 2;
        bool small = b->data == sink->small;
        char* data = small ? keel_rt_audit_malloc(cap)
                           : keel_rt_audit_realloc(b->data, b->cap, cap);
        if (!data) {
            if (!h) keel_buf_free((int64_t)(uintptr_t)b);
            return 0;
        }
        if (small) memcpy(data, sink->small, b->len + 1);
        b->data = data;
        b->cap = cap;
    }
    return (int64_t)(uintptr_t)b;
}

KEEL_WASM_ABI int64_t keel_buf_take_text_value(int64_t h) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    if (!b) return 0;
    if (b->transferable) {
        keel_text_sink_t* sink = (keel_text_sink_t*)b;
        keel_str_value_copy(&sink->result, (const uint8_t*)b->data, b->len, false);
        keel_buf_reset(h);
        return (int64_t)(uintptr_t)&sink->result;
    }
    keel_str_t text;
    keel_str_value_copy(&text, (const uint8_t*)b->data, b->len, false);
    /* Leave the empty buffer's terminator ahead of the aligned value. */
    keel_buf_reset(h);
    char* slot = b->data + _Alignof(keel_str_t);
    memcpy(slot, &text, sizeof(text));
    return (int64_t)(uintptr_t)slot;
}

#if !defined(KEEL_WASM_LAYERED)
#include "rt_json_strings.inc"
#endif

KEEL_WASM_ABI const char* keel_buf_as_str(int64_t h) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    return (b && b->data) ? b->data : "";
}

#if !defined(KEEL_WASM_MINIMAL)
const char* keel_buf_take_str(int64_t h) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    if (!b || !b->data) return "";
    if (!keel_mem_has_scoped_arena() && !keel_rt_audit_allow_alloc()) return "";
    char* out = keel_rt_alloc_cstr(b->len);
    if (!out) return "";
    memcpy(out, b->data, b->len);
    out[b->len] = '\0';
    return out;
}
#endif

KEEL_WASM_ABI void keel_buf_free_with_prefix(int64_t h, int64_t bytes) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    if (!b) return;
    if (b->transferable) {
        if (b->data != ((keel_text_sink_t*)b)->small) keel_rt_audit_free(b->data, b->cap);
        keel_rt_audit_free(b, sizeof(keel_text_sink_t));
        keel_rt_audit_change_handles(-1);
        return;
    }
    if (b->arena) return;
    keel_rt_audit_free(b->data, b->cap);
    keel_rt_audit_free((char*)b - (size_t)bytes, sizeof(*b) + (size_t)bytes);
    keel_rt_audit_change_handles(-1);
}

KEEL_WASM_ABI void keel_buf_free(int64_t h) { keel_buf_free_with_prefix(h, 0); }

#if defined(KEEL_WASM_MINIMAL)
#define KEEL_BUF_STATUS_ABI static
#else
#define KEEL_BUF_STATUS_ABI
#endif

KEEL_BUF_STATUS_ABI int64_t keel_buf_push_byte_r(int64_t h, int64_t ch) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    if (!b) return 0;
    if (!keel_buf_ensure(b, 1)) return -1;
    b->data[b->len++] = (char)(ch & 0xFF);
    b->data[b->len] = '\0';
    return 0;
}

KEEL_WASM_ABI void keel_buf_push_byte(int64_t h, int64_t ch) { (void)keel_buf_push_byte_r(h, ch); }

KEEL_BUF_STATUS_ABI int64_t keel_buf_push_str_r(int64_t h, const char* s) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    return b && s ? keel_buf_append(b, s, strlen(s)) : 0;
}

KEEL_WASM_ABI void keel_buf_push_str(int64_t h, const char* s) { (void)keel_buf_push_str_r(h, s); }

KEEL_BUF_STATUS_ABI int64_t keel_buf_push_i64_r(int64_t h, int64_t v) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    if (!b) return 0;
    char digits[20];
    char* end = digits + sizeof(digits);
    char* start = end;
    uint64_t magnitude = v < 0 ? 0 - (uint64_t)v : (uint64_t)v;
    do {
        *--start = (char)('0' + magnitude % 10);
        magnitude /= 10;
    } while (magnitude);
    if (v < 0) *--start = '-';
    return keel_buf_append(b, start, (size_t)(end - start));
}

KEEL_WASM_ABI void keel_buf_push_i64(int64_t h, int64_t v) { (void)keel_buf_push_i64_r(h, v); }
