#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200112L
#endif

#include "keel/runtime/rt_collections.h"
#include "keel/runtime/rt_mem.h"
#include "keel/runtime/rt_coro.h"

#include <stdlib.h>
#include <string.h>
#if defined(_WIN32)
#include <malloc.h>
#endif

typedef struct {
    char* ptr;
    size_t len;
    size_t cap;
    void* owner_arena;
    bool arena_backed;
} bytes_t;

static bytes_t* bytes(int64_t handle) {
    return (bytes_t*)(intptr_t)handle;
}

static size_t byte_limit(void) {
    return SIZE_MAX < INT64_MAX ? SIZE_MAX : (size_t)INT64_MAX;
}

static void* scoped_arena(void) {
    return keel_mem_has_scoped_arena() ? keel_mem_current() : NULL;
}

int64_t keel_bytes_create(int64_t capacity) {
    if (capacity < 0 || (uint64_t)capacity > byte_limit()) return 0;
    void* arena = scoped_arena();
    bytes_t* buffer = arena ? keel_chunk_mgr_alloc(arena, sizeof(*buffer)).ptr
                            : calloc(1, sizeof(*buffer));
    if (!buffer) return 0;
    *buffer = (bytes_t){.owner_arena = arena, .arena_backed = arena != NULL};
    if (capacity != 0) {
        buffer->ptr = arena ? keel_chunk_mgr_alloc_bytes(arena, (size_t)capacity)
                            : malloc((size_t)capacity);
        if (!buffer->ptr) {
            if (!arena) free(buffer);
            return 0;
        }
        buffer->cap = (size_t)capacity;
    }
    return (int64_t)(intptr_t)buffer;
}

void keel_bytes_destroy(int64_t handle) {
    bytes_t* buffer = bytes(handle);
    if (!buffer || buffer->arena_backed) return;
    free(buffer->ptr);
    free(buffer);
}

int64_t keel_bytes_len(int64_t handle) { return (int64_t)bytes(handle)->len; }

int64_t keel_bytes_capacity(int64_t handle) { return (int64_t)bytes(handle)->cap; }

char* keel_bytes_data(int64_t handle) { return bytes(handle)->ptr; }

void keel_bytes_commit(int64_t handle, int64_t length) {
    bytes_t* buffer = bytes(handle);
    if (length < 0 || (uint64_t)length > buffer->cap) abort();
    buffer->len = (size_t)length;
}

void keel_bytes_clear(int64_t handle) { bytes(handle)->len = 0; }

int32_t keel_bytes_is_arena_backed(int64_t handle) {
    return handle && bytes(handle)->arena_backed;
}

static bool bytes_reserve(bytes_t* buffer, size_t extra) {
    const size_t limit = byte_limit();
    if (extra > limit - buffer->len) return false;
    size_t needed = buffer->len + extra;
    if (needed <= buffer->cap) return true;

    size_t capacity = buffer->cap < 8 ? 8 : buffer->cap;
    if (capacity <= limit / 2) capacity *= 2;
    if (capacity < needed) capacity = needed;
    char* data = buffer->arena_backed ? keel_chunk_mgr_alloc_bytes(buffer->owner_arena, capacity)
                                     : realloc(buffer->ptr, capacity);
    if (!data) return false;
    if (buffer->arena_backed && buffer->len) memcpy(data, buffer->ptr, buffer->len);
    buffer->ptr = data;
    buffer->cap = capacity;
    return true;
}

int32_t keel_bytes_reserve(int64_t handle, int64_t extra) {
    return handle && extra >= 0 && (uint64_t)extra <= byte_limit() &&
           bytes_reserve(bytes(handle), (size_t)extra);
}

static int64_t bytes_copy(const char* data, size_t length) {
    if (length > byte_limit()) return 0;
    int64_t handle = keel_bytes_create((int64_t)length);
    if (handle && length) {
        memcpy(bytes(handle)->ptr, data, length);
        bytes(handle)->len = length;
    }
    return handle;
}

int64_t keel_bytes_from_str(const char* text) {
    return text ? bytes_copy(text, strlen(text)) : 0;
}

