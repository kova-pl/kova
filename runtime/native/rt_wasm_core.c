#include "rt_wasm_internal.h"

#if defined(__wasm__)
#include "keel/runtime/rt_stackless.h"
#else
#include <stdlib.h>
#endif

#if defined(__wasm__)
#if !defined(__wasm_bulk_memory__)
static void copy_forward(uint8_t* to, const uint8_t* from, size_t len) {
    for (size_t i = 0; i < len; ++i) to[i] = from[i];
}
#endif

/* Clang lowers these builtins to Wasm instructions with bulk memory enabled. */
KEEL_WASM_ABI void* memcpy(void* dst, const void* src, size_t len) {
#if defined(__wasm_bulk_memory__)
    __builtin_memcpy(dst, src, len);
#else
    copy_forward(dst, src, len);
#endif
    return dst;
}

KEEL_WASM_ABI void* memmove(void* dst, const void* src, size_t len) {
#if defined(__wasm_bulk_memory__)
    __builtin_memmove(dst, src, len);
#else
    uint8_t* to = dst;
    const uint8_t* from = src;
    if ((uintptr_t)to <= (uintptr_t)from) {
        copy_forward(to, from, len);
    } else {
        while (len) {
            --len;
            to[len] = from[len];
        }
    }
#endif
    return dst;
}

KEEL_WASM_ABI void* memset(void* dst, int value, size_t len) {
#if defined(__wasm_bulk_memory__)
    __builtin_memset(dst, value, len);
#else
    uint8_t* to = dst;
    for (size_t i = 0; i < len; ++i) to[i] = (uint8_t)value;
#endif
    return dst;
}

KEEL_WASM_ABI int memcmp(const void* lhs, const void* rhs, size_t len) {
    const uint8_t* a = lhs;
    const uint8_t* b = rhs;
    for (size_t i = 0; i < len; ++i) {
        if (a[i] != b[i]) return (int)a[i] - (int)b[i];
    }
    return 0;
}

KEEL_WASM_ABI void* memchr(const void* src, int value, size_t len) {
    const uint8_t* bytes = src;
    for (size_t i = 0; i < len; ++i) {
        if (bytes[i] == (uint8_t)value) return (void*)(bytes + i);
    }
    return NULL;
}

KEEL_WASM_ABI size_t strlen(const char* str) {
    const char* end = str;
    while (*end) ++end;
    return (size_t)(end - str);
}

KEEL_WASM_ABI int strcmp(const char* lhs, const char* rhs) {
    while (*lhs && *lhs == *rhs) {
        ++lhs;
        ++rhs;
    }
    return (unsigned char)*lhs - (unsigned char)*rhs;
}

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
        const size_t remaining = span->pages - pages;
        if (remaining) span->pages = remaining;
        else *link = span->next;
        return (uint8_t*)span + remaining * WASM_PAGE_SIZE;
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

KEEL_WASM_ABI void* keel_wasm_acquire_pages(size_t pages) {
    keel_wasm_lock(&wasm_heap_lock);
    void* base = wasm_take_pages(pages);
    keel_wasm_unlock(&wasm_heap_lock);
    return base;
}

