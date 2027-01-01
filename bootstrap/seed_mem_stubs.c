/* The portable compiler needs a scoped bump allocator before it can emit the
 * native Kova arena. These symbols are linked only into bootstrap producers. */
#include "kova/runtime/rt_mem.h"
#include "kova/runtime/rt_alloc.h"
#include "kova/runtime/rt_perf_counters.h"

#include <stdlib.h>

extern void* keel_mem_page_alloc(size_t bytes);
extern void keel_mem_page_free(void* base);
extern void* keel_mem_scoped_alloc(void* arena, size_t size, size_t align);
extern void keel_trap(const char* msg);

// Match runtime/mem/arena_core.kova until the native core archive exists.
// Delegate alignment, budget and lifetime to the caller's current manager.
void* keel_mem_cell_alloc(int64_t size, int64_t alignment) {
    void* cell = size >= 0 && alignment > 0
        ? keel_mem_scoped_alloc(keel_mem_current(), (size_t)size, (size_t)alignment)
        : NULL;
    if (!cell) keel_trap("UnsafeCell allocation failed");
    return cell;
}

typedef struct seed_span {
    keel_chunk_hdr_t header;
    struct seed_span* next;
    size_t size;
} seed_span_t;

typedef struct {
    keel_chunk_mgr_t manager;
    keel_chunk_mgr_stats_t stats;
} seed_arena_t;

_Static_assert(sizeof(seed_span_t) == 64, "seed arena payload alignment");

static seed_span_t* seed_span(size_t size, seed_span_t* next) {
    seed_span_t* span = keel_mem_page_alloc(size);
    if (span) *span = (seed_span_t){.header.used_bytes = sizeof(*span), .size = size, .next = next};
    return span;
}

keel_chunk_mgr_t* keel_chunk_mgr_create(int64_t budget) {
    (void)budget;
    seed_arena_t* arena = calloc(1, sizeof(*arena));
    if (!arena) return NULL;
    seed_span_t* span = seed_span(KEEL_CHUNK_SIZE, NULL);
    if (!span) { free(arena); return NULL; }
    arena->manager.chunk = &span->header;
    /* Cold-seed bootstrap producers only; self-hosted kova enforces exact
     * per-pass budgets via runtime/mem/arena_core.kova + rt_mem_storage.c. */
    arena->manager.budget_bytes = INT64_MAX;
    arena->stats.used_bytes = sizeof(*span);
    return &arena->manager;
}

void keel_chunk_mgr_destroy(keel_chunk_mgr_t* mgr) {
    if (!mgr) return;
    for (seed_span_t* span = (seed_span_t*)mgr->chunk; span;) {
        seed_span_t* next = span->next;
        keel_mem_page_free(span);
        span = next;
    }
    mgr->chunk = NULL;
    ((seed_arena_t*)mgr)->stats = (keel_chunk_mgr_stats_t){0};
}

void keel_chunk_mgr_dispose(keel_chunk_mgr_t* mgr) { keel_chunk_mgr_destroy(mgr); free(mgr); }

keel_chunk_mgr_stats_t keel_chunk_mgr_stats(const keel_chunk_mgr_t* mgr) {
    return mgr ? ((const seed_arena_t*)mgr)->stats : (keel_chunk_mgr_stats_t){0};
}

void* keel_mem_alloc_aligned_from(keel_chunk_mgr_t* mgr, size_t size, size_t align, uint64_t caller_pc) {
    (void)caller_pc;
    if (!mgr || !mgr->chunk || !align || align > KEEL_CHUNK_SIZE || (align & (align - 1))) return NULL;
    if (!size) size = 1;
    if (size > INT64_MAX - 2 * KEEL_CHUNK_SIZE) return NULL;
    seed_arena_t* arena = (seed_arena_t*)mgr;
    seed_span_t* span = (seed_span_t*)mgr->chunk;
    size_t used = (size_t)span->header.used_bytes;
    size_t start = (used + align - 1) & ~(align - 1);
    bool grow = start > span->size || size > span->size - start;
    if (grow) {
        used = 0;
        start = (sizeof(*span) + align - 1) & ~(align - 1);
    }
    int64_t charge = (int64_t)(start + size - used);
    if (charge > mgr->budget_bytes - arena->stats.used_bytes) return NULL;
    if (grow) {
        size_t bytes = (start + size + KEEL_CHUNK_SIZE - 1) & KEEL_CHUNK_MASK;
        span = seed_span(bytes, span);
        if (!span) return NULL;
        mgr->chunk = &span->header;
    }
    span->header.used_bytes = (int64_t)(start + size);
    arena->stats.used_bytes += charge;
    ++arena->stats.live_objects;
    return (char*)span + start;
}

keel_managed_ref_t keel_mem_alloc_from(keel_chunk_mgr_t* mgr, size_t size, size_t align, uint64_t pc) {
    return (keel_managed_ref_t){keel_mem_alloc_aligned_from(mgr, size, align, pc), 0};
}

keel_chunk_hdr_t* keel_chunk_from_ptr(const void* ptr) {
    return (keel_chunk_hdr_t*)((uintptr_t)ptr & KEEL_CHUNK_MASK);
}

void keel_stage_mem_trace(const char* phase) { (void)phase; }

bool kova_arena_dma_pin(keel_chunk_mgr_t* mgr, const void* ptr) { (void)mgr; (void)ptr; abort(); }
bool kova_arena_dma_unpin(keel_chunk_mgr_t* mgr, const void* ptr) { (void)mgr; (void)ptr; abort(); }

struct arena_cache;
void kova_mem_destroy_thread_cache(struct arena_cache* cache) { (void)cache; abort(); }
void keel_mem_drain_shared_cache(void) {}
uint32_t keel_mem_pc_intern(const uint64_t pcs[4]) { (void)pcs; abort(); }
bool keel_mem_pc_lookup(uint32_t id, uint64_t pcs[4]) { (void)id; (void)pcs; abort(); }

/* Compiler instrumentation is provided by the relinked runtime. */
void keel_perf_count(keel_perf_event_t event, uint64_t amount) { (void)event; (void)amount; }
void keel_perf_record_frame_size(size_t bytes) { (void)bytes; }
void keel_perf_counters_reset(void) {}
void keel_perf_counters_snapshot(keel_perf_counters_t* out) { *out = (keel_perf_counters_t){0}; }

void* keel_mem_sys_alloc(void* ctx, keel_layout_t layout, keel_alloc_err_t* err) {
    (void)ctx; (void)layout; (void)err; abort();
}
bool keel_mem_sys_resize(void* ctx, void* ptr, size_t old, size_t align, size_t size) {
    (void)ctx; (void)ptr; (void)old; (void)align; (void)size; abort();
}
void* keel_mem_sys_realloc(void* ctx, void* ptr, size_t old, size_t align, size_t size, keel_alloc_err_t* err) {
    (void)ctx; (void)ptr; (void)old; (void)align; (void)size; (void)err; abort();
}
void keel_mem_sys_free(void* ctx, void* ptr, size_t size, size_t align) {
    (void)ctx; (void)ptr; (void)size; (void)align; abort();
}