int32_t keel_bytes_push(int64_t handle, int64_t byte) {
    bytes_t* buffer = bytes(handle);
    if (byte < 0 || byte > UINT8_MAX || !bytes_reserve(buffer, 1)) return 0;
    ((unsigned char*)buffer->ptr)[buffer->len++] = (unsigned char)byte;
    return 1;
}

int32_t keel_bytes_append(int64_t handle, int64_t source) {
    bytes_t* buffer = bytes(handle);
    const bytes_t* input = bytes(source);
    if (!input->len) return 1;
    if (!bytes_reserve(buffer, input->len)) return 0;
    /* This also handles self-append. The source pointer is read after reserve
     * and the initialized source and destination ranges are adjacent. */
    memcpy(buffer->ptr + buffer->len, input->ptr, input->len);
    buffer->len += input->len;
    return 1;
}

int32_t keel_bytes_append_str(int64_t handle, const char* text) {
    if (!text) return 0;
    bytes_t* buffer = bytes(handle);
    size_t length = strlen(text);
    if (!length) return 1;
    if (!bytes_reserve(buffer, length)) return 0;
    memcpy(buffer->ptr + buffer->len, text, length);
    buffer->len += length;
    return 1;
}

int64_t keel_bytes_at(int64_t handle, int64_t index) {
    const bytes_t* buffer = bytes(handle);
    if (index < 0 || (uint64_t)index >= buffer->len) return -1;
    return ((const unsigned char*)buffer->ptr)[index];
}

int32_t keel_bytes_set(int64_t handle, int64_t index, int64_t byte) {
    bytes_t* buffer = bytes(handle);
    if (index < 0 || (uint64_t)index >= buffer->len || byte < 0 || byte > UINT8_MAX) return 0;
    ((unsigned char*)buffer->ptr)[index] = (unsigned char)byte;
    return 1;
}

int64_t keel_bytes_slice(int64_t handle, int64_t start, int64_t end) {
    const bytes_t* buffer = bytes(handle);
    if (start < 0 || end < start || (uint64_t)end > buffer->len) return 0;
    if (start == end) return keel_bytes_create(0);
    return bytes_copy(buffer->ptr + start, (size_t)(end - start));
}

int32_t keel_bytes_eq(int64_t left, int64_t right) {
    const bytes_t* a = bytes(left);
    const bytes_t* b = bytes(right);
    return a->len == b->len && (!a->len || memcmp(a->ptr, b->ptr, a->len) == 0);
}

int32_t keel_bytes_starts_with(int64_t handle, int64_t prefix) {
    const bytes_t* buffer = bytes(handle);
    const bytes_t* part = bytes(prefix);
    return part->len == 0 || (part->len <= buffer->len &&
           memcmp(buffer->ptr, part->ptr, part->len) == 0);
}

int32_t keel_bytes_ends_with(int64_t handle, int64_t suffix) {
    const bytes_t* buffer = bytes(handle);
    const bytes_t* part = bytes(suffix);
    return part->len == 0 || (part->len <= buffer->len &&
           memcmp(buffer->ptr + (buffer->len - part->len), part->ptr, part->len) == 0);
}

int64_t keel_bytes_index_of_byte(int64_t handle, int64_t byte, int64_t start) {
    const bytes_t* buffer = bytes(handle);
    if (byte < 0 || byte > UINT8_MAX || start < 0 || (uint64_t)start >= buffer->len) return -1;
    const char* match = memchr(buffer->ptr + start, (int)byte, buffer->len - (size_t)start);
    return match ? (int64_t)(match - buffer->ptr) : -1;
}

