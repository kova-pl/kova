#include "keel/runtime/rt_collections.h"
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

/* The first three words are the shared header read by std.bytes, including
 * on wasm32. The inline payload, when present, starts right after the header. */
enum { BYTES_INLINE_CAP = 24 };
#define BYTES_HAS_INLINE (UINT64_C(1) << 63)

typedef struct {
    uint64_t external;
    int64_t len;
    uint64_t cap_flags;
    uint64_t owner;
} bytes_t;

_Static_assert(offsetof(bytes_t, len) == 8 && offsetof(bytes_t, cap_flags) == 16 &&
               sizeof(bytes_t) == 32, "std.bytes header ABI");

static bytes_t* bytes(int64_t handle) {
    return (bytes_t*)(uintptr_t)handle;
}

static size_t bytes_capacity(const bytes_t* buffer) {
    return (size_t)(buffer->cap_flags & ~BYTES_HAS_INLINE);
}

static size_t bytes_header_size(const bytes_t* buffer) {
    return sizeof(*buffer) + (buffer->cap_flags & BYTES_HAS_INLINE ? BYTES_INLINE_CAP : 0);
}

static char* bytes_inline(const bytes_t* buffer) {
    return (char*)(buffer + 1);
}

static char* bytes_data(const bytes_t* buffer) {
    if (buffer->external) return (char*)(uintptr_t)buffer->external;
    return bytes_capacity(buffer) ? bytes_inline(buffer) : NULL;
}

static size_t byte_limit(void) {
    return SIZE_MAX < INT64_MAX ? SIZE_MAX : (size_t)INT64_MAX;
}

static void* scoped_arena(void) {
    return keel_mem_has_scoped_arena() ? keel_mem_current() : NULL;
}

static int64_t bytes_create(int64_t capacity, void* arena) {
    if (capacity < 0 || (uint64_t)capacity > byte_limit()) return 0;
    const bool inlined = capacity <= BYTES_INLINE_CAP;
    const size_t header_size = sizeof(bytes_t) + (inlined ? BYTES_INLINE_CAP : 0);
    bytes_t* buffer = arena ? keel_mem_scoped_alloc(arena, header_size, 16)
                            : keel_rt_audit_malloc(header_size);
    if (!buffer) return 0;
    *buffer = (bytes_t){
        .cap_flags = (uint64_t)capacity | (inlined ? BYTES_HAS_INLINE : 0),
        .owner = (uintptr_t)arena,
    };
    if (inlined) {
        memset(bytes_inline(buffer), 0, BYTES_INLINE_CAP);
    } else {
        char* data = arena ? keel_mem_scoped_alloc(arena, (size_t)capacity, 16)
                           : keel_rt_audit_malloc((size_t)capacity);
        if (!data) {
            if (!arena) keel_rt_audit_free(buffer, header_size);
            return 0;
        }
        memset(data, 0, (size_t)capacity);
        buffer->external = (uintptr_t)data;
    }
    if (!arena) keel_rt_audit_change_handles(1);
    return (int64_t)(uintptr_t)buffer;
}

KEEL_WASM_ABI int64_t keel_bytes_create(int64_t capacity) {
    return bytes_create(capacity, scoped_arena());
}

KEEL_WASM_ABI int64_t keel_bytes_create_owned(int64_t capacity) {
    return bytes_create(capacity, NULL);
}

KEEL_WASM_ABI void keel_bytes_destroy(int64_t handle) {
    bytes_t* buffer = bytes(handle);
    if (!buffer || buffer->owner) return;
    keel_rt_audit_free((void*)(uintptr_t)buffer->external, bytes_capacity(buffer));
    keel_rt_audit_free(buffer, bytes_header_size(buffer));
    keel_rt_audit_change_handles(-1);
}

KEEL_WASM_ABI int64_t keel_bytes_len(int64_t handle) { return bytes(handle)->len; }

KEEL_WASM_ABI int64_t keel_bytes_capacity(int64_t handle) {
    return (int64_t)bytes_capacity(bytes(handle));
}

KEEL_WASM_ABI int64_t keel_bytes_inline_address(int64_t handle) {
    return (int64_t)(uintptr_t)bytes_inline(bytes(handle));
}

KEEL_WASM_ABI int64_t keel_bytes_owner(int64_t handle) {
    return (int64_t)bytes(handle)->owner;
}

