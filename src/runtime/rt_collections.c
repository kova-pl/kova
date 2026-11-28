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

KEEL_WASM_ABI bool keel_collection_check_unpinned(uint32_t pin) {
    if (!pin) return true;
    keel_trap(KEEL_RT_TRAP_TEXT("collection mutation while iterator is pinned"));
    return false;
}

KEEL_WASM_ABI void keel_collection_begin_pin(uint32_t* pin) {
    if (*pin == UINT32_MAX) {
        keel_trap(KEEL_RT_TRAP_TEXT("collection iterator pin overflow"));
        return;
    }
    ++*pin;
}

KEEL_WASM_ABI void keel_collection_end_pin(uint32_t* pin) {
    if (!*pin) {
        keel_trap(KEEL_RT_TRAP_TEXT("collection iterator is not pinned"));
        return;
    }
    --*pin;
}

KEEL_WASM_ABI void keel_collection_check_version(uint32_t version, uint32_t expected) {
    if (version != expected) keel_trap(KEEL_RT_TRAP_TEXT("collection changed during iteration"));
}

static size_t byte_limit(void) {
    return SIZE_MAX < INT64_MAX ? SIZE_MAX : (size_t)INT64_MAX;
}

static void* scoped_arena(void) {
    return keel_mem_has_scoped_arena() ? keel_mem_current() : NULL;
}

typedef struct {
    /* Vec loads these words inline on both native and Wasm targets. */
    int64_t data;
    int64_t len;
    size_t cap;
    size_t elem_size;
    size_t elem_align;
    void* owner_arena;
    size_t embedded_bytes;
    uint32_t version;
    uint32_t iter_pin;
} typed_buf_t;

_Static_assert(offsetof(typed_buf_t, data) == 0, "Vec data word");
_Static_assert(offsetof(typed_buf_t, len) == sizeof(int64_t), "Vec length word");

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

static void typed_buf_free_data(typed_buf_t* buffer) {
    uintptr_t address = (uintptr_t)buffer->data;
    if (address - (uintptr_t)(buffer + 1) >= buffer->embedded_bytes)
        typed_heap_free((void*)address, buffer->cap * buffer->elem_size);
}

