#if !defined(KEEL_WASM_MINIMAL)
#include "keel/runtime/rt_perf_counters.h"
#include "keel/runtime/rt_test.h"
#endif
#include "rt_mem_internal.h"

typedef struct foreign_borrow_owner {
    struct foreign_borrow_owner* next;
    uint64_t id;
    uint64_t generation;
    uint32_t count;
} foreign_borrow_owner_t;

typedef struct {
    KEEL_RT_ATOMIC(bool) locked;
    foreign_borrow_owner_t* owners;
} foreign_borrow_shard_t;

static foreign_borrow_shard_t foreign_borrow_shards[64];

static foreign_borrow_shard_t* foreign_borrow_lock(uint64_t id, uint64_t generation) {
    uint64_t hash = id * UINT64_C(0x9e3779b97f4a7c15) ^ generation;
    hash ^= hash >> 32;
    foreign_borrow_shard_t* shard = &foreign_borrow_shards[hash % 64];
#if !defined(__wasm__) || defined(__wasm_atomics__)
    while (keel_rt_atomic_exchange(&shard->locked, true, memory_order_acquire)) {
#if !defined(__wasm__)
        while (keel_rt_atomic_load(&shard->locked, memory_order_relaxed)) keel_wait_spin_pause();
#endif
    }
#endif
    return shard;
}

static void foreign_borrow_unlock(foreign_borrow_shard_t* shard) {
#if defined(__wasm__) && !defined(__wasm_atomics__)
    (void)shard;
#else
    keel_rt_atomic_store(&shard->locked, false, memory_order_release);
#endif
}

static foreign_borrow_owner_t** foreign_borrow_find(foreign_borrow_shard_t* shard,
                                                   uint64_t id, uint64_t generation) {
    foreign_borrow_owner_t** link = &shard->owners;
    while (*link && ((*link)->id != id || (*link)->generation != generation)) {
        link = &(*link)->next;
    }
    return link;
}

KEEL_WASM_ABI bool keel_foreign_borrow_acquire(uint64_t id, uint64_t generation, uint32_t limit) {
    if (!limit) return false;
    foreign_borrow_shard_t* shard = foreign_borrow_lock(id, generation);
    foreign_borrow_owner_t* owner = *foreign_borrow_find(shard, id, generation);
    if (owner) {
        bool granted = owner->count < limit;
        if (granted) ++owner->count;
        foreign_borrow_unlock(shard);
        return granted;
    }
    foreign_borrow_unlock(shard);

    /* Allocate before taking the shard lock. Threaded targets recheck after locking. */
    foreign_borrow_owner_t* fresh = malloc(sizeof(*fresh));
    if (!fresh) return false;
#if !defined(__wasm__) || defined(__wasm_atomics__)
    shard = foreign_borrow_lock(id, generation);
    owner = *foreign_borrow_find(shard, id, generation);
    if (owner) {
        bool granted = owner->count < limit;
        if (granted) ++owner->count;
        foreign_borrow_unlock(shard);
        free(fresh);
        return granted;
    }
#endif
    *fresh = (foreign_borrow_owner_t){shard->owners, id, generation, 1};
    shard->owners = fresh;
    foreign_borrow_unlock(shard);
    return true;
}

KEEL_WASM_ABI void keel_foreign_borrow_release(uint64_t id, uint64_t generation) {
    foreign_borrow_shard_t* shard = foreign_borrow_lock(id, generation);
    foreign_borrow_owner_t** link = foreign_borrow_find(shard, id, generation);
    foreign_borrow_owner_t* owner = *link;
    if (!owner) {
        keel_trap(KEEL_RT_TRAP_TEXT("no active foreign borrow for owner"));
    }
    if (--owner->count != 0) {
        foreign_borrow_unlock(shard);
        return;
    }
    *link = owner->next;
    foreign_borrow_unlock(shard);
    free(owner);
}

KEEL_WASM_ABI uint32_t keel_foreign_borrow_count(uint64_t id, uint64_t generation) {
    foreign_borrow_shard_t* shard = foreign_borrow_lock(id, generation);
    foreign_borrow_owner_t* owner = *foreign_borrow_find(shard, id, generation);
    uint32_t count = owner ? owner->count : 0;
    foreign_borrow_unlock(shard);
    return count;
}

