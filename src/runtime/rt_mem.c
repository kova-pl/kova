#include "keel/runtime/rt_alloc.h"
#include "keel/runtime/rt_internal.h"

#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>
#if defined(_WIN32)
#include <malloc.h>
#else
#include <sys/mman.h>
#endif

static void* keel_aligned_alloc(size_t alignment, size_t size) {
#if defined(_WIN32)
    return _aligned_malloc(size, alignment);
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

enum chunk_state { CHUNK_LEASED, CHUNK_CACHED, CHUNK_FROZEN, CHUNK_FROZEN_RETURNED };
enum chunk_kind { CHUNK_RAW, CHUNK_ARENA, CHUNK_ARENA_LARGE, CHUNK_SLAB };

typedef struct keel_pool_slab keel_pool_slab_t;
typedef struct arena_lease arena_lease_t;
typedef struct keel_chunk_record {
    void* base;
    keel_chunk_pool_t* pool;
    enum chunk_state state;
    enum chunk_kind kind;
    keel_pool_slab_t* slab;
    struct keel_chunk_record* hash_next;
    struct keel_chunk_record** hash_link;
    struct keel_chunk_record* pool_next;
    struct keel_chunk_record** pool_link;
    struct keel_chunk_record* arena_next;
    struct keel_chunk_record* arena_prev;
    arena_lease_t* arena;
} chunk_record_t;

typedef struct {
    chunk_record_t* first;
    chunk_record_t* last;
    size_t count;
} chunk_chain_t;

/* Returned records keep a reference to the lease until reuse. One retired
 * bit invalidates every reference, including chunks with outstanding borrows. */
struct arena_lease {
    chunk_chain_t available;
    chunk_chain_t oversized;
    keel_chunk_mgr_stats_t stats;
    size_t refs;
    bool retired;
};

typedef struct {
    keel_chunk_mgr_t public;
    arena_lease_t* lease;
    chunk_record_t* current;
} arena_mgr_t;

#define CHUNK_BUCKETS 1024
static chunk_record_t* chunk_index[CHUNK_BUCKETS];
static keel_chunk_pool_t global_chunks;
static chunk_chain_t cached_arena_chunks;
static chunk_chain_t retired_oversized_chunks;
static uint64_t next_mgr_id = 1;
static uint64_t next_generation = 1;

/* The gate protects lease state, the address index, and managed metadata.
 * Borrow guards hold no gate while client code uses the object. */
#if defined(_WIN32)
static keel_os_mutex_t chunk_gate;
static INIT_ONCE chunk_once = INIT_ONCE_STATIC_INIT;

static BOOL CALLBACK chunk_gate_init(PINIT_ONCE once, PVOID arg, PVOID* context) {
    (void)once; (void)arg; (void)context;
    return keel_os_mutex_init(&chunk_gate);
}

static void lock_chunks(void) {
    if (!InitOnceExecuteOnce(&chunk_once, chunk_gate_init, NULL, NULL)) abort();
    keel_os_mutex_lock(&chunk_gate);
}
#else
static keel_os_mutex_t chunk_gate = PTHREAD_MUTEX_INITIALIZER;

static void lock_chunks(void) { keel_os_mutex_lock(&chunk_gate); }
#endif

static void unlock_chunks(void) { keel_os_mutex_unlock(&chunk_gate); }

static void chain_append(chunk_chain_t* chain, chunk_record_t* entry) {
    entry->arena_prev = chain->last;
    entry->arena_next = NULL;
    if (chain->last) chain->last->arena_next = entry;
    else chain->first = entry;
    chain->last = entry;
    ++chain->count;
}

static void chain_remove(chunk_chain_t* chain, chunk_record_t* entry) {
    if (entry->arena_prev) entry->arena_prev->arena_next = entry->arena_next;
    else chain->first = entry->arena_next;
    if (entry->arena_next) entry->arena_next->arena_prev = entry->arena_prev;
    else chain->last = entry->arena_prev;
    entry->arena_next = entry->arena_prev = NULL;
    --chain->count;
}

static void chain_splice(chunk_chain_t* dst, chunk_chain_t* src) {
    if (!src->first) return;
    src->first->arena_prev = dst->last;
    if (dst->last) dst->last->arena_next = src->first;
    else dst->first = src->first;
    dst->last = src->last;
    dst->count += src->count;
    *src = (chunk_chain_t){0};
}

static void release_arena_lease(arena_lease_t* lease) {
    if (lease && --lease->refs == 0) free(lease);
}

static void detach_arena(chunk_record_t* entry) {
    release_arena_lease(entry->arena);
    entry->arena = NULL;
}

keel_chunk_hdr_t* keel_chunk_from_ptr(const void* ptr) {
    return (keel_chunk_hdr_t*)((uintptr_t)ptr & KEEL_CHUNK_MASK);
}

static size_t chunk_bucket(const void* base) {
    return ((uintptr_t)base / KEEL_CHUNK_SIZE) % CHUNK_BUCKETS;
}

static chunk_record_t* find_chunk(const void* base) {
    for (chunk_record_t* entry = chunk_index[chunk_bucket(base)]; entry; entry = entry->hash_next) {
        if (entry->base == base) return entry;
    }
    return NULL;
}

static void detach_chunk(chunk_record_t* entry) {
    *entry->hash_link = entry->hash_next;
    if (entry->hash_next) entry->hash_next->hash_link = entry->hash_link;
    *entry->pool_link = entry->pool_next;
    if (entry->pool_next) entry->pool_next->pool_link = entry->pool_link;
    detach_arena(entry);
    free(entry);
}

static void delete_chunk(chunk_record_t* entry) {
    void* base = entry->base;
    detach_chunk(entry);
    keel_aligned_free(base);
}

static chunk_record_t* allocate_chunk(keel_chunk_pool_t* pool, size_t size) {
    chunk_record_t* entry = calloc(1, sizeof(*entry));
    if (!entry) return NULL;
    entry->base = keel_aligned_alloc(KEEL_CHUNK_SIZE, size);
    if (!entry->base) {
        free(entry);
        return NULL;
    }
    entry->pool = pool;
    entry->pool_link = &pool->owned_chunks;
    entry->pool_next = pool->owned_chunks;
    if (entry->pool_next) entry->pool_next->pool_link = &entry->pool_next;
    pool->owned_chunks = entry;
    size_t bucket = chunk_bucket(entry->base);
    entry->hash_next = chunk_index[bucket];
    entry->hash_link = &chunk_index[bucket];
    if (entry->hash_next) entry->hash_next->hash_link = &entry->hash_next;
    chunk_index[bucket] = entry;
    return entry;
}

/* The destroy path transfers both chains in constant time. Direct blocks
 * and cache overflow are reclaimed incrementally, without a teardown walk. */
static void reclaim_retired_chunk(chunk_chain_t* chain) {
    chunk_record_t* entry = chain->first;
    if (entry) {
        chain_remove(chain, entry);
        delete_chunk(entry);
    }
}

static void reclaim_arena_cache_overflow(void) {
    if (cached_arena_chunks.count > KEEL_CHUNK_POOL_CAP) {
        reclaim_retired_chunk(&cached_arena_chunks);
    }
}

static void drain_arena_cache(void) {
    lock_chunks();
    while (retired_oversized_chunks.first) reclaim_retired_chunk(&retired_oversized_chunks);
    while (cached_arena_chunks.first) reclaim_retired_chunk(&cached_arena_chunks);
    unlock_chunks();
}

static chunk_record_t* acquire_chunk(keel_chunk_pool_t* pool) {
    if (pool->closed) return NULL;
    chunk_record_t* entry;
    if (pool == &global_chunks && cached_arena_chunks.first) {
        entry = cached_arena_chunks.last;
        chain_remove(&cached_arena_chunks, entry);
        detach_arena(entry);
        reclaim_arena_cache_overflow();
        ++pool->total_reused;
    } else if (pool->free_count) {
        entry = find_chunk(pool->free_chunks[--pool->free_count]);
        pool->free_chunks[pool->free_count] = NULL;
        ++pool->total_reused;
    } else {
        entry = allocate_chunk(pool, KEEL_CHUNK_SIZE);
        if (!entry) return NULL;
        ++pool->total_allocated;
    }
    entry->kind = CHUNK_RAW;
    entry->state = CHUNK_LEASED;
    ++pool->checked_out;
    return entry;
}

static void release_chunk(chunk_record_t* entry, bool advise_reclaim) {
    keel_chunk_pool_t* pool = entry->pool;
    --pool->checked_out;
    if (entry->state == CHUNK_FROZEN) {
        entry->state = CHUNK_FROZEN_RETURNED;
        return;
    }
    if (pool->closed || pool->free_count == KEEL_CHUNK_POOL_CAP) {
        delete_chunk(entry);
        return;
    }
#if defined(MADV_FREE)
    if ((advise_reclaim || pool->free_count >= KEEL_CHUNK_POOL_RECLAIM_WATERMARK) &&
        madvise(entry->base, KEEL_CHUNK_SIZE, MADV_FREE) == 0) {
        ++pool->lazy_reclaims;
    }
#else
    (void)advise_reclaim;
#endif
    entry->kind = CHUNK_RAW;
    entry->slab = NULL;
    entry->state = CHUNK_CACHED;
    pool->free_chunks[pool->free_count++] = entry->base;
}

void keel_chunk_pool_init(keel_chunk_pool_t* pool) { memset(pool, 0, sizeof(*pool)); }

void* keel_chunk_pool_acquire_64k(keel_chunk_pool_t* pool) {
    if (!pool) return NULL;
    lock_chunks();
    chunk_record_t* entry = acquire_chunk(pool);
    void* base = entry ? entry->base : NULL;
    unlock_chunks();
    return base;
}

void keel_chunk_pool_release_64k(keel_chunk_pool_t* pool, void* chunk, bool madv_free) {
    if (!pool || !chunk) return;
    lock_chunks();
    chunk_record_t* entry = find_chunk(chunk);
    if (entry && entry->pool == pool &&
        (entry->state == CHUNK_LEASED || entry->state == CHUNK_FROZEN)) {
        release_chunk(entry, madv_free);
    }
    unlock_chunks();
}

void keel_chunk_pool_freeze_64k(keel_chunk_pool_t* pool, void* chunk) {
    if (!pool || !chunk) return;
    lock_chunks();
    chunk_record_t* entry = find_chunk(chunk);
    if (!pool->closed && entry && entry->pool == pool && entry->state == CHUNK_LEASED) {
        entry->state = CHUNK_FROZEN;
        if (pool->frozen_count < KEEL_CHUNK_POOL_CAP) {
            pool->frozen_chunks[pool->frozen_count++] = chunk;
        }
        ++pool->total_frozen;
    }
    unlock_chunks();
}

bool keel_chunk_pool_is_frozen(const keel_chunk_pool_t* pool, const void* chunk) {
    if (!pool || !chunk) return false;
    lock_chunks();
    chunk_record_t* entry = find_chunk(chunk);
    bool frozen = entry && entry->pool == pool &&
                  (entry->state == CHUNK_FROZEN || entry->state == CHUNK_FROZEN_RETURNED);
    unlock_chunks();
    return frozen;
}

keel_chunk_pool_stats_t keel_chunk_pool_stats(const keel_chunk_pool_t* pool) {
    keel_chunk_pool_stats_t stats = {0};
    if (!pool) return stats;
    lock_chunks();
    stats = (keel_chunk_pool_stats_t){
        pool->checked_out, pool->free_count, pool->closed ? 0 : pool->total_frozen,
        pool->total_allocated, pool->total_reused, pool->lazy_reclaims,
    };
    if (pool == &global_chunks) stats.cached_chunks += cached_arena_chunks.count;
    unlock_chunks();
    return stats;
}

keel_chunk_pool_stats_t keel_global_chunk_pool_stats(void) {
    return keel_chunk_pool_stats(&global_chunks);
}

void keel_chunk_pool_destroy(keel_chunk_pool_t* pool) {
    if (!pool) return;
    lock_chunks();
    pool->closed = true;
    chunk_record_t* entry = pool->owned_chunks;
    while (entry) {
        chunk_record_t* next = entry->pool_next;
        if (entry->state == CHUNK_CACHED || entry->state == CHUNK_FROZEN_RETURNED) {
            delete_chunk(entry);
        } else if (entry->state == CHUNK_FROZEN) {
            /* A native I/O owner may still access this address indefinitely. */
            --pool->checked_out;
            detach_chunk(entry);
        }
        entry = next;
    }
    memset(pool->free_chunks, 0, sizeof(pool->free_chunks));
    memset(pool->frozen_chunks, 0, sizeof(pool->frozen_chunks));
    pool->free_count = pool->frozen_count = 0;
    unlock_chunks();
}

#define ARENA_ALIGNMENT 64
#define ALIGN_TO(value, alignment) (((value) + (alignment) - 1) & ~((alignment) - 1))
#define ARENA_START ALIGN_TO(sizeof(keel_chunk_hdr_t), 16)
#define SLAB_START ALIGN_TO(sizeof(keel_chunk_hdr_t), ARENA_ALIGNMENT)

static void init_managed_chunk(chunk_record_t* entry, enum chunk_kind kind, uint64_t mgr_id) {
    keel_chunk_hdr_t* hdr = entry->base;
    memset(hdr, 0, sizeof(*hdr));
    hdr->generation = next_generation++;
    hdr->mgr_id = mgr_id;
    hdr->used_bytes = kind == CHUNK_SLAB ? SLAB_START : ARENA_START;
    entry->kind = kind;
}

#define ARENA_LARGE_THRESHOLD (60 * 1024)

static bool is_arena_chunk(const chunk_record_t* entry) {
    return entry->kind == CHUNK_ARENA || entry->kind == CHUNK_ARENA_LARGE;
}

static chunk_chain_t* arena_chain(chunk_record_t* entry) {
    return entry->kind == CHUNK_ARENA ? &entry->arena->available : &entry->arena->oversized;
}

static chunk_record_t* add_arena_chunk(arena_mgr_t* mgr, enum chunk_kind kind, size_t size) {
    chunk_record_t* entry;
    if (kind == CHUNK_ARENA) {
        entry = acquire_chunk(&global_chunks);
    } else {
        reclaim_retired_chunk(&retired_oversized_chunks);
        entry = allocate_chunk(&global_chunks, size);
        if (entry) ++global_chunks.checked_out;
    }
    if (!entry) return NULL;
    init_managed_chunk(entry, kind, mgr->public.mgr_id);
    if (mgr->public.generation) {
        ((keel_chunk_hdr_t*)entry->base)->generation = mgr->public.generation;
    }
    entry->arena = mgr->lease;
    ++mgr->lease->refs;
    chain_append(arena_chain(entry), entry);
    if (kind == CHUNK_ARENA) mgr->current = entry;
    return entry;
}

keel_chunk_mgr_t* keel_chunk_mgr_create(int64_t budget_bytes) {
    arena_mgr_t* mgr = calloc(1, sizeof(*mgr));
    if (!mgr) return NULL;
    mgr->lease = calloc(1, sizeof(*mgr->lease));
    if (!mgr->lease) { free(mgr); return NULL; }
    mgr->lease->refs = 1;
    mgr->lease->stats.used_bytes = ARENA_START;
    mgr->public.budget_bytes = budget_bytes > 0 ? budget_bytes : (int64_t)KEEL_CHUNK_SIZE;
    lock_chunks();
    static bool cleanup_registered;
    if (!cleanup_registered) cleanup_registered = atexit(drain_arena_cache) == 0;
    mgr->public.mgr_id = next_mgr_id++;
    chunk_record_t* entry = add_arena_chunk(mgr, CHUNK_ARENA, KEEL_CHUNK_SIZE);
    if (entry) {
        mgr->public.chunk = entry->base;
        mgr->public.generation = mgr->public.chunk->generation;
    }
    unlock_chunks();
    if (!entry) { free(mgr->lease); free(mgr); return NULL; }
    return &mgr->public;
}

void keel_chunk_mgr_destroy(keel_chunk_mgr_t* mgr) {
    if (!mgr) return;
    arena_mgr_t* impl = (arena_mgr_t*)mgr;
    lock_chunks();
    arena_lease_t* lease = impl->lease;
    if (lease) {
        mgr->chunk->destroyed = true;
        mgr->chunk->live_objects = 0;
        mgr->chunk = NULL;
        impl->current = NULL;
        impl->lease = NULL;
        lease->retired = true;
        global_chunks.checked_out -= lease->available.count + lease->oversized.count;
        chain_splice(&cached_arena_chunks, &lease->available);
        chain_splice(&retired_oversized_chunks, &lease->oversized);
        release_arena_lease(lease);
        reclaim_arena_cache_overflow();
        reclaim_retired_chunk(&retired_oversized_chunks);
    }
    unlock_chunks();
}

void keel_chunk_mgr_dispose(keel_chunk_mgr_t* mgr) {
    keel_chunk_mgr_destroy(mgr);
    free(mgr);
}

keel_chunk_mgr_stats_t keel_chunk_mgr_stats(const keel_chunk_mgr_t* mgr) {
    keel_chunk_mgr_stats_t stats = {0};
    if (!mgr) return stats;
    lock_chunks();
    const arena_lease_t* lease = ((const arena_mgr_t*)mgr)->lease;
    if (lease) stats = lease->stats;
    unlock_chunks();
    return stats;
}

keel_managed_ref_t keel_chunk_mgr_alloc(keel_chunk_mgr_t* mgr, size_t size) {
    keel_managed_ref_t ref = {NULL, 0};
    if (!mgr || size > SIZE_MAX - KEEL_CHUNK_SIZE - ARENA_START ||
        size > INT64_MAX - KEEL_CHUNK_SIZE) return ref;
    int64_t aligned = (int64_t)ALIGN_TO(size ? size : 1, ARENA_ALIGNMENT);
    arena_mgr_t* impl = (arena_mgr_t*)mgr;
    lock_chunks();
    arena_lease_t* lease = impl->lease;
    if (lease) {
        chunk_record_t* entry = impl->current;
        keel_chunk_hdr_t* hdr = entry->base;
        bool oversized = size > ARENA_LARGE_THRESHOLD;
        bool grow = oversized || hdr->used_bytes > (int64_t)KEEL_CHUNK_SIZE - aligned;
        int64_t charge = aligned + (grow ? (int64_t)ARENA_START : 0);
        if (charge <= mgr->budget_bytes - lease->stats.used_bytes) {
            if (grow) {
                size_t block = oversized ? ALIGN_TO(aligned + ARENA_START, KEEL_CHUNK_SIZE) : KEEL_CHUNK_SIZE;
                enum chunk_kind kind = oversized ? CHUNK_ARENA_LARGE : CHUNK_ARENA;
                entry = add_arena_chunk(impl, kind, block);
            }
            if (entry) {
                hdr = entry->base;
                ref = (keel_managed_ref_t){(uint8_t*)hdr + hdr->used_bytes, hdr->generation};
                hdr->used_bytes += aligned;
                ++hdr->live_objects;
                lease->stats.used_bytes += charge;
                ++lease->stats.live_objects;
            }
        }
    }
    unlock_chunks();
    return ref;
}

static bool arena_contains(const keel_chunk_hdr_t* hdr, const void* ptr) {
    uintptr_t offset = (uintptr_t)ptr - (uintptr_t)hdr;
    return offset >= ARENA_START && offset < (uintptr_t)hdr->used_bytes;
}

bool keel_chunk_validate(keel_managed_ref_t ref) {
    if (!ref.ptr) return false;
    lock_chunks();
    keel_chunk_hdr_t* hdr = keel_chunk_from_ptr(ref.ptr);
    chunk_record_t* entry = find_chunk(hdr);
    bool valid = entry && is_arena_chunk(entry) && !entry->arena->retired &&
                 hdr->generation == ref.generation && arena_contains(hdr, ref.ptr);
    unlock_chunks();
    return valid;
}

typedef struct keel_pool_slot {
    struct keel_pool_slot* next_free;
    keel_pool_slab_t* slab;
    uint64_t generation;
    bool live;
} pool_slot_t;

struct keel_pool_mgr {
    size_t stride;
    size_t slots_per_slab;
    keel_pool_slab_t* slabs;
    pool_slot_t* free_slots;
    keel_pool_mgr_stats_t stats;
};

struct keel_pool_slab {
    keel_pool_slab_t* next;
    keel_pool_mgr_t* mgr;
    chunk_record_t* entry;
    pool_slot_t slots[];
};

keel_pool_mgr_t* keel_pool_mgr_create(size_t object_size) {
    if (!object_size || object_size > KEEL_CHUNK_SIZE - SLAB_START) return NULL;
    keel_pool_mgr_t* mgr = calloc(1, sizeof(*mgr));
    if (mgr) {
        mgr->stride = ALIGN_TO(object_size, ARENA_ALIGNMENT);
        mgr->slots_per_slab = (KEEL_CHUNK_SIZE - SLAB_START) / mgr->stride;
    }
    return mgr;
}

static bool add_slab(keel_pool_mgr_t* mgr) {
    size_t count = mgr->slots_per_slab;
    keel_pool_slab_t* slab = calloc(1, sizeof(*slab) + count * sizeof(pool_slot_t));
    if (!slab) return false;
    chunk_record_t* entry = acquire_chunk(&global_chunks);
    if (!entry) { free(slab); return false; }
    init_managed_chunk(entry, CHUNK_SLAB, 0);
    entry->slab = slab;
    slab->entry = entry;
    slab->mgr = mgr;
    slab->next = mgr->slabs;
    mgr->slabs = slab;
    for (size_t i = count; i > 0; --i) {
        pool_slot_t* slot = &slab->slots[i - 1];
        slot->slab = slab;
        slot->next_free = mgr->free_slots;
        mgr->free_slots = slot;
    }
    ++mgr->stats.slab_count;
    mgr->stats.capacity += count;
    return true;
}

keel_managed_ref_t keel_pool_mgr_alloc_raw(keel_pool_mgr_t* mgr) {
    keel_managed_ref_t ref = {NULL, 0};
    if (!mgr) return ref;
    lock_chunks();
    if (mgr->free_slots || add_slab(mgr)) {
        pool_slot_t* slot = mgr->free_slots;
        mgr->free_slots = slot->next_free;
        if (slot->generation) ++mgr->stats.total_reused;
        slot->generation = next_generation++;
        slot->live = true;
        ++mgr->stats.live_objects;
        size_t offset = SLAB_START + (size_t)(slot - slot->slab->slots) * mgr->stride;
        ref = (keel_managed_ref_t){(uint8_t*)slot->slab->entry->base + offset, slot->generation};
    }
    unlock_chunks();
    return ref;
}

static pool_slot_t* slab_slot(keel_pool_slab_t* slab, const void* ptr) {
    uintptr_t offset = (uintptr_t)ptr - (uintptr_t)slab->entry->base;
    if (offset < SLAB_START) return NULL;
    offset -= SLAB_START;
    size_t index = offset / slab->mgr->stride;
    if (index >= slab->mgr->slots_per_slab || offset % slab->mgr->stride) return NULL;
    return &slab->slots[index];
}

static pool_slot_t* live_pool_slot(const keel_pool_mgr_t* mgr, keel_managed_ref_t ref) {
    chunk_record_t* entry = find_chunk(keel_chunk_from_ptr(ref.ptr));
    if (!entry || entry->kind != CHUNK_SLAB || entry->slab->mgr != mgr) return NULL;
    pool_slot_t* slot = slab_slot(entry->slab, ref.ptr);
    return slot && slot->live && slot->generation == ref.generation ? slot : NULL;
}

bool keel_pool_mgr_free_raw(keel_pool_mgr_t* mgr, keel_managed_ref_t ref) {
    if (!mgr || !ref.ptr) return false;
    lock_chunks();
    pool_slot_t* slot = live_pool_slot(mgr, ref);
    bool freed = false;
    if (slot) {
        size_t index = (size_t)(slot - slot->slab->slots);
        keel_chunk_hdr_t* hdr = slot->slab->entry->base;
        if (!hdr->slot_borrows[index]) {
            slot->live = false;
            slot->next_free = mgr->free_slots;
            mgr->free_slots = slot;
            --mgr->stats.live_objects;
            freed = true;
        }
    }
    unlock_chunks();
    return freed;
}

bool keel_pool_mgr_validate(const keel_pool_mgr_t* mgr, keel_managed_ref_t ref) {
    if (!mgr || !ref.ptr) return false;
    lock_chunks();
    bool valid = live_pool_slot(mgr, ref) != NULL;
    unlock_chunks();
    return valid;
}

keel_pool_mgr_stats_t keel_pool_mgr_stats(const keel_pool_mgr_t* mgr) {
    keel_pool_mgr_stats_t stats = {0};
    if (!mgr) return stats;
    lock_chunks();
    stats = mgr->stats;
    unlock_chunks();
    return stats;
}

bool keel_pool_mgr_destroy(keel_pool_mgr_t* mgr) {
    if (!mgr) return true;
    lock_chunks();
    if (mgr->stats.active_borrows) {
        unlock_chunks();
        return false;
    }
    while (mgr->slabs) {
        keel_pool_slab_t* slab = mgr->slabs;
        mgr->slabs = slab->next;
        release_chunk(slab->entry, false);
        free(slab);
    }
    unlock_chunks();
    free(mgr);
    return true;
}

static bool borrow_slot(chunk_record_t* entry, const void* ptr, const uint64_t* generation,
                        bool ending, size_t* index) {
    keel_chunk_hdr_t* hdr = entry->base;
    if (is_arena_chunk(entry) && (ending || !entry->arena->retired) &&
        (!generation || hdr->generation == *generation) && arena_contains(hdr, ptr)) {
        *index = ((uintptr_t)ptr - (uintptr_t)hdr) / ARENA_ALIGNMENT;
        return true;
    }
    if (entry->kind == CHUNK_SLAB) {
        pool_slot_t* slot = slab_slot(entry->slab, ptr);
        if (slot && slot->live && (!generation || slot->generation == *generation)) {
            *index = (size_t)(slot - entry->slab->slots);
            return true;
        }
    }
    return false;
}

static bool adjust_borrow(const void* ptr, const uint64_t* generation, bool write, bool ending) {
    if (!ptr) return false;
    lock_chunks();
    chunk_record_t* entry = find_chunk(keel_chunk_from_ptr(ptr));
    size_t index;
    bool changed = false;
    if (entry && borrow_slot(entry, ptr, generation, ending, &index)) {
        keel_chunk_hdr_t* hdr = entry->base;
        int8_t count = hdr->slot_borrows[index];
        changed = write ? count == (ending ? -1 : 0)
                        : (ending ? count > 0 : count >= 0 && count < INT8_MAX);
        if (changed) {
            int delta = ending ? -1 : 1;
            hdr->slot_borrows[index] = write ? (ending ? 0 : -1) : count + delta;
            hdr->active_borrows += delta;
            if (entry->kind == CHUNK_SLAB) {
                if (ending) --entry->slab->mgr->stats.active_borrows;
                else ++entry->slab->mgr->stats.active_borrows;
            } else {
                arena_lease_t* lease = entry->arena;
                lease->stats.active_borrows += delta;
                if (!ending && hdr->active_borrows == 1) {
                    chain_remove(arena_chain(entry), entry);
                } else if (ending && hdr->active_borrows == 0) {
                    if (!lease->retired) {
                        chain_append(arena_chain(entry), entry);
                    } else {
                        --global_chunks.checked_out;
                        if (entry->kind == CHUNK_ARENA) {
                            chain_append(&cached_arena_chunks, entry);
                            reclaim_arena_cache_overflow();
                        } else {
                            delete_chunk(entry);
                        }
                    }
                }
            }
        }
    }
    unlock_chunks();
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

void keel_fixed_buf_alloc_init(keel_fixed_buf_alloc_t* fba, uint8_t* buf, size_t cap) {
    fba->buf = buf;
    fba->cap = cap;
    fba->offset = 0;
}

void keel_fixed_buf_alloc_reset(keel_fixed_buf_alloc_t* fba) { fba->offset = 0; }

static void* fba_alloc_fn(void* ctx, keel_layout_t layout, keel_alloc_err_t* err) {
    keel_fixed_buf_alloc_t* fba = (keel_fixed_buf_alloc_t*)ctx;
    if (!fba || layout.size == 0 || !is_pow2(layout.align)) {
        if (err) *err = KEEL_ALLOC_INVALID_LAYOUT;
        return NULL;
    }
    size_t aligned_off = (fba->offset + layout.align - 1) & ~(layout.align - 1);
    if (aligned_off + layout.size > fba->cap) {
        if (err) *err = KEEL_ALLOC_OOM;
        return NULL;
    }
    void* p = fba->buf + aligned_off;
    fba->offset = aligned_off + layout.size;
    if (err) *err = KEEL_ALLOC_OK;
    return p;
}

static bool fba_try_resize_fn(void* ctx, void* ptr, size_t old_size, size_t align, size_t new_size) {
    (void)ctx; (void)align;
    return ptr != NULL && new_size <= old_size;
}

static void* fba_realloc_fn(void* ctx, void* ptr, size_t old_size, size_t align, size_t new_size, keel_alloc_err_t* err) {
    void* np = fba_alloc_fn(ctx, (keel_layout_t){new_size, align}, err);
    if (!np) return NULL;
    if (ptr && old_size > 0) memcpy(np, ptr, old_size < new_size ? old_size : new_size);
    return np;
}

static void fba_free_fn(void* ctx, void* ptr, size_t size, size_t align) {
    (void)ctx; (void)ptr; (void)size; (void)align;
}

keel_allocator_t keel_fixed_buf_allocator(keel_fixed_buf_alloc_t* fba) {
    keel_allocator_t a = {fba, fba_alloc_fn, fba_try_resize_fn, fba_realloc_fn, fba_free_fn};
    return a;
}

void keel_fault_alloc_init(keel_fault_alloc_t* fa, keel_allocator_t inner, size_t fail_after_allocs, size_t max_bytes) {
    memset(fa, 0, sizeof(*fa));
    fa->inner = inner;
    fa->fail_after_allocs = fail_after_allocs;
    fa->max_bytes = max_bytes;
    fa->fail_enabled = true;
}

static void* fault_alloc_fn(void* ctx, keel_layout_t layout, keel_alloc_err_t* err) {
    keel_fault_alloc_t* fa = (keel_fault_alloc_t*)ctx;
    if (fa->fail_enabled &&
        (fa->alloc_count >= fa->fail_after_allocs ||
         (fa->max_bytes > 0 && fa->used_bytes + layout.size > fa->max_bytes))) {
        fa->injected_failures++;
        if (err) *err = KEEL_ALLOC_OOM;
        return NULL;
    }
    void* p = fa->inner.alloc(fa->inner.ctx, layout, err);
    if (p) {
        fa->alloc_count++;
        fa->used_bytes += layout.size;
    }
    return p;
}

static bool fault_try_resize_fn(void* ctx, void* ptr, size_t old_size, size_t align, size_t new_size) {
    keel_fault_alloc_t* fa = (keel_fault_alloc_t*)ctx;
    return fa->inner.try_resize(fa->inner.ctx, ptr, old_size, align, new_size);
}

static void* fault_realloc_fn(void* ctx, void* ptr, size_t old_size, size_t align, size_t new_size, keel_alloc_err_t* err) {
    keel_fault_alloc_t* fa = (keel_fault_alloc_t*)ctx;
    if (fa->fail_enabled &&
        (fa->alloc_count >= fa->fail_after_allocs ||
         (fa->max_bytes > 0 && fa->used_bytes + new_size > fa->max_bytes))) {
        fa->injected_failures++;
        if (err) *err = KEEL_ALLOC_OOM;
        return NULL;
    }
    void* p = fa->inner.realloc(fa->inner.ctx, ptr, old_size, align, new_size, err);
    if (p) {
        fa->alloc_count++;
        if (new_size > old_size) fa->used_bytes += (new_size - old_size);
    }
    return p;
}

static void fault_free_fn(void* ctx, void* ptr, size_t size, size_t align) {
    keel_fault_alloc_t* fa = (keel_fault_alloc_t*)ctx;
    if (ptr && fa->used_bytes >= size) fa->used_bytes -= size;
    fa->inner.free(fa->inner.ctx, ptr, size, align);
}

keel_allocator_t keel_fault_allocator(keel_fault_alloc_t* fa) {
    keel_allocator_t a = {fa, fault_alloc_fn, fault_try_resize_fn, fault_realloc_fn, fault_free_fn};
    return a;
}
