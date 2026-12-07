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

void keel_chunk_pool_init(keel_chunk_pool_t* pool) { memset(pool, 0, sizeof(*pool)); }

void* keel_chunk_pool_acquire_64k(keel_chunk_pool_t* pool) {
    if (!pool) return NULL;
    keel_mem_lock_chunks();
    chunk_record_t* entry = keel_mem_acquire_chunk(pool);
    void* base = entry ? entry->base : NULL;
    keel_mem_unlock_chunks();
    return base;
}

void keel_chunk_pool_release_64k(keel_chunk_pool_t* pool, void* chunk, bool madv_free) {
    if (!pool || !chunk) return;
    keel_mem_lock_chunks();
    chunk_record_t* entry = keel_mem_find_chunk(chunk);
    if (entry && entry->pool == pool &&
        (entry->state == CHUNK_LEASED || entry->state == CHUNK_FROZEN)) {
        keel_mem_release_chunk(entry, madv_free);
    }
    keel_mem_unlock_chunks();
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

bool keel_chunk_pool_is_frozen(const keel_chunk_pool_t* pool, const void* chunk) {
    if (!pool || !chunk) return false;
    keel_mem_lock_chunks();
    chunk_record_t* entry = keel_mem_find_chunk(chunk);
    bool frozen = entry && entry->pool == pool &&
                  (entry->state == CHUNK_FROZEN || entry->state == CHUNK_FROZEN_RETURNED);
    keel_mem_unlock_chunks();
    return frozen;
}

keel_chunk_pool_stats_t keel_chunk_pool_stats(const keel_chunk_pool_t* pool) {
    keel_chunk_pool_stats_t stats = {0};
    if (!pool) return stats;
    keel_mem_lock_chunks();
    stats = (keel_chunk_pool_stats_t){
        pool->checked_out, pool->free_count, pool->closed ? 0 : pool->total_frozen,
        pool->total_allocated, pool->total_reused, pool->lazy_reclaims,
    };
    if (pool == &keel_mem_global_chunks) {
        stats.cached_chunks += keel_mem_cached_arena_chunks.count;
        /* Chunks held by a TLS cache remain indexed and reserved from the pool. */
        for (arena_cache_t* cache = keel_mem_arena_caches; cache; cache = cache->next) {
            unsigned cached = keel_rt_atomic_load(&cache->chunk_count, memory_order_relaxed);
            stats.checked_out -= cached;
            stats.cached_chunks += cached;
            stats.total_reused += keel_rt_atomic_load(&cache->reused, memory_order_relaxed);
        }
    }
    keel_mem_unlock_chunks();
    return stats;
}

keel_chunk_pool_stats_t keel_global_chunk_pool_stats(void) {
    return keel_chunk_pool_stats(&keel_mem_global_chunks);
}

size_t keel_global_chunk_pool_large_count(void) {
    size_t count = 0;
    keel_mem_lock_chunks();
    for (chunk_record_t* entry = keel_mem_global_chunks.owned_chunks; entry; entry = entry->pool_next) {
        if (entry->kind == CHUNK_ARENA_LARGE) ++count;
    }
    keel_mem_unlock_chunks();
    return count;
}

void keel_chunk_pool_reclaim_idle(void) {
    arena_cache_t* cache = keel_mem_current_cache();
    if (cache) {
        unsigned count = keel_rt_atomic_exchange(&cache->chunk_count, 0, memory_order_acq_rel);
        if (count) {
            keel_mem_lock_chunks();
            keel_mem_global_chunks.checked_out -= count;
            for (unsigned i = 0; i < count; ++i) keel_mem_delete_chunk(cache->chunks[i]);
            keel_mem_unlock_chunks();
        }
    }
    keel_mem_lock_chunks();
    while (keel_mem_cached_arena_chunks.first) keel_mem_delete_first_chunk(&keel_mem_cached_arena_chunks);
    keel_mem_unlock_chunks();
}

size_t keel_chunk_pool_cached_count(void) {
    return keel_global_chunk_pool_stats().cached_chunks;
}

void keel_chunk_pool_destroy(keel_chunk_pool_t* pool) {
    if (!pool) return;
    keel_mem_lock_chunks();
    pool->closed = true;
    chunk_record_t* entry = pool->owned_chunks;
    while (entry) {
        chunk_record_t* next = entry->pool_next;
        if (entry->state == CHUNK_CACHED || entry->state == CHUNK_FROZEN_RETURNED) {
            keel_mem_delete_chunk(entry);
        } else if (entry->state == CHUNK_FROZEN) {
            /* A native I/O owner may still access this address indefinitely. */
            --pool->checked_out;
            keel_mem_detach_chunk(entry);
        }
        entry = next;
    }
    memset(pool->free_chunks, 0, sizeof(pool->free_chunks));
    memset(pool->frozen_chunks, 0, sizeof(pool->frozen_chunks));
    pool->free_count = pool->frozen_count = 0;
    keel_mem_unlock_chunks();
}

bool keel_chunk_validate(keel_managed_ref_t ref) {
    if (!ref.ptr) return false;
    keel_mem_lock_chunks();
    chunk_record_t* entry = keel_mem_find_chunk(keel_chunk_from_ptr(ref.ptr));
    enum arena_state state;
    bool valid = entry && keel_mem_is_arena_chunk(entry) &&
                 keel_mem_admit_arena_ref(entry, ref.ptr, &ref.generation, false, &state);
    if (valid) keel_mem_leave_arena(entry->arena, state);
    keel_mem_unlock_chunks();
    return valid;
}

static int8_t* borrow_slot(chunk_record_t* entry, const void* ptr, const uint64_t* generation,
                            bool ending, enum arena_state* state) {
    const keel_chunk_hdr_t* hdr = entry->base;
    if (keel_mem_is_arena_chunk(entry) &&
        keel_mem_admit_arena_ref(entry, ptr, generation, ending, state)) {
        if (hdr->island_flags) {
            keel_mem_leave_arena(entry->arena, *state);
            return NULL;
        }
        if (!entry->legacy_borrows && !ending) {
            entry->legacy_borrows = calloc(KEEL_CHUNK_SIZE / ARENA_ALIGNMENT, sizeof(int8_t));
        }
        if (entry->legacy_borrows) {
            size_t index = ((uintptr_t)ptr - (uintptr_t)hdr) / ARENA_ALIGNMENT;
            return &entry->legacy_borrows[index];
        }
        keel_mem_leave_arena(entry->arena, *state);
    }
    return NULL;
}

static bool adjust_borrow(const void* ptr, const uint64_t* generation, bool write, bool ending) {
    if (!ptr) return false;
    keel_mem_lock_chunks();
    chunk_record_t* entry = keel_mem_find_chunk(keel_chunk_from_ptr(ptr));
    bool changed = false;
    enum arena_state state = ARENA_RETIRED_SHARED;
    int8_t* slot = entry ? borrow_slot(entry, ptr, generation, ending, &state) : NULL;
    if (slot) {
        keel_chunk_hdr_t* hdr = entry->base;
        int8_t count = *slot;
        changed = write ? count == (ending ? -1 : 0)
                        : (ending ? count > 0 : count >= 0 && count < INT8_MAX);
        if (changed) {
            int delta = ending ? -1 : 1;
            *slot = write ? (ending ? 0 : -1) : count + delta;
            hdr->active_borrows += delta;
            keel_mem_adjust_arena_borrows(entry, delta, state);
        }
        if (state == ARENA_SHARED_BUSY) keel_mem_leave_arena(entry->arena, state);
    }
    keel_mem_unlock_chunks();
    return changed;
}

bool keel_borrow_read_begin(const void* ptr) { return adjust_borrow(ptr, NULL, false, false); }
void keel_borrow_read_end(const void* ptr) { adjust_borrow(ptr, NULL, false, true); }
bool keel_borrow_write_begin(const void* ptr) { return adjust_borrow(ptr, NULL, true, false); }
void keel_borrow_write_end(const void* ptr) { adjust_borrow(ptr, NULL, true, true); }

bool keel_borrow_read_begin_ref(keel_managed_ref_t ref) {
    return adjust_borrow(ref.ptr, &ref.generation, false, false);
}

bool keel_borrow_write_begin_ref(keel_managed_ref_t ref) {
    return adjust_borrow(ref.ptr, &ref.generation, true, false);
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