static int64_t typed_buf_create(int64_t elem_size, int64_t elem_align, int64_t initial_cap,
                                void* arena) {
    if (elem_size <= 0 || (uint64_t)elem_size > byte_limit() || elem_align <= 0 ||
        (elem_align & (elem_align - 1)) != 0 || elem_size % elem_align != 0 || initial_cap < 0) {
        return 0;
    }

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

KEEL_WASM_ABI int64_t keel_typed_buf_create(int64_t elem_size, int64_t elem_align, int64_t initial_cap) {
    return typed_buf_create(elem_size, elem_align, initial_cap, scoped_arena());
}

KEEL_WASM_ABI int64_t keel_typed_buf_create_owned(int64_t elem_size, int64_t elem_align, int64_t initial_cap) {
    return typed_buf_create(elem_size, elem_align, initial_cap, NULL);
}

KEEL_WASM_ABI int64_t keel_typed_buf_clone_owned(int64_t handle) {
    const typed_buf_t* source = typed_buf(handle);
    if (!source) return 0;
    if (!source->len) return typed_buf_create(source->elem_size, source->elem_align, 0, NULL);

    /* Keep the header stable across growth. The initial data lives in the
     * same allocation and is reclaimed with the header. */
    const size_t bytes = (size_t)source->len * source->elem_size;
    const size_t mask = source->elem_align - 1;
    const size_t padding = source->elem_align > _Alignof(typed_buf_t) ? mask : 0;
    if (bytes > SIZE_MAX - sizeof(typed_buf_t) - padding) return 0;
    const size_t embedded = bytes + padding;
    typed_buf_t* target = keel_rt_audit_malloc(sizeof(*target) + embedded);
    if (!target) return 0;
    const uintptr_t start = (uintptr_t)(target + 1);
    const uintptr_t data = start + (-start & mask);
    *target = (typed_buf_t){
        .data = (int64_t)data, .len = source->len, .cap = (size_t)source->len,
        .elem_size = source->elem_size, .elem_align = source->elem_align,
        .embedded_bytes = embedded,
    };
    memcpy((void*)data, (const void*)(uintptr_t)source->data, bytes);
    keel_rt_audit_change_handles(1);
    return (int64_t)(uintptr_t)target;
}

KEEL_WASM_ABI int64_t keel_typed_buf_data(int64_t handle) {
    return handle ? typed_buf(handle)->data : 0;
}

KEEL_WASM_ABI int64_t keel_typed_buf_len(int64_t handle) {
    return handle ? typed_buf(handle)->len : 0;
}

KEEL_WASM_ABI int64_t keel_typed_buf_cap(int64_t handle) {
    return handle ? (int64_t)typed_buf(handle)->cap : 0;
}

KEEL_WASM_ABI int64_t keel_typed_buf_reserve(int64_t handle, int64_t needed_cap) {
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
    void* old_data = (void*)(uintptr_t)buffer->data;
    if (buffer->len) memcpy(data, old_data, (size_t)buffer->len * buffer->elem_size);
    if (!arena) typed_buf_free_data(buffer);
    buffer->data = (int64_t)(uintptr_t)data;
    buffer->cap = capacity;
    ++buffer->version;
    return 1;
}

KEEL_WASM_ABI void keel_typed_buf_set_len(int64_t handle, int64_t new_len) {
    typed_buf_t* buffer = typed_buf(handle);
    if (!buffer || new_len < 0 || (uint64_t)new_len > buffer->cap ||
        new_len == buffer->len || !keel_collection_check_unpinned(buffer->iter_pin)) return;
    buffer->len = new_len;
    ++buffer->version;
}

KEEL_WASM_ABI void keel_typed_buf_clear(int64_t handle) { keel_typed_buf_set_len(handle, 0); }

KEEL_WASM_ABI void keel_typed_buf_destroy(int64_t handle) {
    typed_buf_t* buffer = typed_buf(handle);
    if (!buffer || !keel_collection_check_unpinned(buffer->iter_pin)) return;
    if (buffer->owner_arena) return;
    typed_buf_free_data(buffer);
    keel_rt_audit_free(buffer, sizeof(*buffer) + buffer->embedded_bytes);
    keel_rt_audit_change_handles(-1);
}

KEEL_WASM_ABI uint32_t keel_typed_buf_version(int64_t handle) {
    return handle ? typed_buf(handle)->version : 0;
}

KEEL_WASM_ABI void keel_typed_buf_check_version(int64_t handle, uint32_t expected) {
    keel_collection_check_version(keel_typed_buf_version(handle), expected);
}

KEEL_WASM_ABI void keel_typed_buf_iter_begin(int64_t handle) {
    if (handle) keel_collection_begin_pin(&typed_buf(handle)->iter_pin);
}

KEEL_WASM_ABI void keel_typed_buf_iter_end(int64_t handle) {
    if (handle) keel_collection_end_pin(&typed_buf(handle)->iter_pin);
}

KEEL_WASM_ABI int32_t keel_typed_buf_is_arena_backed(int64_t handle) {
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

KEEL_WASM_ABI int64_t keel_collection_words_create(int64_t count) {
    return count < 0 ? 0 : raw_collection_create((uint64_t)count, sizeof(collection_word_t));
}

KEEL_WASM_ABI void keel_collection_words_destroy(int64_t address) {
    raw_collection_destroy(address);
}

KEEL_WASM_ABI int64_t keel_collection_word_load(int64_t address, int64_t index) {
    const collection_word_t* word = (const collection_word_t*)(intptr_t)address + index;
#if defined(__wasm__)
    return keel_rt_atomic_load(word, memory_order_relaxed);
#else
    return keel_atomic_i64_load(word, KEEL_MEM_RELAXED);
#endif
}

KEEL_WASM_ABI void keel_collection_word_store(int64_t address, int64_t index, int64_t value) {
    collection_word_t* word = (collection_word_t*)(intptr_t)address + index;
#if defined(__wasm__)
    keel_rt_atomic_store(word, value, memory_order_relaxed);
#else
    keel_atomic_i64_store(word, value, KEEL_MEM_RELAXED);
#endif
}

#if !defined(KEEL_WASM_MINIMAL)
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
#endif

static int64_t signed_hash(uint64_t bits) {
    int64_t value;
    memcpy(&value, &bits, sizeof(value));
    return value;
}

KEEL_WASM_ABI int64_t keel_collection_hash_string(const char* text) {
    uint64_t hash = UINT64_C(14695981039346656037);
    for (const unsigned char* p = (const unsigned char*)text; *p; ++p) {
        hash = (hash ^ *p) * UINT64_C(1099511628211);
    }
    return signed_hash(hash);
}

KEEL_WASM_ABI int64_t keel_collection_mix_hash(int64_t hash) {
    uint64_t bits = (uint64_t)hash;
    bits = (bits ^ (bits >> 30)) * UINT64_C(0xbf58476d1ce4e5b9);
    bits = (bits ^ (bits >> 27)) * UINT64_C(0x94d049bb133111eb);
    return signed_hash(bits ^ (bits >> 31));
}