KEEL_WASM_ABI void keel_wasm_release_pages(void* base, size_t pages) {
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

KEEL_WASM_ABI void* keel_wasm_aligned_alloc(size_t alignment, size_t size) {
    if (alignment == 0 || (alignment & (alignment - 1)) != 0) return NULL;
    if (alignment < WASM_HEAP_ALIGN) alignment = WASM_HEAP_ALIGN;
    if (size == 0) size = 1;
    /* Cells and page spans are already aligned to at least WASM_HEAP_ALIGN. */
    size_t align_pad = alignment - WASM_HEAP_ALIGN;
    if (align_pad > SIZE_MAX - WASM_ALLOC_HEADER_SIZE) return NULL;
    size_t overhead = WASM_ALLOC_HEADER_SIZE + align_pad;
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

KEEL_WASM_ABI void* malloc(size_t size) { return keel_wasm_aligned_alloc(WASM_HEAP_ALIGN, size); }

KEEL_WASM_ABI void* calloc(size_t count, size_t size) {
    /* Include the header in the limit. A plain SIZE_MAX multiply-overflow
     * check lowers to a compiler-rt call on wasm64. */
    if (size && count > (SIZE_MAX - WASM_ALLOC_HEADER_SIZE) / size) return NULL;
    size_t bytes = count * size;
    void* ptr = malloc(bytes);
    return ptr ? memset(ptr, 0, bytes) : NULL;
}

KEEL_WASM_ABI void free(void* ptr) {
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

KEEL_WASM_ABI void* realloc(void* ptr, size_t size) {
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

KEEL_WASM_TLS keel_cleanup_node_t* keel_wasm_cleanup_chain;
KEEL_WASM_TLS bool keel_wasm_stepping;
static KEEL_WASM_TLS bool wasm_unwinding;
KEEL_WASM_TLS bool keel_wasm_canceling;
static KEEL_WASM_TLS int32_t wasm_trap_kind = -1;
static KEEL_WASM_TLS char wasm_trap_message[256];

/* A stable execution identity for mutable island pins on the host thread. */
static KEEL_WASM_TLS struct keel_context_frame* wasm_context_frame;

KEEL_WASM_ABI struct keel_context_frame** keel_current_frame_slot(void) { return &wasm_context_frame; }

KEEL_WASM_ABI keel_cleanup_node_t* keel_cleanup_top(void) { return keel_wasm_cleanup_chain; }

KEEL_WASM_ABI void keel_cleanup_push(keel_cleanup_node_t* node, keel_cleanup_kind_t kind,
                       keel_cleanup_fn_t fn, void* ctx) {
    *node = (keel_cleanup_node_t){keel_wasm_cleanup_chain, fn, ctx, kind, 1};
    keel_wasm_cleanup_chain = node;
}

KEEL_WASM_ABI void keel_cleanup_register_owned(keel_cleanup_node_t* node, keel_cleanup_fn_t fn, void* owner) {
    keel_cleanup_push(node, KEEL_CLEANUP_KIND_USING, fn, owner);
}

KEEL_WASM_ABI void keel_cleanup_remove(keel_cleanup_node_t* node) {
    keel_cleanup_node_t** link = &keel_wasm_cleanup_chain;
    while (*link && *link != node) link = &(*link)->prev;
    if (!*link) keel_rt_fatal_trap(KEEL_RT_TRAP_TEXT("cleanup node is outside the current chain"));
    *link = node->prev;
    node->armed = 0;
}

KEEL_WASM_ABI void keel_cleanup_pop(keel_cleanup_node_t* node) {
    if (!node || node != keel_wasm_cleanup_chain) keel_rt_fatal_trap(KEEL_RT_TRAP_TEXT("cleanup pop out of order"));
    keel_wasm_cleanup_chain = node->prev;
    node->armed = 0;
}

KEEL_WASM_ABI void keel_cleanup_disarm(keel_cleanup_node_t* node) { node->armed = 0; }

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

KEEL_WASM_ABI void keel_wasm_cleanup_push_legacy(wasm_legacy_cleanup_t* cleanup, keel_cleanup_kind_t kind,
                                   void (*callback)(int64_t, keel_cleanup_reason_t), int64_t context) {
    cleanup->callback = callback;
    cleanup->context = context;
    keel_cleanup_push(&cleanup->node, kind, callback ? wasm_legacy_cleanup : NULL, cleanup);
}
#endif

KEEL_WASM_ABI bool keel_task_is_canceled(void) { return keel_wasm_canceling; }
KEEL_WASM_ABI bool keel_task_is_cancelled(void) { return keel_task_is_canceled(); }

KEEL_WASM_ABI void keel_cleanup_unwind_to(keel_cleanup_node_t* target, keel_cleanup_reason_t reason) {
    while (keel_wasm_cleanup_chain != target) {
        keel_cleanup_node_t* node = keel_wasm_cleanup_chain;
        if (!node) keel_rt_fatal_trap(KEEL_RT_TRAP_TEXT("cleanup mark is outside the current chain"));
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
        wasm_trap_kind = (int32_t)kind;
        keel_cleanup_unwind_to(NULL, KEEL_CLEANUP_TRAP);
    }
    // A cleanup can trap while unwinding. Drop the remaining links before
    // returning to a host that may drive other, detached coroutines.
    keel_wasm_cleanup_chain = NULL;
    keel_wasm_swap_frame_head(NULL);
    wasm_unwinding = false;
    keel_wasm_canceling = false;
    keel_wasm_stepping = false;
    __builtin_trap();
}

KEEL_WASM_ABI void keel_trap_with_kind(keel_trap_kind_t kind, const char* msg) { wasm_trap(kind, msg); }
KEEL_WASM_ABI void keel_trap(const char* msg) { wasm_trap(KEEL_TRAP_KIND_RUNTIME, msg); }
KEEL_WASM_ABI void keel_rt_fatal_trap(const char* msg) { keel_trap(msg); }

KEEL_WASM_ABI void keel_test_set_current(const char* name) { (void)name; }
KEEL_WASM_ABI void keel_assert_eq(int64_t lhs, int64_t rhs) { if (lhs != rhs) keel_trap("assertion failed"); }
KEEL_WASM_ABI void keel_assert_eq_i64(const char* loc, const char* ctx, int64_t a, int64_t b) { (void)ctx; if (a != b) keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, (loc && loc[0]) ? loc : "assertion failed"); }
KEEL_WASM_ABI void keel_assert_eq_u64(const char* loc, const char* ctx, uint64_t a, uint64_t b) { (void)ctx; if (a != b) keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, (loc && loc[0]) ? loc : "assertion failed"); }
KEEL_WASM_ABI void keel_assert_eq_f64(const char* loc, const char* ctx, double a, double b) { (void)ctx; if (!(a == b)) keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, (loc && loc[0]) ? loc : "assertion failed"); }
KEEL_WASM_ABI void keel_assert_eq_bool(const char* loc, const char* ctx, bool a, bool b) { (void)ctx; if (a != b) keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, (loc && loc[0]) ? loc : "assertion failed"); }
KEEL_WASM_ABI void keel_assert_eq_str(const char* loc, const char* ctx, bool eq, const char* a, const char* b) { (void)ctx; (void)a; (void)b; if (!eq) keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, (loc && loc[0]) ? loc : "assertion failed"); }
KEEL_WASM_ABI void keel_assert_eq_check(const char* loc, const char* ctx, bool eq) { (void)ctx; if (!eq) keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, (loc && loc[0]) ? loc : "assertion failed"); }

