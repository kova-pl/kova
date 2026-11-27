#ifndef KEEL_RT_WASM_INTERNAL
#define KEEL_RT_WASM_INTERNAL
#endif
#include "keel/runtime/rt_wasm.h"

static bool wasm_stepping;

#if defined(__wasm__)
#include "keel/runtime/rt_stackless.h"
#define KEEL_WASM_EXPORT(name) __attribute__((export_name(#name)))
#else
#include <stdlib.h>
#define KEEL_WASM_EXPORT(name)
#endif

#if defined(__wasm__)
void* memcpy(void* dst, const void* src, size_t len) {
    uint8_t* to = dst;
    const uint8_t* from = src;
    for (size_t i = 0; i < len; ++i) to[i] = from[i];
    return dst;
}

void* memmove(void* dst, const void* src, size_t len) {
    uint8_t* to = dst;
    const uint8_t* from = src;
    if ((uintptr_t)to <= (uintptr_t)from) {
        for (size_t i = 0; i < len; ++i) to[i] = from[i];
    } else {
        while (len) {
            --len;
            to[len] = from[len];
        }
    }
    return dst;
}

void* memset(void* dst, int value, size_t len) {
    uint8_t* to = dst;
    for (size_t i = 0; i < len; ++i) to[i] = (uint8_t)value;
    return dst;
}

int memcmp(const void* lhs, const void* rhs, size_t len) {
    const uint8_t* a = lhs;
    const uint8_t* b = rhs;
    for (size_t i = 0; i < len; ++i) {
        if (a[i] != b[i]) return (int)a[i] - (int)b[i];
    }
    return 0;
}

void* memchr(const void* src, int value, size_t len) {
    const uint8_t* bytes = src;
    for (size_t i = 0; i < len; ++i) {
        if (bytes[i] == (uint8_t)value) return (void*)(bytes + i);
    }
    return NULL;
}

size_t strlen(const char* str) {
    const char* end = str;
    while (*end) ++end;
    return (size_t)(end - str);
}

int strcmp(const char* lhs, const char* rhs) {
    while (*lhs && *lhs == *rhs) {
        ++lhs;
        ++rhs;
    }
    return (unsigned char)*lhs - (unsigned char)*rhs;
}

#if defined(__SIZEOF_INT128__)
/* LLVM lowers checked i64 multiplication to a wide multiply on Wasm.
 * Compute the low 128 bits with four 32x32 products and two cross terms. */
__uint128_t __multi3(__uint128_t lhs, __uint128_t rhs) {
    const uint64_t a = (uint64_t)lhs, b = (uint64_t)rhs;
    const uint64_t low = (uint64_t)(uint32_t)a * (uint32_t)b;
    const uint64_t middle = (a >> 32) * (uint32_t)b + (low >> 32);
    const uint64_t carry = (uint64_t)(uint32_t)a * (b >> 32) + (uint32_t)middle;
    const uint64_t high = (a >> 32) * (b >> 32) + (middle >> 32) + (carry >> 32) +
        (uint64_t)(lhs >> 64) * b + a * (uint64_t)(rhs >> 64);
    return ((__uint128_t)high << 64) | (carry << 32) | (uint32_t)low;
}
#endif

enum { WASM_PAGE_SIZE = 65536 };
_Static_assert(WASM_PAGE_SIZE == KEEL_CHUNK_SIZE, "a chunk must fit one WASM page");

typedef struct wasm_page_span {
    struct wasm_page_span* next;
    size_t pages;
} wasm_page_span_t;

static keel_wasm_lock_t wasm_heap_lock;
static wasm_page_span_t* wasm_free_pages;

/* Called with the heap lock held. Pool misses grow by exactly one page.
 * Larger allocations can split recycled spans before growing memory. */
