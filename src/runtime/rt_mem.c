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
enum arena_state {
    ARENA_PRIVATE, ARENA_PRIVATE_BUSY, ARENA_SHARED, ARENA_SHARED_BUSY,
    ARENA_RETIRED_CACHED, ARENA_RETIRED_SHARED
};
enum { ARENA_BOUND = 1, ARENA_PINNED = 2 };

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
    atomic_uint binding;
    arena_lease_t* arena;
} chunk_record_t;

typedef struct {
    chunk_record_t* first;
    chunk_record_t* last;
    size_t count;
} chunk_chain_t;

struct arena_lease {
    chunk_chain_t available;
    chunk_chain_t oversized;
    keel_chunk_mgr_stats_t stats;
    atomic_int state;
    /* Shared chunks keep the combined manager and lease alive after dispose. */
    size_t refs;
};

typedef struct {
    keel_chunk_mgr_t public;
    arena_lease_t lease;
    chunk_record_t* current;
    uint64_t owner_id;
} arena_mgr_t;

#define ARENA_CACHE_CAP 8
#define ARENA_CACHE_HOT_CHUNKS 4
#define ARENA_ID_BATCH 256

typedef struct arena_cache {
    struct arena_cache* next;
    chunk_record_t* chunks[ARENA_CACHE_CAP];
    arena_mgr_t* managers[ARENA_CACHE_CAP];
    atomic_uint chunk_count;
    unsigned manager_count;
    _Atomic uint64_t reused;
    uint64_t next_id;
    unsigned ids_left;
} arena_cache_t;

#define CHUNK_BUCKETS 1024
static chunk_record_t* chunk_index[CHUNK_BUCKETS];
static keel_chunk_pool_t global_chunks;
static chunk_chain_t cached_arena_chunks;
static _Atomic uint64_t next_generation = 1;
static _Atomic uint64_t next_owner_id = 1;
static KEEL_THREAD_LOCAL uint64_t owner_id;
#if !defined(_WIN32)
static KEEL_THREAD_LOCAL arena_cache_t* local_cache;
#endif
static arena_cache_t* arena_caches;