KEEL_WASM_ABI int32_t keel_wasm_last_trap_kind(void) { return wasm_trap_kind; }

KEEL_WASM_ABI const char* keel_wasm_last_trap_message(void) { return wasm_trap_kind < 0 ? NULL : wasm_trap_message; }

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
    for (keel_cleanup_node_t* node = keel_wasm_cleanup_chain; node; node = node->prev) {
        if (node->fn == wasm_mem_scope_end || node->fn == wasm_legacy_mem_scope_end) return node;
    }
    return NULL;
}

KEEL_WASM_ABI void* keel_mem_current(void) {
    keel_cleanup_node_t* node = wasm_mem_scope();
    if (!node) return NULL;
    if (node->fn == wasm_mem_scope_end) return ((keel_evidence_frame_t*)node->ctx)->payload;
    return ((wasm_legacy_mem_scope_t*)node->ctx)->arena;
}

KEEL_WASM_ABI void keel_evidence_mem_push(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup, void* mgr) {
    *frame = (keel_evidence_frame_t){.payload = mgr};
    keel_cleanup_push(cleanup, KEEL_CLEANUP_KIND_EVIDENCE, wasm_mem_scope_end, frame);
}

static void wasm_remove_scope(keel_cleanup_node_t* scope) {
    keel_cleanup_node_t** link = &keel_wasm_cleanup_chain;
    while (*link && *link != scope) link = &(*link)->prev;
    if (!*link) keel_trap(KEEL_RT_TRAP_TEXT("evidence scope is outside the current cleanup chain"));
    *link = scope->prev;
    scope->armed = 0;
}

KEEL_WASM_ABI void keel_evidence_mem_pop(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup) {
    if (!cleanup || cleanup != wasm_mem_scope() || cleanup->ctx != frame || cleanup->fn != wasm_mem_scope_end) {
        keel_rt_fatal_trap(KEEL_RT_TRAP_TEXT("memory evidence pop out of order"));
    }
    wasm_remove_scope(cleanup);
}

KEEL_WASM_ABI void keel_mem_push(void* mgr) {
    wasm_legacy_mem_scope_t* scope = malloc(sizeof(*scope));
    if (!scope) keel_rt_fatal_trap(KEEL_RT_TRAP_TEXT("memory scope allocation failed"));
    scope->arena = mgr;
    keel_cleanup_push(&scope->cleanup, KEEL_CLEANUP_KIND_EVIDENCE, wasm_legacy_mem_scope_end, scope);
}

KEEL_WASM_ABI void keel_mem_pop(void) {
    keel_cleanup_node_t* node = wasm_mem_scope();
    if (!node || node->fn != wasm_legacy_mem_scope_end) return;
    wasm_remove_scope(node);
    free(node->ctx);
}