static void* wasm_take_pages(size_t pages) {
    wasm_page_span_t** link = &wasm_free_pages;
    while (*link && (*link)->pages < pages) link = &(*link)->next;
    if (*link) {
        wasm_page_span_t* span = *link;
        if (span->pages == pages) {
            *link = span->next;
        } else {
            span->pages -= pages;
            return (uint8_t*)span + span->pages * WASM_PAGE_SIZE;
        }
        return span;
    }
    size_t first_page = __builtin_wasm_memory_grow(0, pages);
    if (first_page == SIZE_MAX) return NULL;
    return (void*)(uintptr_t)(first_page * WASM_PAGE_SIZE);
}

static void wasm_return_pages(void* base, size_t pages) {
    wasm_page_span_t** link = &wasm_free_pages;
    wasm_page_span_t* previous = NULL;
    while (*link && (uintptr_t)*link < (uintptr_t)base) {
        previous = *link;
        link = &previous->next;
    }
    wasm_page_span_t* span = base;
    span->pages = pages;
    span->next = *link;
    *link = span;
    if (span->next && (uintptr_t)span->next - (uintptr_t)span == span->pages * WASM_PAGE_SIZE) {
        span->pages += span->next->pages;
        span->next = span->next->next;
    }
    if (previous && (uintptr_t)span - (uintptr_t)previous == previous->pages * WASM_PAGE_SIZE) {
        previous->pages += span->pages;
        previous->next = span->next;
    }
}

void* keel_wasm_acquire_pages(size_t pages) {
    keel_wasm_lock(&wasm_heap_lock);
    void* base = wasm_take_pages(pages);
    keel_wasm_unlock(&wasm_heap_lock);
    return base;
}

void keel_wasm_release_pages(void* base, size_t pages) {
    keel_wasm_lock(&wasm_heap_lock);
    wasm_return_pages(base, pages);
    keel_wasm_unlock(&wasm_heap_lock);
}

/* Small blocks come from a bump page and are recycled by size class. Large
 * blocks return their entire page span. The allocation header follows any
 * alignment padding and remembers the original block. */
enum {
    WASM_HEAP_ALIGN = 16,
    WASM_HEAP_FIRST_SHIFT = 5,
    WASM_HEAP_LAST_SHIFT = 15,
    WASM_HEAP_CLASS_COUNT = WASM_HEAP_LAST_SHIFT - WASM_HEAP_FIRST_SHIFT + 1,
};

typedef struct wasm_heap_block {
    struct wasm_heap_block* next;
} wasm_heap_block_t;

typedef struct {
    size_t offset;
    size_t index;
    size_t size;
} wasm_alloc_header_t;

#define WASM_ALLOC_HEADER_SIZE \
    ((sizeof(wasm_alloc_header_t) + WASM_HEAP_ALIGN - 1) & ~(size_t)(WASM_HEAP_ALIGN - 1))

static wasm_heap_block_t* wasm_heap_free[WASM_HEAP_CLASS_COUNT];
static uint8_t* wasm_heap_page;
static size_t wasm_heap_remaining;

static void* wasm_take_cell(size_t index) {
    wasm_heap_block_t* block = wasm_heap_free[index];
    if (block) {
        wasm_heap_free[index] = block->next;
        return block;
    }

    /* Align the cell within the page. Recycle any space skipped by a
     * size-class change into the largest cells that fit. */
    size_t cell_size = (size_t)1 << (WASM_HEAP_FIRST_SHIFT + index);
    size_t padding = wasm_heap_remaining & (cell_size - 1);
    while (padding) {
        size_t free_index = 0;
        size_t free_size = (size_t)1 << WASM_HEAP_FIRST_SHIFT;
        while ((wasm_heap_remaining & free_size) == 0) {
            free_size *= 2;
            ++free_index;
        }
        block = (void*)(wasm_heap_page + (WASM_PAGE_SIZE - wasm_heap_remaining));
        block->next = wasm_heap_free[free_index];
        wasm_heap_free[free_index] = block;
        wasm_heap_remaining -= free_size;
        padding -= free_size;
    }
    if (wasm_heap_remaining == 0) {
        wasm_heap_page = wasm_take_pages(1);
        if (!wasm_heap_page) return NULL;
        wasm_heap_remaining = WASM_PAGE_SIZE;
    }
    block = (void*)(wasm_heap_page + (WASM_PAGE_SIZE - wasm_heap_remaining));
    wasm_heap_remaining -= cell_size;
    return block;
}