KEEL_WASM_ABI char* keel_bytes_data(int64_t handle) { return bytes_data(bytes(handle)); }

KEEL_WASM_ABI void keel_bytes_commit(int64_t handle, int64_t length) {
    bytes_t* buffer = bytes(handle);
    if (length < 0 || (uint64_t)length > bytes_capacity(buffer)) {
#if defined(__wasm__)
        keel_trap(KEEL_RT_TRAP_TEXT("byte buffer commit exceeds capacity"));
#else
        abort();
#endif
    }
    buffer->len = length;
}

KEEL_WASM_ABI void keel_bytes_clear(int64_t handle) { bytes(handle)->len = 0; }

KEEL_WASM_ABI int32_t keel_bytes_is_arena_backed(int64_t handle) {
    return handle && bytes(handle)->owner;
}

static bool bytes_reserve(bytes_t* buffer, size_t extra) {
    const size_t limit = byte_limit();
    if (extra > limit - (size_t)buffer->len) return false;
    const size_t needed = (size_t)buffer->len + extra;
    const size_t old_capacity = bytes_capacity(buffer);
    if (needed <= old_capacity) return true;

    size_t capacity = old_capacity < 8 ? 8 : old_capacity;
    if (capacity <= limit / 2) capacity *= 2;
    if (capacity < needed) capacity = needed;
    const uint64_t inline_flag = buffer->cap_flags & BYTES_HAS_INLINE;
    if (!buffer->external && needed <= BYTES_INLINE_CAP) {
        if (capacity > BYTES_INLINE_CAP) capacity = BYTES_INLINE_CAP;
        buffer->cap_flags = capacity | inline_flag;
        return true;
    }

    char* data;
    if (buffer->owner || !buffer->external) {
        data = buffer->owner ? keel_mem_scoped_alloc((void*)(uintptr_t)buffer->owner, capacity, 16)
                             : keel_rt_audit_malloc(capacity);
        if (!data) return false;
        if (old_capacity) memcpy(data, bytes_data(buffer), old_capacity);
    } else {
        data = keel_rt_audit_realloc(bytes_data(buffer), old_capacity, capacity);
        if (!data) return false;
    }
    memset(data + old_capacity, 0, capacity - old_capacity);
    buffer->external = (uintptr_t)data;
    buffer->cap_flags = capacity | inline_flag;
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
        memcpy(bytes_data(bytes(handle)), data, length);
        bytes(handle)->len = (int64_t)length;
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
    return bytes_copy(bytes_data(source), source->len, scoped_arena());
}

KEEL_WASM_ABI int32_t keel_bytes_push(int64_t handle, int64_t byte) {
    bytes_t* buffer = bytes(handle);
    if (byte < 0 || byte > UINT8_MAX || !bytes_reserve(buffer, 1)) return 0;
    ((unsigned char*)bytes_data(buffer))[buffer->len++] = (unsigned char)byte;
    return 1;
}

KEEL_WASM_ABI int32_t keel_bytes_append(int64_t handle, int64_t source) {
    bytes_t* buffer = bytes(handle);
    const bytes_t* input = bytes(source);
    if (!input->len) return 1;
    if (!bytes_reserve(buffer, input->len)) return 0;
    /* This also handles self-append. The source pointer is read after reserve
     * and the initialized source and destination ranges are adjacent. */
    memcpy(bytes_data(buffer) + buffer->len, bytes_data(input), input->len);
    buffer->len += input->len;
    return 1;
}

KEEL_WASM_ABI int32_t keel_bytes_append_str(int64_t handle, const char* text) {
    if (!text) return 0;
    bytes_t* buffer = bytes(handle);
    size_t length = strlen(text);
    if (!length) return 1;
    if (!bytes_reserve(buffer, length)) return 0;
    memcpy(bytes_data(buffer) + buffer->len, text, length);
    buffer->len += length;
    return 1;
}

KEEL_WASM_ABI int64_t keel_bytes_at(int64_t handle, int64_t index) {
    const bytes_t* buffer = bytes(handle);
    if (index < 0 || (uint64_t)index >= (uint64_t)buffer->len) return -1;
    return ((const unsigned char*)bytes_data(buffer))[index];
}