KEEL_WASM_ABI keel_chunk_mgr_t* keel_mem_scoped_arena(void) { return keel_mem_current(); }
KEEL_WASM_ABI bool keel_mem_has_scoped_arena(void) { return keel_mem_current() != NULL; }
static KEEL_WASM_TLS uintptr_t wasm_mem_ledger;
static keel_mem_ledger_ref_fn_t wasm_mem_ledger_retain_fn;
static keel_mem_ledger_ref_fn_t wasm_mem_ledger_release_fn;
KEEL_WASM_ABI uintptr_t keel_mem_ledger_current(void) { return wasm_mem_ledger; }
KEEL_WASM_ABI uintptr_t keel_mem_ledger_swap(uintptr_t next) {
    uintptr_t prev = wasm_mem_ledger;
    wasm_mem_ledger = next;
    return prev;
}
KEEL_WASM_ABI void keel_mem_ledger_register_lifecycle(keel_mem_ledger_ref_fn_t retain_fn,
                                                      keel_mem_ledger_ref_fn_t release_fn) {
    wasm_mem_ledger_retain_fn = retain_fn;
    wasm_mem_ledger_release_fn = release_fn;
}
KEEL_WASM_ABI uintptr_t keel_mem_ledger_retain_current(void) {
    uintptr_t cur = wasm_mem_ledger;
    if (cur && wasm_mem_ledger_retain_fn) wasm_mem_ledger_retain_fn(cur);
    return cur;
}
KEEL_WASM_ABI void keel_mem_ledger_release(uintptr_t ledger) {
    if (ledger && wasm_mem_ledger_release_fn) wasm_mem_ledger_release_fn(ledger);
}

typedef struct {
    uint64_t type_id;
    const void* value;
} wasm_ctx_entry_t;

static void wasm_ctx_scope_end(void* ctx, keel_cleanup_reason_t reason) {
    (void)ctx;
    (void)reason;
}

KEEL_WASM_ABI void keel_evidence_ctx_push(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup,
                            wasm_ctx_entry_t* entry) {
    *frame = (keel_evidence_frame_t){.payload = entry};
    keel_cleanup_push(cleanup, KEEL_CLEANUP_KIND_EVIDENCE, wasm_ctx_scope_end, frame);
}

KEEL_WASM_ABI void keel_evidence_ctx_pop(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup) {
    if (!cleanup || cleanup->ctx != frame || cleanup->fn != wasm_ctx_scope_end)
        keel_trap(KEEL_RT_TRAP_TEXT("invalid context evidence scope"));
    wasm_remove_scope(cleanup);
}

KEEL_WASM_ABI void keel_evidence_ctx_pop_if_armed(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup) {
    if (!cleanup || !cleanup->armed) return;
    keel_evidence_ctx_pop(frame, cleanup);
}

/* The compiler admits built-in manager slots and its private evidence sites. */
KEEL_WASM_ABI const void* keel_scope_get(uint64_t type_id) {
    for (keel_cleanup_node_t* node = keel_wasm_cleanup_chain; node; node = node->prev) {
        if (node->fn != wasm_ctx_scope_end) continue;
        const keel_evidence_frame_t* frame = node->ctx;
        const wasm_ctx_entry_t* entry = frame->payload;
        if (entry->type_id == type_id) return entry->value;
    }
    return NULL;
}

KEEL_WASM_ABI int64_t keel_wasm_stack_address(uint64_t type_id) {
    const void* address = keel_scope_get(type_id);
    if (!address) keel_trap(KEEL_RT_TRAP_TEXT("missing Wasm stack evidence"));
    return (int64_t)(uintptr_t)address;
}

KEEL_WASM_ABI void* keel_arena_create(int64_t capacity) {
    keel_chunk_mgr_t* arena = keel_chunk_mgr_create(capacity > 0 ? capacity : KEEL_CHUNK_SIZE);
    if (!arena) keel_trap(KEEL_RT_TRAP_TEXT("out of memory creating 64KB chunk MemManager"));
    return arena;
}

KEEL_WASM_ABI void keel_arena_set_label(void* arena, const char* label) {
    (void)arena;
    (void)label;
}

KEEL_WASM_ABI void keel_arena_destroy(void* arena) { keel_chunk_mgr_dispose(arena); }

