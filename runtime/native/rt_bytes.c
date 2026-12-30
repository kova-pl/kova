#include "kova/runtime/rt_collections.h"
#include "kova/runtime/rt_perf_counters.h"
#include "kova/runtime/rt_mem.h"
#define KEEL_RT_WASM_INTERNAL
#include "kova/runtime/rt_wasm.h"
#include "kova/runtime/rt_audit_internal.h"
#include "rt_memops_simd.h"

#if !defined(__wasm__)
#include "kova/runtime/rt_internal.h"
#include <stdlib.h>
#include <string.h>
#endif

typedef struct {
    char* ptr;
    size_t len;
    size_t cap;
    void* owner_arena;
    bool arena_backed;
} bytes_t;

static bytes_t* bytes(int64_t handle) { return (bytes_t*)(intptr_t)handle; }
static size_t byte_limit(void) { return SIZE_MAX < INT64_MAX ? SIZE_MAX : (size_t)INT64_MAX; }
static void* scoped_arena(void) { return keel_mem_has_scoped_arena() ? keel_mem_current() : NULL; }
static int64_t bytes_create(int64_t capacity, void* arena) {
    if (capacity < 0 || (uint64_t)capacity > byte_limit()) return 0;
    size_t offset = (sizeof(bytes_t) + 15) & ~(size_t)15;
    if (arena && (size_t)capacity > byte_limit() - offset) return 0;
    bytes_t* buffer = arena ? keel_mem_scoped_alloc(arena, capacity ? offset + (size_t)capacity : sizeof(*buffer), 16)
                            : keel_rt_audit_malloc(sizeof(*buffer));
    if (!buffer) return 0;
    *buffer = (bytes_t){.owner_arena = arena, .arena_backed = arena != NULL};
    if (capacity != 0) {
        buffer->ptr = arena ? (char*)buffer + offset
                            : keel_rt_audit_malloc((size_t)capacity);
        if (!buffer->ptr) {
            if (!arena) keel_rt_audit_free(buffer, sizeof(*buffer));
            return 0;
        }
        memset(buffer->ptr, 0, (size_t)capacity);
        buffer->cap = (size_t)capacity;
    }
    if (!arena) keel_rt_audit_change_handles(1);
    return (int64_t)(uintptr_t)buffer;
}

KEEL_WASM_ABI int64_t keel_bytes_create(int64_t capacity) { return bytes_create(capacity, scoped_arena()); }
KEEL_WASM_ABI int64_t keel_bytes_create_owned(int64_t capacity) { return bytes_create(capacity, NULL); }

KEEL_WASM_ABI void keel_bytes_destroy(int64_t handle) {
    bytes_t* buffer = bytes(handle);
    if (!buffer || buffer->arena_backed) return;
    keel_rt_audit_free(buffer->ptr, buffer->cap);
    keel_rt_audit_free(buffer, sizeof(*buffer));
    keel_rt_audit_change_handles(-1);
}

KEEL_WASM_ABI int64_t keel_bytes_len(int64_t handle) {
    const bytes_t* buffer = bytes(handle);
    return buffer ? (int64_t)buffer->len : 0;
}
KEEL_WASM_ABI int64_t keel_bytes_capacity(int64_t handle) {
    const bytes_t* buffer = bytes(handle);
    return buffer ? (int64_t)buffer->cap : 0;
}
KEEL_WASM_ABI char* keel_bytes_data(int64_t handle) {
    const bytes_t* buffer = bytes(handle);
    return buffer ? buffer->ptr : NULL;
}

KEEL_WASM_ABI void keel_bytes_commit(int64_t handle, int64_t length) {
    bytes_t* buffer = bytes(handle);
    if (!buffer) return;
    if (length < 0 || (uint64_t)length > buffer->cap) {
#if defined(__wasm__)
        keel_trap(KEEL_RT_TRAP_TEXT("byte buffer commit exceeds capacity"));
#else
        abort();
#endif
    }
    buffer->len = (size_t)length;
}

KEEL_WASM_ABI void keel_bytes_clear(int64_t handle) {
    bytes_t* buffer = bytes(handle);
    if (!buffer) return;
    buffer->len = 0;
}
KEEL_WASM_ABI int32_t keel_bytes_is_arena_backed(int64_t handle) { return handle && bytes(handle)->arena_backed; }

