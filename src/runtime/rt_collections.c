#if !defined(__wasm__) && !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200112L
#endif

#include "keel/runtime/rt_collections.h"
#include "keel/runtime/rt_mem.h"
#include "keel/runtime/rt_types.h"
#define KEEL_RT_WASM_INTERNAL
#include "keel/runtime/rt_wasm.h"
#include "keel/runtime/rt_audit_internal.h"
#if defined(__wasm__)
typedef KEEL_RT_ATOMIC(int64_t) collection_word_t;
#else
#include "keel/runtime/rt_coro.h"
#include "keel/runtime/rt_internal.h"

#include <stdlib.h>
#include <string.h>
#if defined(_WIN32)
#include <malloc.h>
#endif
typedef keel_atomic_i64_t collection_word_t;
#endif

static KEEL_RT_ATOMIC(uint64_t) audit_live_bytes;
static KEEL_RT_ATOMIC(int64_t) audit_live_handles;
static KEEL_RT_ATOMIC(uint64_t) audit_alloc_total;

/* 0 is disarmed, 1 records a hit, and larger values encode the countdown
 * plus two. One atomic transition records the hit and ends injection. */
static KEEL_RT_ATOMIC(uint64_t) audit_oom_state;

int64_t keel_rt_audit_live_bytes(void) {
    return (int64_t)keel_rt_atomic_load(&audit_live_bytes, memory_order_relaxed);
}

int64_t keel_rt_audit_live_handles(void) {
    return keel_rt_atomic_load(&audit_live_handles, memory_order_relaxed);
}

int64_t keel_rt_audit_alloc_total(void) {
    return (int64_t)keel_rt_atomic_load(&audit_alloc_total, memory_order_relaxed);
}

void keel_rt_audit_oom_arm(int64_t fail_after_allocs) {
    uint64_t countdown = fail_after_allocs > 0 ? (uint64_t)fail_after_allocs : 0;
    keel_rt_atomic_store(&audit_oom_state, countdown + 2, memory_order_release);
}

void keel_rt_audit_oom_disarm(void) {
    uint64_t state = keel_rt_atomic_load(&audit_oom_state, memory_order_relaxed);
    while (state >= 2 &&
           !keel_rt_atomic_cas_weak(&audit_oom_state, &state, 0,
                                    memory_order_acq_rel, memory_order_relaxed)) {}
}

int64_t keel_rt_audit_oom_hits(void) {
    return keel_rt_atomic_load(&audit_oom_state, memory_order_relaxed) == 1;
}

bool keel_rt_audit_allow_alloc(void) {
    keel_rt_atomic_add(&audit_alloc_total, 1, memory_order_relaxed);
    uint64_t state = keel_rt_atomic_load(&audit_oom_state, memory_order_relaxed);
    while (state >= 2) {
        if (keel_rt_atomic_cas_weak(&audit_oom_state, &state, state - 1,
                                    memory_order_acq_rel, memory_order_relaxed)) return state > 2;
    }
    return true;
}

void keel_rt_audit_resize(size_t old_size, size_t new_size) {
    keel_rt_atomic_add(&audit_live_bytes, (uint64_t)new_size - (uint64_t)old_size,
                       memory_order_relaxed);
}

void keel_rt_audit_change_handles(int delta) {
    keel_rt_atomic_add(&audit_live_handles, delta, memory_order_relaxed);
}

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

static int64_t bytes_create(int64_t capacity, void* arena) {
    if (capacity < 0 || (uint64_t)capacity > byte_limit()) return 0;
    bytes_t* buffer = arena ? keel_mem_scoped_alloc(arena, sizeof(*buffer), 16)
                            : keel_rt_audit_malloc(sizeof(*buffer));
    if (!buffer) return 0;
    *buffer = (bytes_t){.owner_arena = arena, .arena_backed = arena != NULL};
    if (capacity != 0) {
        buffer->ptr = arena ? keel_mem_scoped_alloc(arena, (size_t)capacity, 16)
                            : keel_rt_audit_malloc((size_t)capacity);
        if (!buffer->ptr) {
            if (!arena) keel_rt_audit_free(buffer, sizeof(*buffer));
            return 0;
        }
        buffer->cap = (size_t)capacity;
    }
    if (!arena) keel_rt_audit_change_handles(1);
    return (int64_t)(uintptr_t)buffer;
}

int64_t keel_bytes_create(int64_t capacity) {
    return bytes_create(capacity, scoped_arena());
}

int64_t keel_bytes_create_owned(int64_t capacity) {
    return bytes_create(capacity, NULL);
}

void keel_bytes_destroy(int64_t handle) {
    bytes_t* buffer = bytes(handle);
    if (!buffer || buffer->arena_backed) return;
    keel_rt_audit_free(buffer->ptr, buffer->cap);
    keel_rt_audit_free(buffer, sizeof(*buffer));
    keel_rt_audit_change_handles(-1);
}