KEEL_WASM_ABI keel_island_t* keel_island_create(int64_t budget_bytes) {
    keel_island_t* island = calloc(1, sizeof(*island));
    if (!island) return NULL;
#if defined(KEEL_WASM_LEAN_MEM)
    island->chunk_mgr = keel_chunk_mgr_create(budget_bytes);
#else
    island->chunk_mgr = keel_mem_create_chunk_mgr(budget_bytes, true);
#endif
    if (!island->chunk_mgr) {
        free(island);
        return NULL;
    }
    island->mgr_id = island->chunk_mgr->mgr_id;
    keel_rt_atomic_init(&island->mode, KEEL_ISLAND_LOCAL_MUT);
    keel_rt_atomic_init(&island->island_refs, 0);
#if !defined(KEEL_WASM_MINIMAL)
    keel_perf_count(KEEL_PERF_island_creates, 1);
    keel_alloc_track_domain_record(island, KEEL_ALLOC_TRACK_ISLAND, sizeof(*island));
#endif
    return island;
}

static bool island_require_mut(const keel_island_t* island) {
    if (island && keel_rt_atomic_load(&island->mode, memory_order_acquire) == KEEL_ISLAND_LOCAL_MUT) return true;
    keel_trap(KEEL_RT_TRAP_TEXT("operation requires a mutable island"));
    return false;
}

KEEL_WASM_ABI void keel_island_pin_mut(keel_island_t* island, uint64_t fiber_id) {
    if (!island_require_mut(island)) return;
    keel_mem_island_pin_mut(&island->pin_depth, &island->pinned_fiber, fiber_id);
}

KEEL_WASM_ABI void keel_island_unpin_mut(keel_island_t* island, uint64_t fiber_id) {
    if (!island_require_mut(island)) return;
    keel_mem_island_unpin_mut(&island->pin_depth, &island->pinned_fiber, fiber_id);
}

KEEL_WASM_ABI bool keel_island_is_pinned(const keel_island_t* island) { return island && island->pin_depth != 0; }
KEEL_WASM_ABI bool keel_island_is_frozen(const keel_island_t* island) {
    return island && keel_rt_atomic_load(&island->mode, memory_order_acquire) == KEEL_ISLAND_FROZEN_RO;
}
KEEL_WASM_ABI uint64_t keel_island_mgr_id(const keel_island_t* island) { return island ? island->mgr_id : 0; }
KEEL_WASM_ABI keel_chunk_mgr_t* keel_island_get_manager(const keel_island_t* island) {
    return island ? island->chunk_mgr : NULL;
}
KEEL_WASM_ABI void* keel_island_get_root(const keel_island_t* island) { return island ? island->root : NULL; }

KEEL_WASM_ABI void keel_island_set_root(keel_island_t* island, void* root) {
    if (!island_require_mut(island)) return;
    if (root) {
#if defined(KEEL_WASM_LEAN_MEM)
        bool valid = keel_mem_arena_owns(island->chunk_mgr, root);
#else
        arena_mgr_t* mgr = (arena_mgr_t*)island->chunk_mgr;
        keel_mem_lock_chunks();
        chunk_record_t* entry = keel_mem_find_chunk(keel_chunk_from_ptr(root));
        enum arena_state state;
        bool admitted = entry && keel_mem_is_arena_chunk(entry) && keel_mem_admit_arena_ref(entry, root, NULL, false, &state);
        bool valid = admitted && entry->arena == &mgr->lease;
        if (admitted) keel_mem_leave_arena(entry->arena, state);
        keel_mem_unlock_chunks();

        /* An over-aligned root can start past the first page of a large chunk. */
        for (entry = mgr->lease.oversized.first; !valid && entry; entry = entry->arena_next) {
            valid = keel_mem_arena_contains(entry->base, root);
        }
#endif
        if (!valid) {
            keel_trap(KEEL_RT_TRAP_TEXT("island root must belong to its island"));
            return;
        }
    }
    island->root = root;
}

static void island_set_backing_frozen(keel_island_t* island, bool frozen) {
#if defined(KEEL_WASM_LEAN_MEM)
    keel_mem_arena_set_frozen(island->chunk_mgr, frozen);
#else
    arena_mgr_t* mgr = (arena_mgr_t*)island->chunk_mgr;
    enum arena_state state = keel_mem_admit_arena(&mgr->lease);
    mgr->island_flags = frozen ? KEEL_CHUNK_FROZEN : 0;
    keel_mem_leave_arena(&mgr->lease, state);
#endif
}

KEEL_WASM_ABI keel_island_t* keel_island_freeze(keel_island_t* island) {
    if (!island_require_mut(island) || !keel_mem_island_require_unpinned(island->pin_depth)) return NULL;
    island_set_backing_frozen(island, true);
    keel_rt_atomic_store(&island->island_refs, 1, memory_order_release);
    keel_rt_atomic_store(&island->mode, KEEL_ISLAND_FROZEN_RO, memory_order_release);
#if !defined(KEEL_WASM_MINIMAL)
    keel_perf_count(KEEL_PERF_island_freezes, 1);
#endif
    return island;
}