static bool bytes_reserve(bytes_t* buffer, size_t extra) {
    const size_t limit = byte_limit();
    if (extra > limit - buffer->len) return false;
    size_t needed = buffer->len + extra;
    if (needed <= buffer->cap) return true;

    size_t capacity = buffer->cap < 8 ? 8 : buffer->cap;
    if (capacity <= limit / 2) capacity *= 2;
    if (capacity < needed) capacity = needed;
    const size_t old_capacity = buffer->cap;
    char* data = buffer->arena_backed ? keel_mem_scoped_alloc(buffer->owner_arena, capacity, 16)
                                     : keel_rt_audit_realloc(buffer->ptr, old_capacity, capacity);
    if (!data) return false;
    if (buffer->arena_backed) {
        memset(data, 0, capacity);
        if (old_capacity) keel_rt_memcpy_fast(data, buffer->ptr, old_capacity);
    } else {
        memset(data + old_capacity, 0, capacity - old_capacity);
    }
    buffer->ptr = data;
    buffer->cap = capacity;
    return true;
}

KEEL_WASM_ABI int32_t keel_bytes_reserve(int64_t handle, int64_t extra) {
    return handle && extra >= 0 && (uint64_t)extra <= byte_limit() &&
           bytes_reserve(bytes(handle), (size_t)extra);
}

static int64_t bytes_copy(const char* data, size_t length, void* arena) {
    if (length > byte_limit()) return 0;
    int64_t handle = bytes_create((int64_t)length, arena);
    if (handle && length) {
        keel_rt_memcpy_fast(bytes(handle)->ptr, data, length);
        bytes(handle)->len = length;
    }
    return handle;
}

KEEL_WASM_ABI int64_t keel_bytes_from_str(const char* text) {
    return text ? bytes_copy(text, strlen(text), scoped_arena()) : 0;
}

KEEL_WASM_ABI int64_t keel_bytes_from_str_owned(const char* text) {
    return text ? bytes_copy(text, strlen(text), NULL) : 0;
}

/* Keep the mutable buffer ABI while copying into the destination scope. */
KEEL_WASM_ABI int64_t keel_bytes_evacuate(int64_t handle) {
    const bytes_t* source = bytes(handle);
    if (!source) return 0;
    int64_t result = bytes_copy(source->ptr, source->len, scoped_arena());
#if !defined(KEEL_WASM_MINIMAL)
    keel_perf_count(KEEL_PERF_evacuate_calls, 1);
    if (result) keel_perf_count(KEEL_PERF_evacuate_bytes, source->len);
#endif
    return result;
}

KEEL_WASM_ABI int32_t keel_bytes_push(int64_t handle, int64_t byte) {
    bytes_t* buffer = bytes(handle);
    if (!buffer || byte < 0 || byte > UINT8_MAX || !bytes_reserve(buffer, 1)) return 0;
    ((unsigned char*)buffer->ptr)[buffer->len++] = (unsigned char)byte;
    return 1;
}

KEEL_WASM_ABI int32_t keel_bytes_append(int64_t handle, int64_t source) {
    bytes_t* buffer = bytes(handle);
    const bytes_t* input = bytes(source);
    if (!buffer || !input) return 0;
    if (!input->len) return 1;
    if (!bytes_reserve(buffer, input->len)) return 0;
    /* This also handles self-append. The source pointer is read after reserve
     * and the initialized source and destination ranges are adjacent. */
    keel_rt_memcpy_fast(buffer->ptr + buffer->len, input->ptr, input->len);
    buffer->len += input->len;
    return 1;
}

KEEL_WASM_ABI int32_t keel_bytes_append_str(int64_t handle, const char* text) {
    bytes_t* buffer = bytes(handle);
    if (!buffer || !text) return 0;
    size_t length = strlen(text);
    if (!length) return 1;
    const uintptr_t base = (uintptr_t)buffer->ptr;
    const uintptr_t source = (uintptr_t)text;
    const bool aliased = buffer->ptr && source >= base && source - base < buffer->cap;
    const size_t offset = aliased ? (size_t)(source - base) : 0;
    if (!bytes_reserve(buffer, length)) return 0;
    if (aliased) {
        keel_rt_memmove_fast(buffer->ptr + buffer->len, buffer->ptr + offset, length);
    } else {
        keel_rt_memcpy_fast(buffer->ptr + buffer->len, text, length);
    }
    buffer->len += length;
    return 1;
}

KEEL_WASM_ABI int64_t keel_bytes_at(int64_t handle, int64_t index) {
    const bytes_t* buffer = bytes(handle);
    if (!buffer || index < 0 || (uint64_t)index >= buffer->len) return -1;
    return ((const unsigned char*)buffer->ptr)[index];
}

KEEL_WASM_ABI int32_t keel_bytes_set(int64_t handle, int64_t index, int64_t byte) {
    bytes_t* buffer = bytes(handle);
    if (!buffer || index < 0 || (uint64_t)index >= buffer->len || byte < 0 || byte > UINT8_MAX) return 0;
    ((unsigned char*)buffer->ptr)[index] = (unsigned char)byte;
    return 1;
}