KEEL_WASM_ABI int64_t keel_arena_used(void* arena) { return keel_chunk_mgr_stats(arena).used_bytes; }

KEEL_WASM_ABI int64_t keel_arena_live(void* arena) { return keel_chunk_mgr_stats(arena).live_objects; }

KEEL_WASM_ABI void* keel_arena_alloc(void* arena, int64_t size) {
    static keel_chunk_mgr_t* root;
    if (size <= 0) size = 8;
    if ((uint64_t)size > SIZE_MAX) keel_trap(KEEL_RT_TRAP_TEXT("MemManager allocation too large"));
    if (!arena) arena = keel_mem_current();
    if (!arena) {
        if (!root) root = keel_arena_create(INT64_MAX);
        arena = root;
    }
    void* ptr = keel_chunk_mgr_alloc_bytes(arena, (size_t)size);
    if (!ptr) keel_trap(KEEL_RT_TRAP_TEXT("MemManager allocation failed"));
    return ptr;
}

KEEL_WASM_ABI void* keel_mem_scoped_alloc(void* arena, size_t size, size_t alignment) {
    return arena ? keel_chunk_mgr_alloc_aligned(arena, size, alignment) : NULL;
}

KEEL_WASM_ABI char* keel_rt_alloc_cstr(size_t len) {
    if (len == SIZE_MAX) return NULL;
    keel_chunk_mgr_t* arena = keel_mem_scoped_arena();
    return arena ? keel_chunk_mgr_alloc_bytes(arena, len + 1) : malloc(len + 1);
}
#endif

KEEL_WASM_ABI void* keel_wasm_alloc_bytes(size_t len) { return malloc(len ? len : 1); }

KEEL_WASM_ABI void keel_wasm_free_bytes(void* ptr) { free(ptr); }

#if defined(__wasm__) && !defined(__wasm_atomics__)
/* Resource gates protect non-suspending operations on the event-loop thread. */
KEEL_WASM_ABI uintptr_t keel_sync_resource_lock(uintptr_t owner) { return owner; }
KEEL_WASM_ABI void keel_sync_resource_unlock(uintptr_t source) { (void)source; }
#endif

/* Minimal Wasm tasks carry no observation envelope. */
#if defined(__wasm__)
#if defined(KEEL_WASM_MINIMAL)
#define KEEL_TASK_ENVELOPE_BYTES 0u
#else
#include "task_envelope.h"
#endif

#if defined(KEEL_WASM_MINIMAL)
typedef struct keel_task_envelope_64b keel_task_envelope_64b_t;
#endif
KEEL_WASM_ABI const keel_task_envelope_64b_t* keel_obs_task_envelope_current(void) { return NULL; }
KEEL_WASM_ABI bool keel_obs_task_trace_set(uint64_t trace_hi, uint64_t trace_lo, uint64_t span_id) {
    (void)trace_hi;
    (void)trace_lo;
    (void)span_id;
    return false;
}
#endif

#if defined(__wasm__)
#include "log_export.h"

/* Freestanding Wasm has no output stream. Link the bounded mailbox only when
 * the application submits or polls logs. Host adapters can call an
 * application export that polls this mailbox. */
static keel_obs_log_record_t wasm_logs[KEEL_LOG_EXPORT_CAPACITY];
static uint64_t wasm_log_sequence, wasm_log_dropped;
static uint32_t wasm_log_head, wasm_log_count;

keel_obs_log_submit_t keel_obs_log_wasm_push(keel_obs_log_record_t record, uint32_t limit) {
    record.anchor.log_seq = ++wasm_log_sequence;
    if (wasm_log_count >= limit || wasm_log_count >= KEEL_LOG_EXPORT_CAPACITY) {
        ++wasm_log_dropped;
        return (keel_obs_log_submit_t){.anchor = record.anchor};
    }
    wasm_logs[(wasm_log_head + wasm_log_count) % KEEL_LOG_EXPORT_CAPACITY] = record;
    return (keel_obs_log_submit_t){.anchor = record.anchor, .depth = ++wasm_log_count};
}

keel_obs_log_record_t keel_obs_log_wasm_take(void) {
    if (!wasm_log_count) return (keel_obs_log_record_t){0};
    uint32_t head = wasm_log_head;
    wasm_log_head = (head + 1) % KEEL_LOG_EXPORT_CAPACITY;
    --wasm_log_count;
    return wasm_logs[head];
}

uint64_t keel_obs_log_wasm_dropped(void) { return wasm_log_dropped; }
#endif