/* The gate protects the address index, pools, and shared reference counts.
 * Live arena metadata requires exclusive admission through the lease state.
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

static void release_arena_lease(arena_lease_t* lease) {
    if (--lease->refs == 0) free((char*)lease - offsetof(arena_mgr_t, lease));
}

static void detach_arena(chunk_record_t* entry) {
    if (!entry->arena) return;
    atomic_store_explicit(&entry->binding, 0, memory_order_relaxed);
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
    atomic_init(&entry->binding, 0);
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

static void delete_first_chunk(chunk_chain_t* chain) {
    chunk_record_t* entry = chain->first;
    if (entry) {
        chain_remove(chain, entry);
        delete_chunk(entry);
    }
}

static bool advise_chunk_reclaim(void* base) {
#if defined(MADV_FREE)
    return madvise(base, KEEL_CHUNK_SIZE, MADV_FREE) == 0;
#elif defined(MADV_DONTNEED)
    return madvise(base, KEEL_CHUNK_SIZE, MADV_DONTNEED) == 0;
#else
    (void)base;
    return false;
#endif
}

static void reclaim_arena_cache_overflow(void) {
    while (cached_arena_chunks.count > KEEL_CHUNK_POOL_CAP) {
        delete_first_chunk(&cached_arena_chunks);
    }
}

static void destroy_thread_cache(arena_cache_t* cache) {
#if !defined(_WIN32)
    local_cache = NULL;
#endif
    lock_chunks();
    arena_cache_t** link = &arena_caches;
    while (*link != cache) link = &(*link)->next;
    *link = cache->next;
    unsigned count = atomic_load_explicit(&cache->chunk_count, memory_order_relaxed);
    global_chunks.checked_out -= count;
    global_chunks.total_reused += atomic_load_explicit(&cache->reused, memory_order_relaxed);
    for (unsigned i = 0; i < count; ++i) delete_chunk(cache->chunks[i]);
    unlock_chunks();
    for (unsigned i = 0; i < cache->manager_count; ++i) free(cache->managers[i]);
    free(cache);
}

static void drain_arena_cache(void);

#if defined(_WIN32)
static INIT_ONCE cache_once = INIT_ONCE_STATIC_INIT;
static DWORD cache_key;
static void CALLBACK exit_thread_cache(void* arg) {
    /* A later FLS callback can still dispose the thread's root arena. */
    FlsSetValue(cache_key, NULL);
    destroy_thread_cache(arg);
}
static BOOL CALLBACK create_cache_key(PINIT_ONCE once, PVOID arg, PVOID* context) {
    (void)once; (void)arg; (void)context;
    cache_key = FlsAlloc(exit_thread_cache);
    if (cache_key == FLS_OUT_OF_INDEXES) return FALSE;
    atexit(drain_arena_cache);
    return TRUE;
}
static bool init_cache_key(void) {
    return InitOnceExecuteOnce(&cache_once, create_cache_key, NULL, NULL) != 0;
}
/* FLS keeps the cleanup callback attached to the fiber that owns this cache. */
static arena_cache_t* current_cache(void) {
    return init_cache_key() ? FlsGetValue(cache_key) : NULL;
}
static bool set_cache(arena_cache_t* cache) { return FlsSetValue(cache_key, cache) != 0; }
#else
static pthread_once_t cache_once = PTHREAD_ONCE_INIT;
static pthread_key_t cache_key;
static bool cache_key_ready;
static void exit_thread_cache(void* arg) { destroy_thread_cache(arg); }
static void create_cache_key(void) {
    cache_key_ready = pthread_key_create(&cache_key, exit_thread_cache) == 0;
    atexit(drain_arena_cache);
}
static bool init_cache_key(void) {
    return pthread_once(&cache_once, create_cache_key) == 0 && cache_key_ready;
}
static arena_cache_t* current_cache(void) { return local_cache; }
static bool set_cache(arena_cache_t* cache) {
    if (pthread_setspecific(cache_key, cache) != 0) return false;
    local_cache = cache;
    return true;
}
#endif

static void drain_arena_cache(void) {
    arena_cache_t* cache = current_cache();
    if (cache && set_cache(NULL)) destroy_thread_cache(cache);
    lock_chunks();
    while (cached_arena_chunks.first) delete_first_chunk(&cached_arena_chunks);
    unlock_chunks();
}

static arena_cache_t* thread_cache(void) {
    arena_cache_t* cache = current_cache();
    if (cache || !init_cache_key()) return cache;
    cache = calloc(1, sizeof(*cache));
    if (!cache) return NULL;
    atomic_init(&cache->chunk_count, 0);
    atomic_init(&cache->reused, 0);
    if (!set_cache(cache)) { free(cache); return NULL; }
    lock_chunks();
    cache->next = arena_caches;
    arena_caches = cache;
    unlock_chunks();
    return cache;
}

static chunk_record_t* take_cached_chunk(arena_cache_t* cache) {
    if (!cache) return NULL;
    unsigned count = atomic_load_explicit(&cache->chunk_count, memory_order_relaxed);
    if (!count) return NULL;
    atomic_store_explicit(&cache->chunk_count, count - 1, memory_order_relaxed);
    uint64_t reused = atomic_load_explicit(&cache->reused, memory_order_relaxed);
    atomic_store_explicit(&cache->reused, reused + 1, memory_order_relaxed);
    return cache->chunks[count - 1];
}

static uint64_t new_arena_id(arena_cache_t* cache) {
    if (!cache) return atomic_fetch_add_explicit(&next_generation, 1, memory_order_relaxed);
    if (!cache->ids_left) {
        cache->next_id = atomic_fetch_add_explicit(&next_generation, ARENA_ID_BATCH,
                                                   memory_order_relaxed);
        cache->ids_left = ARENA_ID_BATCH;
    }
    --cache->ids_left;
    return cache->next_id++;
}