void* keel_wasm_aligned_alloc(size_t alignment, size_t size) {
    if (alignment < WASM_HEAP_ALIGN) alignment = WASM_HEAP_ALIGN;
    if (size == 0) size = 1;
    /* Cells and page spans are already aligned to at least WASM_HEAP_ALIGN. */
    size_t overhead = WASM_ALLOC_HEADER_SIZE + (alignment - WASM_HEAP_ALIGN);
    if (size > SIZE_MAX - overhead) return NULL;
    size_t needed = size + overhead;
    size_t index = 0;
    size_t cell_size = (size_t)1 << WASM_HEAP_FIRST_SHIFT;
    while (cell_size < needed && index < WASM_HEAP_CLASS_COUNT) {
        cell_size *= 2;
        ++index;
    }

    keel_wasm_lock(&wasm_heap_lock);
    uint8_t* base;
    if (index < WASM_HEAP_CLASS_COUNT) {
        base = wasm_take_cell(index);
    } else {
        size_t pages = (needed - 1) / WASM_PAGE_SIZE + 1;
        base = pages <= SIZE_MAX / WASM_PAGE_SIZE ? wasm_take_pages(pages) : NULL;
        index += pages;
    }
    keel_wasm_unlock(&wasm_heap_lock);
    if (!base) return NULL;

    size_t offset = WASM_ALLOC_HEADER_SIZE;
    offset += (-(uintptr_t)(base + offset)) & (alignment - 1);
    wasm_alloc_header_t* header = (void*)(base + offset - sizeof(*header));
    *header = (wasm_alloc_header_t){offset, index, size};
    return base + offset;
}

void* malloc(size_t size) {
    return keel_wasm_aligned_alloc(WASM_HEAP_ALIGN, size);
}

void* calloc(size_t count, size_t size) {
    /* Include the header in the limit. A plain SIZE_MAX multiply-overflow
     * check lowers to a compiler-rt call on wasm64. */
    if (size && count > (SIZE_MAX - WASM_ALLOC_HEADER_SIZE) / size) return NULL;
    size_t bytes = count * size;
    void* ptr = malloc(bytes);
    return ptr ? memset(ptr, 0, bytes) : NULL;
}

void free(void* ptr) {
    if (!ptr) return;
    wasm_alloc_header_t* header = (wasm_alloc_header_t*)ptr - 1;
    size_t index = header->index;
    wasm_heap_block_t* block = (void*)((uint8_t*)ptr - header->offset);

    keel_wasm_lock(&wasm_heap_lock);
    if (index < WASM_HEAP_CLASS_COUNT) {
        block->next = wasm_heap_free[index];
        wasm_heap_free[index] = block;
    } else {
        wasm_return_pages(block, index - WASM_HEAP_CLASS_COUNT);
    }
    keel_wasm_unlock(&wasm_heap_lock);
}

void* realloc(void* ptr, size_t size) {
    if (!ptr) return malloc(size);
    if (size == 0) {
        free(ptr);
        return NULL;
    }
    size_t old_size = ((wasm_alloc_header_t*)ptr - 1)->size;
    if (size <= old_size) return ptr;
    void* copy = malloc(size);
    if (copy) {
        memcpy(copy, ptr, old_size);
        free(ptr);
    }
    return copy;
}

static KEEL_WASM_TLS keel_cleanup_node_t* wasm_cleanup_top;
static KEEL_WASM_TLS bool wasm_unwinding;
static KEEL_WASM_TLS bool wasm_canceling;
static KEEL_WASM_TLS keel_trap_info_t wasm_trap_info;
static KEEL_WASM_TLS char wasm_trap_message[256];

/* A stable execution identity for mutable island pins on the host thread. */
static KEEL_WASM_TLS struct keel_context_frame* wasm_context_frame;

struct keel_context_frame** keel_current_frame_slot(void) { return &wasm_context_frame; }