int32_t keel_bytes_valid_text(int64_t handle) {
    const bytes_t* buffer = bytes(handle);
    const unsigned char* data = (const unsigned char*)buffer->ptr;
    for (size_t i = 0; i < buffer->len;) {
        unsigned char lead = data[i++];
        if (lead == 0) return 0;
        if (lead < 0x80) continue;
        size_t tail;
        unsigned char low = 0x80;
        unsigned char high = 0xbf;
        if (lead >= 0xc2 && lead <= 0xdf) {
            tail = 1;
        } else if (lead >= 0xe0 && lead <= 0xef) {
            tail = 2;
            if (lead == 0xe0) low = 0xa0;  /* Exclude overlong encodings. */
            if (lead == 0xed) high = 0x9f; /* Exclude surrogates. */
        } else if (lead >= 0xf0 && lead <= 0xf4) {
            tail = 3;
            if (lead == 0xf0) low = 0x90;
            if (lead == 0xf4) high = 0x8f; /* Stop at U+10FFFF. */
        } else {
            return 0;
        }
        if (tail > buffer->len - i || data[i] < low || data[i] > high) return 0;
        ++i;
        while (--tail) {
            if ((data[i++] & 0xc0) != 0x80) return 0;
        }
    }
    return 1;
}

const char* keel_bytes_to_str(int64_t handle) {
    if (!keel_bytes_valid_text(handle)) return NULL;
    const bytes_t* buffer = bytes(handle);
    if (!buffer->len) return "";
    if (buffer->len == SIZE_MAX) return NULL;
    char* text = keel_rt_alloc_cstr(buffer->len);
    if (!text) return NULL;
    memcpy(text, buffer->ptr, buffer->len);
    text[buffer->len] = '\0';
    return text;
}

int32_t keel_bytes_has_text(const char* text) { return text != NULL; }

typedef struct {
    void* ptr;
    size_t len;
    size_t cap;
    size_t elem_size;
    size_t elem_align;
    void* owner_arena;
} typed_buf_t;

static typed_buf_t* typed_buf(int64_t handle) {
    return (typed_buf_t*)(intptr_t)handle;
}

static void* typed_heap_alloc(size_t size, size_t alignment) {
    if (alignment < sizeof(void*)) alignment = sizeof(void*);
#if defined(_WIN32)
    return _aligned_malloc(size, alignment);
#else
    void* data;
    return posix_memalign(&data, alignment, size) == 0 ? data : NULL;
#endif
}

static void typed_heap_free(void* data) {
#if defined(_WIN32)
    _aligned_free(data);
#else
    free(data);
#endif
}

int64_t keel_typed_buf_create(int64_t elem_size, int64_t elem_align, int64_t initial_cap) {
    if (elem_size <= 0 || (uint64_t)elem_size > byte_limit() || elem_align <= 0 ||
        (elem_align & (elem_align - 1)) != 0 || elem_size % elem_align != 0 || initial_cap < 0) {
        return 0;
    }

    void* arena = scoped_arena();
    typed_buf_t* buffer = arena ? keel_chunk_mgr_alloc(arena, sizeof(*buffer)).ptr
                               : malloc(sizeof(*buffer));
    if (!buffer) return 0;
    *buffer = (typed_buf_t){.elem_size = (size_t)elem_size, .elem_align = (size_t)elem_align,
                            .owner_arena = arena};
    int64_t handle = (int64_t)(intptr_t)buffer;
    if (!keel_typed_buf_reserve(handle, initial_cap)) {
        keel_typed_buf_destroy(handle);
        return 0;
    }
    return handle;
}

int64_t keel_typed_buf_data(int64_t handle) {
    return handle ? (int64_t)(intptr_t)typed_buf(handle)->ptr : 0;
}

int64_t keel_typed_buf_len(int64_t handle) {
    return handle ? (int64_t)typed_buf(handle)->len : 0;
}

int64_t keel_typed_buf_cap(int64_t handle) {
    return handle ? (int64_t)typed_buf(handle)->cap : 0;
}