static chunk_record_t* acquire_chunk(keel_chunk_pool_t* pool) {
    if (pool->closed) return NULL;
    chunk_record_t* entry;
    if (pool == &global_chunks && cached_arena_chunks.first) {
        entry = cached_arena_chunks.last;
        chain_remove(&cached_arena_chunks, entry);
        detach_arena(entry);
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
    if ((advise_reclaim || pool->free_count >= KEEL_CHUNK_POOL_RECLAIM_WATERMARK) &&
        advise_chunk_reclaim(entry->base)) ++pool->lazy_reclaims;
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
    if (pool == &global_chunks) {
        stats.cached_chunks += cached_arena_chunks.count;
        /* Chunks held by a TLS cache remain indexed and reserved from the pool. */
        for (arena_cache_t* cache = arena_caches; cache; cache = cache->next) {
            unsigned cached = atomic_load_explicit(&cache->chunk_count, memory_order_relaxed);
            stats.checked_out -= cached;
            stats.cached_chunks += cached;
            stats.total_reused += atomic_load_explicit(&cache->reused, memory_order_relaxed);
        }
    }
    unlock_chunks();
    return stats;
}

keel_chunk_pool_stats_t keel_global_chunk_pool_stats(void) {
    return keel_chunk_pool_stats(&global_chunks);
}

void keel_chunk_pool_reclaim_idle(void) {
    arena_cache_t* cache = current_cache();
    if (cache) {
        unsigned count = atomic_exchange_explicit(&cache->chunk_count, 0, memory_order_acq_rel);
        if (count) {
            lock_chunks();
            global_chunks.checked_out -= count;
            for (unsigned i = 0; i < count; ++i) delete_chunk(cache->chunks[i]);
            unlock_chunks();
        }
    }
    lock_chunks();
    while (cached_arena_chunks.first) delete_first_chunk(&cached_arena_chunks);
    unlock_chunks();
}

size_t keel_chunk_pool_cached_count(void) {
    size_t count;
    lock_chunks();
    count = cached_arena_chunks.count;
    for (arena_cache_t* cache = arena_caches; cache; cache = cache->next) {
        count += atomic_load_explicit(&cache->chunk_count, memory_order_relaxed);
    }
    unlock_chunks();
    return count;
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
#define ARENA_BYTE_ALIGNMENT 16
#define ALIGN_TO(value, alignment) (((value) + (alignment) - 1) & ~((alignment) - 1))
#define ARENA_START ALIGN_TO(sizeof(keel_chunk_hdr_t), ARENA_ALIGNMENT)
#define SLAB_START ARENA_START
#define ARENA_LARGE_THRESHOLD (60 * 1024)

static bool is_arena_chunk(const chunk_record_t* entry) {
    return entry->kind == CHUNK_ARENA || entry->kind == CHUNK_ARENA_LARGE;
}

static chunk_chain_t* arena_chain(chunk_record_t* entry) {
    return entry->kind == CHUNK_ARENA ? &entry->arena->available : &entry->arena->oversized;
}

/* A caller holding admission must release it before taking chunk_gate. */
static enum arena_state admit_arena(arena_lease_t* lease) {
    int state = atomic_load_explicit(&lease->state, memory_order_acquire);
    for (;;) {
        if (state == ARENA_PRIVATE_BUSY || state == ARENA_SHARED_BUSY) {
            state = atomic_load_explicit(&lease->state, memory_order_acquire);
            continue;
        }
        int busy;
        if (state == ARENA_PRIVATE) busy = ARENA_PRIVATE_BUSY;
        else if (state == ARENA_SHARED) busy = ARENA_SHARED_BUSY;
        else return state;
        if (atomic_compare_exchange_strong_explicit(&lease->state, &state, busy,
                                                    memory_order_acquire, memory_order_acquire)) {
            return busy;
        }
    }
}

static void publish_arena(arena_lease_t* lease, enum arena_state state) {
    atomic_store_explicit(&lease->state, state, memory_order_release);
}

static void leave_arena(arena_lease_t* lease, enum arena_state state) {
    if (state == ARENA_PRIVATE_BUSY) publish_arena(lease, ARENA_PRIVATE);
    if (state == ARENA_SHARED_BUSY) publish_arena(lease, ARENA_SHARED);
}

/* Chunks are indexed before binding. Exclusive admission is enough to clear
 * the borrow slots and publish the transition on this arena alone. */
static enum arena_state share_arena(arena_lease_t* lease) {
    const chunk_chain_t* chains[] = {&lease->available, &lease->oversized};
    for (size_t i = 0; i < sizeof(chains) / sizeof(chains[0]); ++i) {
        for (chunk_record_t* entry = chains[i]->first; entry; entry = entry->arena_next) {
            keel_chunk_hdr_t* hdr = entry->base;
            memset(hdr->slot_borrows, 0, sizeof(hdr->slot_borrows));
        }
        lease->refs += chains[i]->count;
    }
    publish_arena(lease, ARENA_SHARED_BUSY);
    return ARENA_SHARED_BUSY;
}

static enum arena_state admit_manager(arena_mgr_t* mgr) {
    enum arena_state state = admit_arena(&mgr->lease);
    if (state == ARENA_PRIVATE_BUSY && mgr->owner_id != owner_id) return share_arena(&mgr->lease);
    return state;
}

static chunk_record_t* acquire_arena_chunk(enum chunk_kind kind, size_t size) {
    chunk_record_t* entry;
    if (kind == CHUNK_ARENA) {
        entry = acquire_chunk(&global_chunks);
    } else {
        entry = allocate_chunk(&global_chunks, size);
        if (entry) ++global_chunks.checked_out;
    }
    if (entry) entry->kind = kind;
    return entry;
}

static void bind_arena_chunk(arena_mgr_t* mgr, chunk_record_t* entry, bool shared) {
    keel_chunk_hdr_t* hdr = entry->base;
    hdr->mgr_id = mgr->public.mgr_id;
    hdr->generation = mgr->public.generation;
    hdr->used_bytes = ARENA_START;
    hdr->live_objects = 0;
    hdr->active_borrows = 0;
    hdr->destroyed = false;
    if (shared) {
        memset(hdr->slot_borrows, 0, sizeof(hdr->slot_borrows));
        ++mgr->lease.refs;
    }
    entry->arena = &mgr->lease;
    chain_append(arena_chain(entry), entry);
    if (entry->kind == CHUNK_ARENA) mgr->current = entry;
    atomic_store_explicit(&entry->binding, ARENA_BOUND, memory_order_release);
}

keel_chunk_mgr_t* keel_chunk_mgr_create(int64_t budget_bytes) {
    arena_cache_t* cache = thread_cache();
    arena_mgr_t* mgr;
    if (cache && cache->manager_count) {
        mgr = cache->managers[--cache->manager_count];
        publish_arena(&mgr->lease, ARENA_PRIVATE_BUSY);
    } else {
        mgr = malloc(sizeof(*mgr));
        if (!mgr) return NULL;
        atomic_init(&mgr->lease.state, ARENA_PRIVATE_BUSY);
    }
    chunk_record_t* entry = take_cached_chunk(cache);
    if (!entry) {
        lock_chunks();
        entry = acquire_arena_chunk(CHUNK_ARENA, KEEL_CHUNK_SIZE);
        unlock_chunks();
        if (!entry) { free(mgr); return NULL; }
    }
    if (!owner_id) owner_id = atomic_fetch_add_explicit(&next_owner_id, 1, memory_order_relaxed);
    mgr->owner_id = owner_id;
    uint64_t id = new_arena_id(cache);
    mgr->public = (keel_chunk_mgr_t){entry->base, id, id,
                                    budget_bytes > 0 ? budget_bytes : (int64_t)KEEL_CHUNK_SIZE};
    mgr->lease.available = (chunk_chain_t){0};
    mgr->lease.oversized = (chunk_chain_t){0};
    mgr->lease.stats = (keel_chunk_mgr_stats_t){.used_bytes = ARENA_START};
    mgr->lease.refs = 1;
    bind_arena_chunk(mgr, entry, false);
    publish_arena(&mgr->lease, ARENA_PRIVATE);
    return &mgr->public;
}

static void clear_arena_handle(arena_mgr_t* mgr) {
    mgr->public.chunk->destroyed = true;
    mgr->public.chunk->live_objects = 0;
    mgr->public.chunk = NULL;
    mgr->current = NULL;
}

static void retire_cached(arena_mgr_t* mgr, arena_cache_t* cache, unsigned cached) {
    arena_lease_t* lease = &mgr->lease;
    bool pinned = false;
    for (chunk_record_t* entry = lease->available.first; entry; entry = entry->arena_next) {
        unsigned old = atomic_fetch_and_explicit(&entry->binding, ~ARENA_BOUND, memory_order_acq_rel);
        pinned |= (old & ARENA_PINNED) != 0;
    }
    clear_arena_handle(mgr);
    lease->refs = 1;
    publish_arena(lease, ARENA_RETIRED_CACHED);
    if (pinned) {
        /* The lookup holds the gate until it drops its pin. Publish retirement
         * first so a lookup waiting for admission cannot deadlock with us. */
        lock_chunks();
        unlock_chunks();
    }
    for (chunk_record_t* entry = lease->available.first; entry; entry = entry->arena_next) {
        entry->arena = NULL;
        cache->chunks[cached++] = entry;
    }
    atomic_store_explicit(&cache->chunk_count, cached, memory_order_relaxed);
}

static void retire_shared(arena_mgr_t* mgr) {
    arena_lease_t* lease = &mgr->lease;
    clear_arena_handle(mgr);
    publish_arena(lease, ARENA_RETIRED_SHARED);
    global_chunks.checked_out -= lease->available.count + lease->oversized.count;
    while (lease->available.first) {
        chunk_record_t* entry = lease->available.first;
        chain_remove(&lease->available, entry);
        if (cached_arena_chunks.count >= KEEL_CHUNK_POOL_CAP) {
            delete_chunk(entry);
            continue;
        }
        if (cached_arena_chunks.count >= KEEL_CHUNK_POOL_RECLAIM_WATERMARK &&
            advise_chunk_reclaim(entry->base)) ++global_chunks.lazy_reclaims;
        chain_append(&cached_arena_chunks, entry);
    }
    reclaim_arena_cache_overflow();
    while (lease->oversized.first) delete_first_chunk(&lease->oversized);
}

static bool try_retire_cached(arena_mgr_t* mgr) {
    arena_lease_t* lease = &mgr->lease;
    enum arena_state state = admit_manager(mgr);
    if (state != ARENA_PRIVATE_BUSY && state != ARENA_SHARED_BUSY) return state == ARENA_RETIRED_CACHED;
    arena_cache_t* cache = current_cache();
    if (cache && !lease->oversized.count && !lease->stats.active_borrows) {
        unsigned cached = atomic_load_explicit(&cache->chunk_count, memory_order_relaxed);
        if (cached <= ARENA_CACHE_HOT_CHUNKS &&
            lease->available.count <= ARENA_CACHE_HOT_CHUNKS - cached) {
            retire_cached(mgr, cache, cached);
            return true;
        }
    }
    leave_arena(lease, state);
    return false;
}

static void finish_arena(keel_chunk_mgr_t* mgr, bool dispose) {
    if (!mgr) return;
    arena_mgr_t* impl = (arena_mgr_t*)mgr;
    arena_lease_t* lease = &impl->lease;
    if (try_retire_cached(impl)) {
        if (dispose) {
            arena_cache_t* cache = current_cache();
            if (cache && cache->manager_count < ARENA_CACHE_CAP) {
                cache->managers[cache->manager_count++] = impl;
            } else {
                free(impl);
            }
        }
        return;
    }
    lock_chunks();
    enum arena_state state = admit_arena(lease);
    if (state == ARENA_PRIVATE_BUSY) state = share_arena(lease);
    if (state == ARENA_SHARED_BUSY) retire_shared(impl);
    /* A locally retired handle has already closed its bindings.
     * Dispose requires any concurrent handle operations to have finished. */
    if (dispose) release_arena_lease(lease);
    unlock_chunks();
}

void keel_chunk_mgr_destroy(keel_chunk_mgr_t* mgr) { finish_arena(mgr, false); }
void keel_chunk_mgr_dispose(keel_chunk_mgr_t* mgr) { finish_arena(mgr, true); }

keel_chunk_mgr_stats_t keel_chunk_mgr_stats(const keel_chunk_mgr_t* mgr) {
    keel_chunk_mgr_stats_t stats = {0};
    if (!mgr) return stats;
    arena_mgr_t* impl = (arena_mgr_t*)mgr;
    arena_lease_t* lease = &impl->lease;
    enum arena_state state = admit_manager(impl);
    if (state == ARENA_PRIVATE_BUSY || state == ARENA_SHARED_BUSY) stats = lease->stats;
    leave_arena(lease, state);
    return stats;
}

static keel_managed_ref_t arena_alloc(arena_mgr_t* mgr, size_t size, size_t alignment,
                                      bool shared, bool locked, bool* needs_gate) {
    keel_managed_ref_t ref = {NULL, 0};
    arena_lease_t* lease = &mgr->lease;
    chunk_record_t* entry = mgr->current;
    keel_chunk_hdr_t* hdr = entry->base;
    int64_t start = (int64_t)ALIGN_TO((size_t)hdr->used_bytes, alignment);
    int64_t aligned = (int64_t)ALIGN_TO(size ? size : 1, alignment);
    bool oversized = size > ARENA_LARGE_THRESHOLD;
    bool grow = oversized || start > (int64_t)KEEL_CHUNK_SIZE - aligned;
    int64_t charge = aligned + (grow ? (int64_t)ARENA_START : start - hdr->used_bytes);
    if (charge > mgr->public.budget_bytes - lease->stats.used_bytes) return ref;
    if (grow) {
        entry = !oversized ? take_cached_chunk(current_cache()) : NULL;
        if (!entry) {
            if (!locked) { *needs_gate = true; return ref; }
            size_t block = oversized ? ALIGN_TO(aligned + ARENA_START, KEEL_CHUNK_SIZE) : KEEL_CHUNK_SIZE;
            entry = acquire_arena_chunk(oversized ? CHUNK_ARENA_LARGE : CHUNK_ARENA, block);
            if (!entry) return ref;
        }
        bind_arena_chunk(mgr, entry, shared);
        hdr = entry->base;
        start = ARENA_START;
    }
    ref = (keel_managed_ref_t){(uint8_t*)hdr + start, hdr->generation};
    hdr->used_bytes = start + aligned;
    ++hdr->live_objects;
    lease->stats.used_bytes += charge;
    ++lease->stats.live_objects;
    return ref;
}

static keel_managed_ref_t alloc_from_arena(keel_chunk_mgr_t* mgr, size_t size, size_t alignment) {
    keel_managed_ref_t ref = {NULL, 0};
    if (!mgr || size > SIZE_MAX - KEEL_CHUNK_SIZE - ARENA_START ||
        size > INT64_MAX - KEEL_CHUNK_SIZE) return ref;
    arena_mgr_t* impl = (arena_mgr_t*)mgr;
    arena_lease_t* lease = &impl->lease;
    bool needs_gate = false;
    enum arena_state state = admit_manager(impl);
    if (state != ARENA_PRIVATE_BUSY && state != ARENA_SHARED_BUSY) return ref;
    ref = arena_alloc(impl, size, alignment, state == ARENA_SHARED_BUSY, false, &needs_gate);
    leave_arena(lease, state);
    if (!needs_gate) return ref;
    lock_chunks();
    state = admit_manager(impl);
    if (state == ARENA_PRIVATE_BUSY || state == ARENA_SHARED_BUSY) {
        ref = arena_alloc(impl, size, alignment, state == ARENA_SHARED_BUSY, true, &needs_gate);
        leave_arena(lease, state);
    }
    unlock_chunks();
    return ref;
}

keel_managed_ref_t keel_chunk_mgr_alloc(keel_chunk_mgr_t* mgr, size_t size) {
    return alloc_from_arena(mgr, size, ARENA_ALIGNMENT);
}

void* keel_chunk_mgr_alloc_bytes(keel_chunk_mgr_t* mgr, size_t size) {
    return alloc_from_arena(mgr, size, ARENA_BYTE_ALIGNMENT).ptr;
}

static bool arena_contains(const keel_chunk_hdr_t* hdr, const void* ptr) {
    uintptr_t offset = (uintptr_t)ptr - (uintptr_t)hdr;
    return offset >= ARENA_START && offset < (uintptr_t)hdr->used_bytes;
}

/* chunk_gate pins the index record itself. Pin the binding before reading the
 * lease pointer, since cached retirement can detach it without the gate.
 * Keep shared admission for live refs, or the gate alone for retired borrows. */
static bool admit_arena_ref(chunk_record_t* entry, const void* ptr, const uint64_t* generation,
                            bool ending, enum arena_state* admitted) {
    unsigned expected = ARENA_BOUND;
    if (!atomic_compare_exchange_strong_explicit(&entry->binding, &expected, ARENA_BOUND | ARENA_PINNED,
                                                memory_order_acquire, memory_order_relaxed)) return false;
    arena_lease_t* lease = entry->arena;
    enum arena_state state = admit_arena(lease);
    const keel_chunk_hdr_t* hdr = entry->base;
    bool valid = (state == ARENA_SHARED_BUSY || (ending ? state == ARENA_RETIRED_SHARED
                                                       : state == ARENA_PRIVATE_BUSY)) &&
                 (!generation || hdr->generation == *generation) && arena_contains(hdr, ptr);
    if (valid) {
        *admitted = state == ARENA_PRIVATE_BUSY ? share_arena(lease) : state;
    } else {
        leave_arena(lease, state);
    }
    atomic_fetch_and_explicit(&entry->binding, ~ARENA_PINNED, memory_order_release);
    return valid;
}

bool keel_chunk_validate(keel_managed_ref_t ref) {
    if (!ref.ptr) return false;
    lock_chunks();
    chunk_record_t* entry = find_chunk(keel_chunk_from_ptr(ref.ptr));
    enum arena_state state;
    bool valid = entry && is_arena_chunk(entry) &&
                 admit_arena_ref(entry, ref.ptr, &ref.generation, false, &state);
    if (valid) leave_arena(entry->arena, state);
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
    keel_chunk_hdr_t* hdr = entry->base;
    memset(hdr, 0, sizeof(*hdr));
    hdr->generation = atomic_fetch_add_explicit(&next_generation, 1, memory_order_relaxed);
    hdr->used_bytes = SLAB_START;
    entry->kind = CHUNK_SLAB;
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
        slot->generation = atomic_fetch_add_explicit(&next_generation, 1, memory_order_relaxed);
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
                        bool ending, size_t* index, enum arena_state* state) {
    const keel_chunk_hdr_t* hdr = entry->base;
    if (is_arena_chunk(entry) && admit_arena_ref(entry, ptr, generation, ending, state)) {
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
    enum arena_state state = ARENA_RETIRED_SHARED;
    if (entry && borrow_slot(entry, ptr, generation, ending, &index, &state)) {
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
                    if (state == ARENA_SHARED_BUSY) {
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
        if (state == ARENA_SHARED_BUSY) leave_arena(entry->arena, state);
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