keel_cleanup_node_t* keel_cleanup_top(void) { return wasm_cleanup_top; }

void keel_cleanup_push(keel_cleanup_node_t* node, keel_cleanup_kind_t kind,
                       keel_cleanup_fn_t fn, void* ctx) {
    *node = (keel_cleanup_node_t){wasm_cleanup_top, fn, ctx, kind, 1};
    wasm_cleanup_top = node;
}

void keel_cleanup_pop(keel_cleanup_node_t* node) {
    if (!node || node != wasm_cleanup_top) keel_rt_fatal_trap("cleanup pop out of order");
    wasm_cleanup_top = node->prev;
    node->armed = 0;
}

void keel_cleanup_disarm(keel_cleanup_node_t* node) { node->armed = 0; }

#if UINTPTR_MAX == UINT32_MAX
/* Stage-1 KIR reserves 32 bytes for the cleanup header and uses i64
 * callback contexts. Store the original callback and context in the space
 * beyond the native wasm32 node. The capture payload still starts at 32. */
typedef struct {
    keel_cleanup_node_t node;
    void (*callback)(int64_t, keel_cleanup_reason_t);
    int64_t context;
} wasm_legacy_cleanup_t;
_Static_assert(sizeof(wasm_legacy_cleanup_t) == 32, "Stage-1 cleanup header size");

static void wasm_legacy_cleanup(void* raw, keel_cleanup_reason_t reason) {
    wasm_legacy_cleanup_t* cleanup = raw;
    cleanup->callback(cleanup->context, reason);
}

void keel_wasm_cleanup_push_legacy(wasm_legacy_cleanup_t* cleanup, keel_cleanup_kind_t kind,
                                   void (*callback)(int64_t, keel_cleanup_reason_t), int64_t context) {
    cleanup->callback = callback;
    cleanup->context = context;
    keel_cleanup_push(&cleanup->node, kind, callback ? wasm_legacy_cleanup : NULL, cleanup);
}
#endif

bool keel_task_is_canceled(void) { return wasm_canceling; }

void keel_cleanup_unwind_to(keel_cleanup_node_t* target, keel_cleanup_reason_t reason) {
    while (wasm_cleanup_top != target) {
        keel_cleanup_node_t* node = wasm_cleanup_top;
        if (!node) keel_rt_fatal_trap("cleanup mark is outside the current chain");
        bool armed = node->armed;
        keel_cleanup_pop(node);
        if (armed && node->fn &&
            (node->kind != KEEL_CLEANUP_KIND_ERRDEFER || reason != KEEL_CLEANUP_NORMAL)) {
            node->fn(node->ctx, reason);
        }
    }
}

static _Noreturn void wasm_trap(keel_trap_kind_t kind, const char* msg) {
    if (!wasm_unwinding) {
        wasm_unwinding = true;
        size_t len = 0;
        if (msg) {
            while (len + 1 < sizeof(wasm_trap_message) && msg[len]) ++len;
            memmove(wasm_trap_message, msg, len);
        }
        wasm_trap_message[len] = '\0';
        wasm_trap_info = (keel_trap_info_t){.kind = kind, .message = wasm_trap_message};
        keel_cleanup_unwind_to(NULL, KEEL_CLEANUP_TRAP);
    }
    // A cleanup can trap while unwinding. Drop the remaining links before
    // returning to a host that may drive other, detached coroutines.
    wasm_cleanup_top = NULL;
    keel_wasm_swap_frame_head(NULL);
    wasm_unwinding = false;
    wasm_canceling = false;
    wasm_stepping = false;
    __builtin_trap();
}

void keel_trap_with_kind(keel_trap_kind_t kind, const char* msg) { wasm_trap(kind, msg); }
void keel_trap(const char* msg) { wasm_trap(KEEL_TRAP_KIND_RUNTIME, msg); }
void keel_rt_fatal_trap(const char* msg) { keel_trap(msg); }

void keel_assert_eq(int64_t lhs, int64_t rhs) {
    if (lhs != rhs) keel_trap("assertion failed");
}