int64_t keel_bytes_len(int64_t handle) { return (int64_t)bytes(handle)->len; }

int64_t keel_bytes_capacity(int64_t handle) { return (int64_t)bytes(handle)->cap; }

char* keel_bytes_data(int64_t handle) { return bytes(handle)->ptr; }

void keel_bytes_commit(int64_t handle, int64_t length) {
    bytes_t* buffer = bytes(handle);
    if (length < 0 || (uint64_t)length > buffer->cap) {
#if defined(__wasm__)
        keel_trap("byte buffer commit exceeds capacity");
#else
        abort();
#endif
    }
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
    char* data = buffer->arena_backed ? keel_mem_scoped_alloc(buffer->owner_arena, capacity, 16)
                                     : keel_rt_audit_realloc(buffer->ptr, buffer->cap, capacity);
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

/* Keep the mutable buffer ABI while copying into the destination scope. */
int64_t keel_bytes_evacuate(int64_t handle) {
    const bytes_t* source = bytes(handle);
    return bytes_copy(source->ptr, source->len);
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
    return !buffer->len ||
           (!memchr(buffer->ptr, 0, buffer->len) &&
            keel_utf8_validate((const uint8_t*)buffer->ptr, buffer->len));
}

const char* keel_bytes_to_str(int64_t handle) {
    if (!keel_bytes_valid_text(handle)) return NULL;
    const bytes_t* buffer = bytes(handle);
    if (!buffer->len) return "";
    if (buffer->len == SIZE_MAX) return NULL;
    if (!scoped_arena() && !keel_rt_audit_allow_alloc()) return NULL;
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
    uint32_t version;
    uint32_t iter_pin;
} typed_buf_t;

static typed_buf_t* typed_buf(int64_t handle) {
    return (typed_buf_t*)(intptr_t)handle;
}

static void* typed_heap_alloc(size_t size, size_t alignment) {
    if (alignment < sizeof(void*)) alignment = sizeof(void*);
    if (!keel_rt_audit_allow_alloc()) return NULL;
    void* data;
#if defined(_WIN32)
    data = _aligned_malloc(size, alignment);
#elif defined(__wasm__)
    data = keel_wasm_aligned_alloc(alignment, size);
#else
    if (posix_memalign(&data, alignment, size) != 0) return NULL;
#endif
    if (data) keel_rt_audit_resize(0, size);
    return data;
}

static void typed_heap_free(void* data, size_t size) {
    if (!data) return;
#if defined(_WIN32)
    _aligned_free(data);
#else
    free(data);
#endif
    keel_rt_audit_resize(size, 0);
}

int64_t keel_typed_buf_create(int64_t elem_size, int64_t elem_align, int64_t initial_cap) {
    if (elem_size <= 0 || (uint64_t)elem_size > byte_limit() || elem_align <= 0 ||
        (elem_align & (elem_align - 1)) != 0 || elem_size % elem_align != 0 || initial_cap < 0) {
        return 0;
    }

    void* arena = scoped_arena();
    typed_buf_t* buffer = arena ? keel_mem_scoped_alloc(arena, sizeof(*buffer), 16)
                               : keel_rt_audit_malloc(sizeof(*buffer));
    if (!buffer) return 0;
    *buffer = (typed_buf_t){.elem_size = (size_t)elem_size, .elem_align = (size_t)elem_align,
                            .owner_arena = arena};
    if (!arena) keel_rt_audit_change_handles(1);
    int64_t handle = (int64_t)(uintptr_t)buffer;
    if (!keel_typed_buf_reserve(handle, initial_cap)) {
        keel_typed_buf_destroy(handle);
        return 0;
    }
    return handle;
}

int64_t keel_typed_buf_data(int64_t handle) {
    return handle ? (int64_t)(uintptr_t)typed_buf(handle)->ptr : 0;
}

int64_t keel_typed_buf_len(int64_t handle) {
    return handle ? (int64_t)typed_buf(handle)->len : 0;
}

int64_t keel_typed_buf_cap(int64_t handle) {
    return handle ? (int64_t)typed_buf(handle)->cap : 0;
}

int64_t keel_typed_buf_reserve(int64_t handle, int64_t needed_cap) {
    typed_buf_t* buffer = typed_buf(handle);
    if (!buffer || needed_cap < 0 || !keel_collection_check_unpinned(buffer->iter_pin)) return 0;
    if ((uint64_t)needed_cap <= buffer->cap) return 1;

    void* arena = buffer->owner_arena;
    const size_t alignment = buffer->elem_align;
    const size_t max_cap = byte_limit() / buffer->elem_size;
    if ((uint64_t)needed_cap > max_cap) return 0;
    size_t capacity = (size_t)needed_cap;
    if (buffer->cap <= max_cap / 2 && capacity < buffer->cap * 2) capacity = buffer->cap * 2;
    const size_t size = capacity * buffer->elem_size;

    void* data;
    if (arena) {
        data = keel_mem_scoped_alloc(arena, size, alignment);
        if (!data) return 0;
    } else {
        data = typed_heap_alloc(size, alignment);
        if (!data) return 0;
    }
    if (buffer->len) memcpy(data, buffer->ptr, buffer->len * buffer->elem_size);
    if (!arena) typed_heap_free(buffer->ptr, buffer->cap * buffer->elem_size);
    buffer->ptr = data;
    buffer->cap = capacity;
    ++buffer->version;
    return 1;
}

void keel_typed_buf_set_len(int64_t handle, int64_t new_len) {
    typed_buf_t* buffer = typed_buf(handle);
    if (!buffer || new_len < 0 || (uint64_t)new_len > buffer->cap ||
        (size_t)new_len == buffer->len || !keel_collection_check_unpinned(buffer->iter_pin)) return;
    buffer->len = (size_t)new_len;
    ++buffer->version;
}

void keel_typed_buf_clear(int64_t handle) { keel_typed_buf_set_len(handle, 0); }

void keel_typed_buf_destroy(int64_t handle) {
    typed_buf_t* buffer = typed_buf(handle);
    if (!buffer || !keel_collection_check_unpinned(buffer->iter_pin)) return;
    if (buffer->owner_arena) return;
    typed_heap_free(buffer->ptr, buffer->cap * buffer->elem_size);
    keel_rt_audit_free(buffer, sizeof(*buffer));
    keel_rt_audit_change_handles(-1);
}

uint32_t keel_typed_buf_version(int64_t handle) {
    return handle ? typed_buf(handle)->version : 0;
}

void keel_typed_buf_check_version(int64_t handle, uint32_t expected) {
    keel_collection_check_version(keel_typed_buf_version(handle), expected);
}

void keel_typed_buf_iter_begin(int64_t handle) {
    if (handle) keel_collection_begin_pin(&typed_buf(handle)->iter_pin);
}

void keel_typed_buf_iter_end(int64_t handle) {
    if (handle) keel_collection_end_pin(&typed_buf(handle)->iter_pin);
}

int32_t keel_typed_buf_is_arena_backed(int64_t handle) {
    return handle && typed_buf(handle)->owner_arena != NULL;
}

/* These destroy ABIs receive only the address. Keep the allocation size in
 * a prefix that also preserves the alignment of the returned atomic words. */
typedef union {
    size_t size;
    collection_word_t alignment;
} raw_collection_header_t;

static int64_t raw_collection_create(uint64_t count, size_t stride) {
    if (count > (SIZE_MAX - sizeof(raw_collection_header_t)) / stride) return 0;
    const size_t size = sizeof(raw_collection_header_t) + (size_t)count * stride;
    raw_collection_header_t* header = keel_rt_audit_calloc(size);
    if (!header) return 0;
    header->size = size;
    keel_rt_audit_change_handles(1);
    return (int64_t)(uintptr_t)(header + 1);
}

static void raw_collection_destroy(int64_t address) {
    if (!address) return;
    raw_collection_header_t* header = (raw_collection_header_t*)(intptr_t)address - 1;
    keel_rt_audit_free(header, header->size);
    keel_rt_audit_change_handles(-1);
}

int64_t keel_collection_words_create(int64_t count) {
    return count < 0 ? 0 : raw_collection_create((uint64_t)count, sizeof(collection_word_t));
}

void keel_collection_words_destroy(int64_t address) {
    raw_collection_destroy(address);
}

int64_t keel_collection_word_load(int64_t address, int64_t index) {
    const collection_word_t* word = (const collection_word_t*)(intptr_t)address + index;
#if defined(__wasm__)
    return keel_rt_atomic_load(word, memory_order_relaxed);
#else
    return keel_atomic_i64_load(word, KEEL_MEM_RELAXED);
#endif
}

void keel_collection_word_store(int64_t address, int64_t index, int64_t value) {
    collection_word_t* word = (collection_word_t*)(intptr_t)address + index;
#if defined(__wasm__)
    keel_rt_atomic_store(word, value, memory_order_relaxed);
#else
    keel_atomic_i64_store(word, value, KEEL_MEM_RELAXED);
#endif
}

int64_t keel_map_control_create(int64_t capacity) {
    return capacity <= 0 ? 0 : raw_collection_create((uint64_t)capacity, sizeof(uint8_t));
}

void keel_map_control_destroy(int64_t control) {
    raw_collection_destroy(control);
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
