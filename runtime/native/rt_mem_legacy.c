#include "rt_mem_internal.h"

#if defined(_WIN32)
#include <malloc.h>
#endif

static void* keel_aligned_alloc(size_t alignment, size_t size) {
#if defined(_WIN32)
    return _aligned_malloc(size, alignment);
#elif defined(__wasm__)
    return keel_wasm_aligned_alloc(alignment, size);
#else
    return aligned_alloc(alignment, size);
#endif
}

static void keel_aligned_free(void* ptr) {
#if defined(_WIN32)
    _aligned_free(ptr);
#else
    free(ptr);
#endif
}

void keel_chunk_pool_freeze_64k(keel_chunk_pool_t* pool, void* chunk) {
    if (!pool || !chunk) return;
    keel_mem_lock_chunks();
    chunk_record_t* entry = keel_mem_find_chunk(chunk);
    if (!pool->closed && entry && entry->pool == pool && entry->state == CHUNK_LEASED) {
        entry->state = CHUNK_FROZEN;
        if (pool->frozen_count < KEEL_CHUNK_POOL_CAP) {
            pool->frozen_chunks[pool->frozen_count++] = chunk;
        }
        ++pool->total_frozen;
    }
    keel_mem_unlock_chunks();
}

keel_chunk_pool_t* keel_mem_pool_global(void) { return &keel_mem_global_chunks; }
chunk_chain_t* keel_mem_pool_cached_chain(void) { return &keel_mem_cached_arena_chunks; }
arena_cache_t* keel_mem_pool_cache_list(void) { return keel_mem_arena_caches; }

unsigned keel_mem_pool_cache_count(const arena_cache_t* cache) {
    return keel_rt_atomic_load(&cache->chunk_count, memory_order_relaxed);
}

uint64_t keel_mem_pool_cache_reused(const arena_cache_t* cache) {
    return keel_rt_atomic_load(&cache->reused, memory_order_relaxed);
}

unsigned keel_mem_pool_take_cached_count(arena_cache_t* cache) {
    return keel_rt_atomic_exchange(&cache->chunk_count, 0, memory_order_acq_rel);
}

/* The Kova compatibility APIs mirror these native C layouts. */
_Static_assert(sizeof(keel_chunk_pool_t) == 1096 && sizeof(chunk_record_t) == 112 &&
               sizeof(keel_chunk_hdr_t) == 48, "native chunk metadata ABI");

/* Native Kova reads only the chunk fields protected by the chunk gate and,
 * for borrow metadata, the arena binding admitted by this function. */
int keel_mem_admit_legacy_ref(chunk_record_t* entry, const void* ptr, uint64_t generation,
                              bool check_generation, bool ending) {
    enum arena_state state;
    if (!entry || !keel_mem_is_arena_chunk(entry) ||
        !keel_mem_admit_arena_ref(entry, ptr, check_generation ? &generation : NULL, ending, &state)) {
        return -1;
    }
    return state;
}

void keel_mem_store_legacy_borrow_slots(chunk_record_t* entry, int8_t* slots) {
    entry->legacy_borrows = slots;
}

void keel_mem_adjust_legacy_borrows(chunk_record_t* entry, int delta, enum arena_state state) {
    ((keel_chunk_hdr_t*)entry->base)->active_borrows += delta;
    keel_mem_adjust_arena_borrows(entry, delta, state);
}

static bool is_pow2(size_t x) { return x > 0 && (x & (x - 1)) == 0; }

static void* sys_alloc_fn(void* ctx, keel_layout_t layout, keel_alloc_err_t* err) {
    (void)ctx;
    if (layout.size == 0 || !is_pow2(layout.align)) {
        if (err) *err = KEEL_ALLOC_INVALID_LAYOUT;
        return NULL;
    }
    size_t align = layout.align < sizeof(void*) ? sizeof(void*) : layout.align;
    if (layout.size > SIZE_MAX - (align - 1)) {
        if (err) *err = KEEL_ALLOC_OOM;
        return NULL;
    }
    size_t sz = (layout.size + align - 1) & ~(align - 1);
    void* p = keel_aligned_alloc(align, sz);
    if (!p) {
        if (err) *err = KEEL_ALLOC_OOM;
        return NULL;
    }
    if (err) *err = KEEL_ALLOC_OK;
    return p;
}

static bool sys_try_resize_fn(void* ctx, void* ptr, size_t old_size, size_t align, size_t new_size) {
    (void)ctx; (void)align;
    // In-place shrink always succeeds without moving
    return ptr != NULL && new_size <= old_size;
}

static void* sys_realloc_fn(void* ctx, void* ptr, size_t old_size, size_t align, size_t new_size, keel_alloc_err_t* err) {
    if (new_size == 0) {
        keel_aligned_free(ptr);
        if (err) *err = KEEL_ALLOC_OK;
        return NULL;
    }
    void* np = sys_alloc_fn(ctx, (keel_layout_t){new_size, align}, err);
    if (!np) return NULL;
    if (ptr) {
        size_t copy_n = old_size < new_size ? old_size : new_size;
        memcpy(np, ptr, copy_n);
        keel_aligned_free(ptr);
    }
    return np;
}

static void sys_free_fn(void* ctx, void* ptr, size_t size, size_t align) {
    (void)ctx; (void)size; (void)align;
    keel_aligned_free(ptr);
}

keel_allocator_t keel_system_allocator(void) {
    keel_allocator_t a = {NULL, sys_alloc_fn, sys_try_resize_fn, sys_realloc_fn, sys_free_fn};
    return a;
}