KEEL_WASM_EXPORT(keel_wasm_last_trap_kind)
int32_t keel_wasm_last_trap_kind(void) {
    return wasm_trap_info.message ? (int32_t)wasm_trap_info.kind : -1;
}

KEEL_WASM_EXPORT(keel_wasm_last_trap_message)
const char* keel_wasm_last_trap_message(void) {
    return wasm_trap_info.message;
}

/* Track active scopes through the cleanup chain so unwinding restores the
 * previous arena automatically. Explicit evidence nodes live in the caller. */
static void wasm_mem_scope_end(void* ctx, keel_cleanup_reason_t reason) {
    (void)ctx;
    (void)reason;
}

typedef struct {
    keel_cleanup_node_t cleanup;
    void* arena;
} wasm_legacy_mem_scope_t;

static void wasm_legacy_mem_scope_end(void* ctx, keel_cleanup_reason_t reason) {
    (void)reason;
    free(ctx);
}

static keel_cleanup_node_t* wasm_mem_scope(void) {
    for (keel_cleanup_node_t* node = wasm_cleanup_top; node; node = node->prev) {
        if (node->fn == wasm_mem_scope_end || node->fn == wasm_legacy_mem_scope_end) return node;
    }
    return NULL;
}

void* keel_mem_current(void) {
    keel_cleanup_node_t* node = wasm_mem_scope();
    if (!node) return NULL;
    if (node->fn == wasm_mem_scope_end) return ((keel_evidence_frame_t*)node->ctx)->payload;
    return ((wasm_legacy_mem_scope_t*)node->ctx)->arena;
}

void keel_evidence_mem_push(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup, void* mgr) {
    *frame = (keel_evidence_frame_t){.payload = mgr};
    keel_cleanup_push(cleanup, KEEL_CLEANUP_KIND_EVIDENCE, wasm_mem_scope_end, frame);
}

static void wasm_remove_scope(keel_cleanup_node_t* scope) {
    keel_cleanup_node_t** link = &wasm_cleanup_top;
    while (*link && *link != scope) link = &(*link)->prev;
    if (!*link) keel_trap("evidence scope is outside the current cleanup chain");
    *link = scope->prev;
    scope->armed = 0;
}

void keel_evidence_mem_pop(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup) {
    if (!cleanup || cleanup != wasm_mem_scope() || cleanup->ctx != frame || cleanup->fn != wasm_mem_scope_end) {
        keel_rt_fatal_trap("memory evidence pop out of order");
    }
    wasm_remove_scope(cleanup);
}

void keel_mem_push(void* mgr) {
    wasm_legacy_mem_scope_t* scope = malloc(sizeof(*scope));
    if (!scope) keel_rt_fatal_trap("memory scope allocation failed");
    scope->arena = mgr;
    keel_cleanup_push(&scope->cleanup, KEEL_CLEANUP_KIND_EVIDENCE, wasm_legacy_mem_scope_end, scope);
}

void keel_mem_pop(void) {
    keel_cleanup_node_t* node = wasm_mem_scope();
    if (!node || node->fn != wasm_legacy_mem_scope_end) return;
    wasm_remove_scope(node);
    free(node->ctx);
}

keel_chunk_mgr_t* keel_mem_scoped_arena(void) { return keel_mem_current(); }
bool keel_mem_has_scoped_arena(void) { return keel_mem_current() != NULL; }

typedef struct {
    uint64_t type_id;
    const void* value;
} wasm_ctx_entry_t;

static void wasm_ctx_scope_end(void* ctx, keel_cleanup_reason_t reason) {
    (void)ctx;
    (void)reason;
}

void keel_evidence_ctx_push(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup,
                            wasm_ctx_entry_t* entry) {
    *frame = (keel_evidence_frame_t){.payload = entry};
    keel_cleanup_push(cleanup, KEEL_CLEANUP_KIND_EVIDENCE, wasm_ctx_scope_end, frame);
}