static int64_t bytes_slice(int64_t handle, int64_t start, int64_t end, void* arena) {
    const bytes_t* buffer = bytes(handle);
    if (!buffer || start < 0 || end < start || (uint64_t)end > buffer->len) return 0;
    if (start == end) return bytes_create(0, arena);
    return bytes_copy(buffer->ptr + start, (size_t)(end - start), arena);
}

KEEL_WASM_ABI int64_t keel_bytes_slice(int64_t handle, int64_t start, int64_t end) {
    return bytes_slice(handle, start, end, scoped_arena());
}

KEEL_WASM_ABI int64_t keel_bytes_slice_owned(int64_t handle, int64_t start, int64_t end) {
    return bytes_slice(handle, start, end, NULL);
}

KEEL_WASM_ABI int32_t keel_bytes_eq(int64_t left, int64_t right) {
    const bytes_t* a = bytes(left);
    const bytes_t* b = bytes(right);
    if (!a || !b) return 0;
    return a->len == b->len && (!a->len || keel_rt_memcmp_fast(a->ptr, b->ptr, a->len) == 0);
}

KEEL_WASM_ABI int32_t keel_bytes_starts_with(int64_t handle, int64_t prefix) {
    const bytes_t* buffer = bytes(handle);
    const bytes_t* part = bytes(prefix);
    if (!buffer || !part) return 0;
    return part->len == 0 || (part->len <= buffer->len &&
           keel_rt_memcmp_fast(buffer->ptr, part->ptr, part->len) == 0);
}

KEEL_WASM_ABI int32_t keel_bytes_ends_with(int64_t handle, int64_t suffix) {
    const bytes_t* buffer = bytes(handle);
    const bytes_t* part = bytes(suffix);
    if (!buffer || !part) return 0;
    return part->len == 0 || (part->len <= buffer->len &&
           keel_rt_memcmp_fast(buffer->ptr + (buffer->len - part->len), part->ptr, part->len) == 0);
}

KEEL_WASM_ABI int64_t keel_bytes_index_of_byte(int64_t handle, int64_t byte, int64_t start) {
    const bytes_t* buffer = bytes(handle);
    if (!buffer || byte < 0 || byte > UINT8_MAX || start < 0 || (uint64_t)start >= buffer->len) return -1;
    const char* match = memchr(buffer->ptr + start, (int)byte, buffer->len - (size_t)start);
    return match ? (int64_t)(match - buffer->ptr) : -1;
}

KEEL_WASM_ABI int32_t keel_bytes_valid_text(int64_t handle) {
    const bytes_t* buffer = bytes(handle);
    if (!buffer) return 0;
    return !buffer->len ||
           (!memchr(buffer->ptr, 0, buffer->len) &&
            keel_utf8_validate((const uint8_t*)buffer->ptr, buffer->len));
}

KEEL_WASM_ABI keel_bytes_text_snapshot_t keel_bytes_snapshot_text(int64_t handle) {
    if (!handle || !keel_bytes_valid_text(handle)) {
        return (keel_bytes_text_snapshot_t){.status = KEEL_BYTES_TEXT_INVALID};
    }
    const bytes_t* buffer = bytes(handle);
    return keel_str_copy_snapshot((const uint8_t*)buffer->ptr, buffer->len, KEEL_BYTES_TEXT_OOM);
}

const char* keel_bytes_borrow_cstr(int64_t handle, int64_t start) {
    const bytes_t* buffer = bytes(handle);
    if (!buffer || start < 0 || (uint64_t)start >= buffer->len || buffer->ptr[buffer->len - 1] != '\0')
        return NULL;
    return buffer->ptr + start;
}

/* Temporary, NUL-terminated view for bootstrap compatibility.
 * The caller must copy it before any buffer mutation or destruction. */
KEEL_WASM_ABI const char* keel_bytes_text_view(int64_t handle) {
    if (!handle || !keel_bytes_valid_text(handle)) return NULL;
    bytes_t* buffer = bytes(handle);
    if (!buffer->len) return "";
    if (!bytes_reserve(buffer, 1)) return NULL;
    buffer->ptr[buffer->len] = '\0';
    return buffer->ptr;
}

KEEL_WASM_ABI const char* keel_bytes_to_str(int64_t handle) {
    if (!handle || !keel_bytes_valid_text(handle)) return NULL;
    const bytes_t* buffer = bytes(handle);
    if (!buffer->len) return "";
    if (buffer->len == SIZE_MAX) return NULL;
    if (!scoped_arena() && !keel_rt_audit_allow_alloc()) return NULL;
    char* text = keel_rt_alloc_cstr(buffer->len);
    if (!text) return NULL;
    keel_rt_memcpy_fast(text, buffer->ptr, buffer->len);
    text[buffer->len] = '\0';
    return text;
}

KEEL_WASM_ABI int32_t keel_bytes_has_text(const char* text) { return text != NULL; }