KEEL_WASM_ABI bool keel_island_try_thaw(keel_island_t* island) {
    if (!keel_island_is_frozen(island)) return false;
    uint64_t refs = 1;
    if (!keel_rt_atomic_cas(&island->island_refs, &refs, 0,
                           memory_order_acq_rel, memory_order_acquire)) return false;
    island_set_backing_frozen(island, false);
    keel_rt_atomic_store(&island->mode, KEEL_ISLAND_LOCAL_MUT, memory_order_release);
    return true;
}

KEEL_WASM_ABI keel_island_t* keel_island_retain_frozen(keel_island_t* island) {
    if (!island_require_frozen(island)) return NULL;
#if defined(KEEL_WASM_LEAN_MEM)
    if (!island->island_refs || island->island_refs == UINT64_MAX) {
        keel_trap(KEEL_RT_TRAP_TEXT("invalid frozen island retain"));
        return NULL;
    }
    ++island->island_refs;
#else
    uint64_t refs = keel_rt_atomic_load(&island->island_refs, memory_order_relaxed);
    do {
        if (!refs || refs == UINT64_MAX) {
            keel_trap(KEEL_RT_TRAP_TEXT("invalid frozen island retain"));
            return NULL;
        }
    } while (!keel_rt_atomic_cas_weak(&island->island_refs, &refs, refs + 1,
                                                    memory_order_relaxed, memory_order_relaxed));
#endif
    return island;
}

KEEL_WASM_ABI const void* keel_island_import_frozen(keel_island_t* dst, keel_island_t* src) {
    if (!island_require_mut(dst)) return NULL;
    return keel_mem_island_import_frozen(&dst->imports, &dst->import_count, &dst->import_capacity, src);
}

#if !defined(KEEL_WASM_LEAN_MEM)
static void island_move_chunks(arena_mgr_t* parent, arena_mgr_t* child,
                               chunk_chain_t* target, chunk_chain_t* source) {
    for (chunk_record_t* entry = source->first; entry; entry = entry->arena_next) {
        keel_chunk_hdr_t* hdr = entry->base;
        hdr->mgr_id = parent->public.mgr_id;
        hdr->island_flags = &parent->island_flags;
        entry->arena = &parent->lease;
#if !defined(KEEL_WASM_MINIMAL)
        keel_alloc_track_domain_transfer(entry->base, KEEL_ALLOC_TRACK_CHUNK);
#endif
        /* Existing German values keep their allocation origin as a token. */
        if (!entry->origin) {
            entry->origin = &child->lease;
            ++child->lease.refs;
        }
    }
    parent->lease.refs += source->count;
    child->lease.refs -= source->count;
    keel_mem_chain_splice(target, source);
}
#endif

static void island_merge_imports(keel_island_t* parent, const keel_island_t* child) {
    size_t left = parent->import_count;
    size_t right = child->import_count;
    if (!right) return;
    size_t end = left + right;
    size_t write = end;
    while (left && right) {
        keel_island_t* a = parent->imports[left - 1];
        keel_island_t* b = child->imports[right - 1];
        if (a->mgr_id >= b->mgr_id) {
            parent->imports[--write] = a;
            --left;
            if (a == b) {
                keel_island_release_frozen(b);
                --right;
            }
        } else {
            parent->imports[--write] = b;
            --right;
        }
    }
    while (right) parent->imports[--write] = child->imports[--right];
    size_t merged = end - write;
    memmove(parent->imports + left, parent->imports + write, merged * sizeof(*parent->imports));
    parent->import_count = left + merged;
}