void keel_evidence_ctx_pop(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup) {
    if (!cleanup || cleanup->ctx != frame || cleanup->fn != wasm_ctx_scope_end)
        keel_trap("invalid context evidence scope");
    wasm_remove_scope(cleanup);
}

const void* keel_ctx_get(uint64_t type_id) {
    for (keel_cleanup_node_t* node = wasm_cleanup_top; node; node = node->prev) {
        if (node->fn != wasm_ctx_scope_end) continue;
        const keel_evidence_frame_t* frame = node->ctx;
        const wasm_ctx_entry_t* entry = frame->payload;
        if (entry->type_id == type_id) return entry->value;
    }
    return NULL;
}

int64_t keel_wasm_stack_address(uint64_t type_id) {
    const void* address = keel_ctx_get(type_id);
    if (!address) keel_trap("missing Wasm stack evidence");
    return (int64_t)(uintptr_t)address;
}

void* keel_arena_create(int64_t capacity) {
    keel_chunk_mgr_t* arena = keel_chunk_mgr_create(capacity > 0 ? capacity : KEEL_CHUNK_SIZE);
    if (!arena) keel_trap("out of memory creating 64KB chunk MemManager");
    return arena;
}

void keel_arena_destroy(void* arena) { keel_chunk_mgr_dispose(arena); }

int64_t keel_arena_used(void* arena) { return keel_chunk_mgr_stats(arena).used_bytes; }

int64_t keel_arena_live(void* arena) { return keel_chunk_mgr_stats(arena).live_objects; }

void* keel_arena_alloc(void* arena, int64_t size) {
    static keel_chunk_mgr_t* root;
    if (size <= 0) size = 8;
    if ((uint64_t)size > SIZE_MAX) keel_trap("MemManager allocation too large");
    if (!arena) arena = keel_mem_current();
    if (!arena) {
        if (!root) root = keel_arena_create(INT64_MAX);
        arena = root;
    }
    void* ptr = keel_chunk_mgr_alloc_bytes(arena, (size_t)size);
    if (!ptr) keel_trap("MemManager allocation failed");
    return ptr;
}

void* keel_chunk_mgr_alloc_aligned(keel_chunk_mgr_t* arena, size_t size, size_t alignment) {
    if (size == 0) size = 8;
    if ((alignment & (alignment - 1)) != 0) keel_trap("invalid scoped allocation alignment");
    if (alignment <= WASM_HEAP_ALIGN) return keel_chunk_mgr_alloc_bytes(arena, size);
    const size_t padding = alignment - WASM_HEAP_ALIGN;
    if (size > SIZE_MAX - padding) return NULL;
    uint8_t* base = keel_chunk_mgr_alloc_bytes(arena, size + padding);
    return base ? base + ((-(uintptr_t)base) & (alignment - 1)) : NULL;
}

void* keel_mem_scoped_alloc(void* arena, size_t size, size_t alignment) {
    return arena ? keel_chunk_mgr_alloc_aligned(arena, size, alignment) : NULL;
}

char* keel_rt_alloc_cstr(size_t len) {
    if (len == SIZE_MAX) return NULL;
    keel_chunk_mgr_t* arena = keel_mem_scoped_arena();
    return arena ? keel_chunk_mgr_alloc_bytes(arena, len + 1) : malloc(len + 1);
}
#endif

enum { WASM_WAKER_CAP = 256, WASM_WAKER_MASK = WASM_WAKER_CAP - 1 };

typedef struct {
    void* frame;
    void (*resume)(void*);
#if defined(__wasm__)
    keel_cleanup_node_t* cleanup;
    keel_async_frame_hdr_t* frame_head;
#endif
    uint32_t id;
    bool ready;
} wasm_waker_t;

static wasm_waker_t wasm_wakers[WASM_WAKER_CAP];
static unsigned wasm_next_waker;
static uint8_t wasm_ready[WASM_WAKER_CAP];
static unsigned wasm_ready_head;
static unsigned wasm_ready_count;