KEEL_WASM_ABI int32_t keel_bytes_set(int64_t handle, int64_t index, int64_t byte) {
    bytes_t* buffer = bytes(handle);
    if (index < 0 || (uint64_t)index >= (uint64_t)buffer->len || byte < 0 || byte > UINT8_MAX) return 0;
    ((unsigned char*)bytes_data(buffer))[index] = (unsigned char)byte;
    return 1;
}

static int64_t bytes_slice(int64_t handle, int64_t start, int64_t end, void* arena) {
    const bytes_t* buffer = bytes(handle);
    if (start < 0 || end < start || (uint64_t)end > (uint64_t)buffer->len) return 0;
    if (start == end) return bytes_create(0, arena);
    return bytes_copy(bytes_data(buffer) + start, (size_t)(end - start), arena);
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
    return a->len == b->len && (!a->len || memcmp(bytes_data(a), bytes_data(b), a->len) == 0);
}

KEEL_WASM_ABI int32_t keel_bytes_starts_with(int64_t handle, int64_t prefix) {
    const bytes_t* buffer = bytes(handle);
    const bytes_t* part = bytes(prefix);
    return part->len == 0 || (part->len <= buffer->len &&
           memcmp(bytes_data(buffer), bytes_data(part), part->len) == 0);
}

KEEL_WASM_ABI int32_t keel_bytes_ends_with(int64_t handle, int64_t suffix) {
    const bytes_t* buffer = bytes(handle);
    const bytes_t* part = bytes(suffix);
    return part->len == 0 || (part->len <= buffer->len &&
           memcmp(bytes_data(buffer) + (buffer->len - part->len), bytes_data(part), part->len) == 0);
}

KEEL_WASM_ABI int64_t keel_bytes_index_of_byte(int64_t handle, int64_t byte, int64_t start) {
    const bytes_t* buffer = bytes(handle);
    if (byte < 0 || byte > UINT8_MAX || start < 0 || (uint64_t)start >= (uint64_t)buffer->len) return -1;
    const char* match = memchr(bytes_data(buffer) + start, (int)byte, buffer->len - (size_t)start);
    return match ? (int64_t)(match - bytes_data(buffer)) : -1;
}

KEEL_WASM_ABI int32_t keel_bytes_valid_text(int64_t handle) {
    const bytes_t* buffer = bytes(handle);
    return !buffer->len ||
           (!memchr(bytes_data(buffer), 0, buffer->len) &&
            keel_utf8_validate((const uint8_t*)bytes_data(buffer), buffer->len));
}

const char* keel_bytes_borrow_cstr(int64_t handle, int64_t start) {
    const bytes_t* buffer = bytes(handle);
    if (!buffer || start < 0 || (uint64_t)start >= (uint64_t)buffer->len || bytes_data(buffer)[buffer->len - 1] != '\0')
        return NULL;
    return bytes_data(buffer) + start;
}

KEEL_WASM_ABI const char* keel_bytes_to_str(int64_t handle) {
    if (!keel_bytes_valid_text(handle)) return NULL;
    const bytes_t* buffer = bytes(handle);
    if (!buffer->len) return "";
    if ((uint64_t)buffer->len == SIZE_MAX) return NULL;
    if (!scoped_arena() && !keel_rt_audit_allow_alloc()) return NULL;
    char* text = keel_rt_alloc_cstr(buffer->len);
    if (!text) return NULL;
    memcpy(text, bytes_data(buffer), buffer->len);
    text[buffer->len] = '\0';
    return text;
}

KEEL_WASM_ABI int32_t keel_bytes_has_text(const char* text) { return text != NULL; }

/* Out-parameter ABI shared by native and WASM codegen. A null C view carries
 * failure across the String ABI, while a successful empty value is inline. */
KEEL_WASM_ABI void keel_bytes_to_text_value(keel_str_t* out, int64_t handle) {
    const bytes_t* buffer = bytes(handle);
    if (!keel_bytes_valid_text(handle) ||
        (buffer->len > KEEL_STR_INLINE_CAP && !scoped_arena() && !keel_rt_audit_allow_alloc()) ||
        !keel_str_try_value_copy(out, (const uint8_t*)bytes_data(buffer), (size_t)buffer->len, false)) {
        keel_str_value_borrow_cstr(out, NULL);
    }
}