KEEL_WASM_ABI void* keel_island_adopt(keel_island_t* parent, keel_island_t* child) {
    if (!island_require_mut(parent) || !island_require_mut(child) ||
        !keel_mem_island_require_unpinned(child->pin_depth)) return NULL;
    if (parent == child) {
        keel_trap(KEEL_RT_TRAP_TEXT("an island cannot adopt itself"));
        return NULL;
    }

#if defined(KEEL_WASM_LEAN_MEM)
    int64_t remaining = parent->chunk_mgr->budget_bytes - keel_chunk_mgr_stats(parent->chunk_mgr).used_bytes;
    if (keel_chunk_mgr_stats(child->chunk_mgr).used_bytes > remaining) {
#else
    arena_mgr_t* dst = (arena_mgr_t*)parent->chunk_mgr;
    arena_mgr_t* src = (arena_mgr_t*)child->chunk_mgr;
    int64_t remaining = dst->public.budget_bytes - dst->lease.stats.used_bytes;
    if (src->lease.stats.used_bytes > remaining) {
#endif
        keel_trap(KEEL_RT_TRAP_TEXT("island adoption exceeds the destination budget"));
        return NULL;
    }
    if (!island_reserve_imports(&parent->imports, parent->import_count, &parent->import_capacity,
                                child->import_count)) {
        keel_trap(KEEL_RT_TRAP_TEXT("island import allocation failed"));
        return NULL;
    }

#if defined(KEEL_WASM_LEAN_MEM)
    keel_mem_arena_adopt(parent->chunk_mgr, child->chunk_mgr);
#else
    keel_mem_lock_chunks();
    enum arena_state dst_state = keel_mem_admit_arena(&dst->lease);
    keel_mem_admit_arena(&src->lease);
    island_move_chunks(dst, src, &dst->lease.available, &src->lease.available);
    island_move_chunks(dst, src, &dst->lease.oversized, &src->lease.oversized);
    dst->lease.stats.used_bytes += src->lease.stats.used_bytes;
    dst->lease.stats.live_objects += src->lease.stats.live_objects;
    dst->current = src->current;
    src->public.chunk = NULL;
    src->current = NULL;
    keel_mem_publish_arena(&src->lease, ARENA_RETIRED_SHARED);
    keel_mem_release_arena_lease(&src->lease);
    keel_mem_leave_arena(&dst->lease, dst_state);
    keel_mem_unlock_chunks();
#endif

    island_merge_imports(parent, child);
    void* root = child->root;
    free(child->imports);
#if !defined(KEEL_WASM_MINIMAL)
    keel_alloc_track_domain_release(child, KEEL_ALLOC_TRACK_ISLAND);
#endif
    free(child);
#if !defined(KEEL_WASM_MINIMAL)
    keel_perf_count(KEEL_PERF_island_adopts, 1);
#endif
    return root;
}

#if defined(KEEL_WASM_LEAN_MEM)
#define ISLAND_RELEASE_INTERNAL static
#else
#define ISLAND_RELEASE_INTERNAL
#endif

/* A zero-ref island belongs exclusively to the release worklist. Iteration
 * permits arbitrary DAG depth with no extra allocations or native recursion. */
ISLAND_RELEASE_INTERNAL void keel_mem_island_drop_ref(keel_island_t* island, keel_island_t** pending) {
    if (keel_rt_atomic_sub(&island->island_refs, 1, memory_order_acq_rel) == 1) {
        island->release_next = *pending;
        *pending = island;
    }
}

ISLAND_RELEASE_INTERNAL void keel_mem_island_reclaim(keel_island_t* pending) {
    while (pending) {
        keel_island_t* island = pending;
        pending = island->release_next;
        keel_chunk_mgr_dispose(island->chunk_mgr);
        for (size_t i = 0; i < island->import_count; ++i) {
            keel_mem_island_drop_ref(island->imports[i], &pending);
        }
        free(island->imports);
#if !defined(KEEL_WASM_MINIMAL)
        keel_alloc_track_domain_release(island, KEEL_ALLOC_TRACK_ISLAND);
#endif
        free(island);
    }
}

KEEL_WASM_ABI void keel_island_release_frozen(keel_island_t* island) {
    if (!island_require_frozen(island)) return;
    keel_island_t* pending = NULL;
    keel_mem_island_drop_ref(island, &pending);
    keel_mem_island_reclaim(pending);
}

KEEL_WASM_ABI void keel_island_destroy(keel_island_t* island) {
    if (!island || !keel_mem_island_require_unpinned(island->pin_depth)) return;
    if (keel_island_is_frozen(island)) keel_island_release_frozen(island);
    else keel_mem_island_reclaim(island);
}

/* Pointer ABI used by the typed std.mem building blocks. */
KEEL_WASM_ABI keel_island_t* keel_island_create_root(int64_t budget, int64_t size, int64_t align) {
    keel_island_t* island = keel_island_create(budget);
    if (island && size >= 0 && align > 0) {
        island->root = keel_chunk_mgr_alloc_aligned(island->chunk_mgr, (size_t)size, (size_t)align);
        if (island->root) return island;
    }
    keel_island_destroy(island);
    keel_trap(KEEL_RT_TRAP_TEXT("island root allocation failed"));
    return NULL;
}