KEEL_WASM_EXPORT(keel_wasm_register_waker)
uint32_t keel_wasm_register_waker(void* async_frame, void (*resume_fn)(void*)) {
    if (!resume_fn) return 0;
    for (unsigned i = 0; i < WASM_WAKER_CAP; ++i) {
        unsigned index = (wasm_next_waker + i) & WASM_WAKER_MASK;
        wasm_waker_t* waker = &wasm_wakers[index];
        /* The low bits locate the slot. Each reuse advances the generation.
         * Retire the slot before wrapping so an old host ID stays stale. */
        if (waker->resume || waker->id > UINT32_MAX - WASM_WAKER_CAP) continue;
        uint32_t generation = (waker->id & ~(uint32_t)WASM_WAKER_MASK) + WASM_WAKER_CAP;
        *waker = (wasm_waker_t){.frame = async_frame, .resume = resume_fn, .id = generation | index};
#if defined(__wasm__)
        waker->cleanup = wasm_cleanup_top;
        wasm_cleanup_top = NULL;
        waker->frame_head = keel_wasm_swap_frame_head(NULL);
#endif
        wasm_next_waker = (index + 1) & WASM_WAKER_MASK;
        return waker->id;
    }
    return 0;
}

KEEL_WASM_EXPORT(keel_wasm_wake)
void keel_wasm_wake(uint32_t waker_id) {
    unsigned index = waker_id & WASM_WAKER_MASK;
    wasm_waker_t* waker = &wasm_wakers[index];
    if (waker->id != waker_id || !waker->resume || waker->ready) return;
    waker->ready = true;
    wasm_ready[(wasm_ready_head + wasm_ready_count) & WASM_WAKER_MASK] = (uint8_t)index;
    ++wasm_ready_count;
}

#if defined(__wasm__)
void keel_wasm_cancel_waker(uint32_t id, void (*resume)(void*)) {
    wasm_waker_t* entry = &wasm_wakers[id & WASM_WAKER_MASK];
    if (entry->id != id || entry->resume != resume || entry->ready) return;
    const wasm_waker_t waker = *entry;
    *entry = (wasm_waker_t){.id = id};
    keel_cleanup_node_t* host_cleanup = wasm_cleanup_top;
    keel_async_frame_hdr_t* host_frame = keel_wasm_swap_frame_head(waker.frame_head);
    wasm_cleanup_top = waker.cleanup;
    wasm_canceling = true;
    keel_cleanup_unwind_to(NULL, KEEL_CLEANUP_CANCEL);
    wasm_canceling = false;
    keel_wasm_swap_frame_head(host_frame);
    wasm_cleanup_top = host_cleanup;
}
#endif

KEEL_WASM_EXPORT(keel_wasm_step)
uint32_t keel_wasm_step(void) {
    if (wasm_stepping) return 0;
    wasm_stepping = true;
    unsigned count = wasm_ready_count;
    for (unsigned i = 0; i < count; ++i) {
        unsigned index = wasm_ready[wasm_ready_head];
        wasm_ready_head = (wasm_ready_head + 1) & WASM_WAKER_MASK;
        --wasm_ready_count;
        wasm_waker_t* entry = &wasm_wakers[index];
        wasm_waker_t waker = *entry;
        *entry = (wasm_waker_t){.id = waker.id};

#if defined(__wasm__)
        keel_cleanup_node_t* host_cleanup = wasm_cleanup_top;
        wasm_cleanup_top = waker.cleanup;
        keel_async_frame_hdr_t* host_frame = keel_wasm_swap_frame_head(waker.frame_head);
#endif
        waker.resume(waker.frame);
#if defined(__wasm__)
        keel_wasm_swap_frame_head(host_frame);
        wasm_cleanup_top = host_cleanup;
#endif
    }
    wasm_stepping = false;
    return count;
}

KEEL_WASM_EXPORT(keel_wasm_alloc_bytes)
void* keel_wasm_alloc_bytes(size_t len) { return malloc(len ? len : 1); }

KEEL_WASM_EXPORT(keel_wasm_free_bytes)
void keel_wasm_free_bytes(void* ptr) { free(ptr); }