int64_t keel_typed_buf_reserve(int64_t handle, int64_t needed_cap) {
    typed_buf_t* buffer = typed_buf(handle);
    if (!buffer || needed_cap < 0) return 0;
    if ((uint64_t)needed_cap <= buffer->cap) return 1;

    void* arena = buffer->owner_arena;
    const size_t alignment = buffer->elem_align;
    /* Arena byte allocations start on a 16-byte boundary. */
    const size_t padding = arena && alignment > 16 ? alignment - 16 : 0;
    const size_t max_cap = (byte_limit() - padding) / buffer->elem_size;
    if ((uint64_t)needed_cap > max_cap) return 0;
    size_t capacity = (size_t)needed_cap;
    if (buffer->cap <= max_cap / 2 && capacity < buffer->cap * 2) capacity = buffer->cap * 2;
    const size_t size = capacity * buffer->elem_size;

    void* data;
    if (arena) {
        unsigned char* base = keel_chunk_mgr_alloc_bytes(arena, size + padding);
        if (!base) return 0;
        data = base + ((-(uintptr_t)base) & (alignment - 1));
    } else {
        data = typed_heap_alloc(size, alignment);
        if (!data) return 0;
    }
    if (buffer->len) memcpy(data, buffer->ptr, buffer->len * buffer->elem_size);
    if (!arena) typed_heap_free(buffer->ptr);
    buffer->ptr = data;
    buffer->cap = capacity;
    return 1;
}

void keel_typed_buf_set_len(int64_t handle, int64_t new_len) {
    typed_buf_t* buffer = typed_buf(handle);
    if (buffer && new_len >= 0 && (uint64_t)new_len <= buffer->cap) buffer->len = (size_t)new_len;
}

void keel_typed_buf_clear(int64_t handle) { keel_typed_buf_set_len(handle, 0); }

void keel_typed_buf_destroy(int64_t handle) {
    typed_buf_t* buffer = typed_buf(handle);
    if (!buffer || buffer->owner_arena) return;
    typed_heap_free(buffer->ptr);
    free(buffer);
}

int32_t keel_typed_buf_is_arena_backed(int64_t handle) {
    return handle && typed_buf(handle)->owner_arena != NULL;
}

int64_t keel_collection_words_create(int64_t count) {
    if (count < 0 || (uint64_t)count > SIZE_MAX / sizeof(keel_atomic_i64_t)) return 0;
    return (int64_t)(intptr_t)calloc((size_t)count, sizeof(keel_atomic_i64_t));
}

void keel_collection_words_destroy(int64_t address) {
    free((void*)(intptr_t)address);
}

int64_t keel_collection_word_load(int64_t address, int64_t index) {
    return keel_atomic_i64_load((const keel_atomic_i64_t*)(intptr_t)address + index, KEEL_MEM_RELAXED);
}

void keel_collection_word_store(int64_t address, int64_t index, int64_t value) {
    keel_atomic_i64_store((keel_atomic_i64_t*)(intptr_t)address + index, value, KEEL_MEM_RELAXED);
}

int64_t keel_map_control_create(int64_t capacity) {
    if (capacity <= 0 || (uint64_t)capacity > SIZE_MAX) return 0;
    return (int64_t)(intptr_t)calloc((size_t)capacity, sizeof(uint8_t));
}

void keel_map_control_destroy(int64_t control) {
    free((void*)(intptr_t)control);
}

int64_t keel_map_control_get(int64_t control, int64_t index) {
    return ((const uint8_t*)(intptr_t)control)[index];
}

void keel_map_control_set(int64_t control, int64_t index, int64_t state) {
    ((uint8_t*)(intptr_t)control)[index] = (uint8_t)state;
}

static int64_t signed_hash(uint64_t bits) {
    int64_t value;
    memcpy(&value, &bits, sizeof(value));
    return value;
}

int64_t keel_collection_hash_string(const char* text) {
    uint64_t hash = UINT64_C(14695981039346656037);
    for (const unsigned char* p = (const unsigned char*)text; *p; ++p) {
        hash = (hash ^ *p) * UINT64_C(1099511628211);
    }
    return signed_hash(hash);
}

int64_t keel_collection_mix_hash(int64_t hash) {
    uint64_t bits = (uint64_t)hash;
    bits = (bits ^ (bits >> 30)) * UINT64_C(0xbf58476d1ce4e5b9);
    bits = (bits ^ (bits >> 27)) * UINT64_C(0x94d049bb133111eb);
    return signed_hash(bits ^ (bits >> 31));
}
