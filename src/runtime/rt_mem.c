#include "keel/runtime/rt_alloc.h"
#include "keel/runtime/rt_mem.h"
#define KEEL_RT_WASM_INTERNAL
#include "keel/runtime/rt_wasm.h"

#if defined(__wasm__)
#define KEEL_THREAD_LOCAL KEEL_WASM_TLS
#else
#include "keel/runtime/rt_internal.h"
#include <stdlib.h>
#include <string.h>
#if defined(_WIN32)
#include <malloc.h>
#else
#include <sys/mman.h>
#endif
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

enum chunk_state { CHUNK_LEASED, CHUNK_CACHED, CHUNK_FROZEN, CHUNK_FROZEN_RETURNED };
enum chunk_kind { CHUNK_RAW, CHUNK_ARENA, CHUNK_ARENA_LARGE, CHUNK_SLAB, CHUNK_LOCAL_GC };
enum arena_state {
    ARENA_PRIVATE, ARENA_PRIVATE_BUSY, ARENA_SHARED, ARENA_SHARED_BUSY,
    ARENA_RETIRED_CACHED, ARENA_RETIRED_SHARED
};
enum { ARENA_BOUND = 1, ARENA_PINNED = 2 };

typedef struct keel_pool_slab keel_pool_slab_t;
typedef struct arena_lease arena_lease_t;
typedef struct keel_chunk_record {
    void* base;
#if defined(__wasm__)
    size_t pages;
#endif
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
    KEEL_RT_ATOMIC(unsigned int) binding;
    arena_lease_t* arena;
    arena_lease_t* origin;
    int8_t* legacy_borrows;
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
    KEEL_RT_ATOMIC(int) state;
    /* Shared chunks keep the combined manager and lease alive after dispose. */
    size_t refs;
};

typedef struct {
    keel_chunk_mgr_t public;
    arena_lease_t lease;
    chunk_record_t* current;
    uint64_t owner_id;
    uint32_t island_flags;
    bool modal;
} arena_mgr_t;

#define ARENA_CACHE_CAP 8
#define ARENA_CACHE_HOT_CHUNKS 4
#define ARENA_ID_BATCH 256

typedef struct arena_cache {
    struct arena_cache* next;
    chunk_record_t* chunks[ARENA_CACHE_CAP];
    arena_mgr_t* managers[ARENA_CACHE_CAP];
    KEEL_RT_ATOMIC(unsigned int) chunk_count;
    unsigned manager_count;
    KEEL_RT_ATOMIC(uint64_t) reused;
    uint64_t next_id;
    unsigned ids_left;
} arena_cache_t;

#define CHUNK_BUCKETS 1024
static chunk_record_t* chunk_index[CHUNK_BUCKETS];
static keel_chunk_pool_t global_chunks;
static chunk_chain_t cached_arena_chunks;

static KEEL_RT_ATOMIC(int) sanitize_mem;

void keel_mem_set_sanitize(bool enabled) {
    keel_rt_atomic_store(&sanitize_mem, enabled ? 2 : 1, memory_order_relaxed);
}

static bool sanitize_enabled(void) {
    int state = keel_rt_atomic_load(&sanitize_mem, memory_order_relaxed);
#if !defined(__wasm__)
    if (!state) {
        const char* value = getenv("KEEL_SANITIZE_MEM");
        int initial = value && *value && strcmp(value, "0") != 0 ? 2 : 1;
        if (keel_rt_atomic_cas(&sanitize_mem, &state, initial,
                                                    memory_order_relaxed, memory_order_relaxed)) {
            state = initial;
        }
    }
#endif
    return state == 2;
}
static KEEL_RT_ATOMIC(uint64_t) next_generation = 1;
static KEEL_RT_ATOMIC(uint64_t) next_owner_id = 1;
static KEEL_THREAD_LOCAL uint64_t owner_id;
#if !defined(_WIN32) && (!defined(__wasm__) || !defined(__wasm_atomics__))
static KEEL_THREAD_LOCAL arena_cache_t* local_cache;
#endif
static arena_cache_t* arena_caches;

/* The gate protects the address index, pools, and shared reference counts.
 * Live arena metadata requires exclusive admission through the lease state.
 * Borrow guards hold no gate while client code uses the object. */
#if defined(__wasm__)
static keel_wasm_lock_t chunk_gate;
static void lock_chunks(void) { keel_wasm_lock(&chunk_gate); }
static void unlock_chunks(void) { keel_wasm_unlock(&chunk_gate); }
#else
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
#endif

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
    if (--lease->refs == 0) free((char*)lease - offsetof(arena_mgr_t, lease));
}

static void detach_arena(chunk_record_t* entry) {
    if (!entry->arena) return;
    keel_rt_atomic_store(&entry->binding, 0, memory_order_relaxed);
    if (entry->origin) {
        release_arena_lease(entry->origin);
        entry->origin = NULL;
    }
    ((keel_chunk_hdr_t*)entry->base)->island_flags = NULL;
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
    free(entry->legacy_borrows);
    free(entry);
}

static void delete_chunk(chunk_record_t* entry) {
    void* base = entry->base;
#if defined(__wasm__)
    size_t pages = entry->pages;
    detach_chunk(entry);
    keel_wasm_release_pages(base, pages);
#else
    detach_chunk(entry);
    keel_aligned_free(base);
#endif
}

static chunk_record_t* allocate_chunk(keel_chunk_pool_t* pool, size_t size) {
    chunk_record_t* entry = calloc(1, sizeof(*entry));
    if (!entry) return NULL;
    keel_rt_atomic_init(&entry->binding, 0);
#if defined(__wasm__)
    entry->pages = size / KEEL_CHUNK_SIZE;
    entry->base = keel_wasm_acquire_pages(entry->pages);
#else
    entry->base = keel_aligned_alloc(KEEL_CHUNK_SIZE, size);
#endif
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
#if defined(__wasm__)
    (void)base;
    return false;
#elif defined(MADV_FREE)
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

#if defined(__wasm__)
#if !defined(__wasm_atomics__)
static arena_cache_t* current_cache(void) { return local_cache; }
static bool init_cache_key(void) { return true; }
static bool set_cache(arena_cache_t* cache) {
    local_cache = cache;
    return true;
}
#else
/* Without OS thread-exit hooks, use the shared pool for threaded WASM. */
static arena_cache_t* current_cache(void) { return NULL; }
static bool init_cache_key(void) { return false; }
static bool set_cache(arena_cache_t* cache) { (void)cache; return false; }
#endif
#else
static void destroy_thread_cache(arena_cache_t* cache) {
#if !defined(_WIN32)
    local_cache = NULL;
#endif
    lock_chunks();
    arena_cache_t** link = &arena_caches;
    while (*link != cache) link = &(*link)->next;
    *link = cache->next;
    unsigned count = keel_rt_atomic_load(&cache->chunk_count, memory_order_relaxed);
    global_chunks.checked_out -= count;
    global_chunks.total_reused += keel_rt_atomic_load(&cache->reused, memory_order_relaxed);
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
#endif

static arena_cache_t* thread_cache(void) {
    arena_cache_t* cache = current_cache();
    if (cache || !init_cache_key()) return cache;
    cache = calloc(1, sizeof(*cache));
    if (!cache) return NULL;
    keel_rt_atomic_init(&cache->chunk_count, 0);
    keel_rt_atomic_init(&cache->reused, 0);
    if (!set_cache(cache)) { free(cache); return NULL; }
    lock_chunks();
    cache->next = arena_caches;
    arena_caches = cache;
    unlock_chunks();
    return cache;
}

static chunk_record_t* take_cached_chunk(arena_cache_t* cache) {
    if (!cache) return NULL;
    unsigned count = keel_rt_atomic_load(&cache->chunk_count, memory_order_relaxed);
    if (!count) return NULL;
    keel_rt_atomic_store(&cache->chunk_count, count - 1, memory_order_relaxed);
    uint64_t reused = keel_rt_atomic_load(&cache->reused, memory_order_relaxed);
    keel_rt_atomic_store(&cache->reused, reused + 1, memory_order_relaxed);
    return cache->chunks[count - 1];
}

static uint64_t new_arena_id(arena_cache_t* cache) {
    if (!cache) return keel_rt_atomic_add(&next_generation, 1, memory_order_relaxed);
    if (!cache->ids_left) {
        cache->next_id = keel_rt_atomic_add(&next_generation, ARENA_ID_BATCH,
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
    if (sanitize_enabled()) memset(entry->base, KEEL_MEM_POISON_BYTE, KEEL_CHUNK_SIZE);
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
            unsigned cached = keel_rt_atomic_load(&cache->chunk_count, memory_order_relaxed);
            stats.checked_out -= cached;
            stats.cached_chunks += cached;
            stats.total_reused += keel_rt_atomic_load(&cache->reused, memory_order_relaxed);
        }
    }
    unlock_chunks();
    return stats;
}

keel_chunk_pool_stats_t keel_global_chunk_pool_stats(void) {
    return keel_chunk_pool_stats(&global_chunks);
}

size_t keel_global_chunk_pool_large_count(void) {
    size_t count = 0;
    lock_chunks();
    for (chunk_record_t* entry = global_chunks.owned_chunks; entry; entry = entry->pool_next) {
        if (entry->kind == CHUNK_ARENA_LARGE) ++count;
    }
    unlock_chunks();
    return count;
}

void keel_chunk_pool_reclaim_idle(void) {
    arena_cache_t* cache = current_cache();
    if (cache) {
        unsigned count = keel_rt_atomic_exchange(&cache->chunk_count, 0, memory_order_acq_rel);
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
        count += keel_rt_atomic_load(&cache->chunk_count, memory_order_relaxed);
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
    int state = keel_rt_atomic_load(&lease->state, memory_order_acquire);
    for (;;) {
        if (state == ARENA_PRIVATE_BUSY || state == ARENA_SHARED_BUSY) {
            state = keel_rt_atomic_load(&lease->state, memory_order_acquire);
            continue;
        }
        int busy;
        if (state == ARENA_PRIVATE) busy = ARENA_PRIVATE_BUSY;
        else if (state == ARENA_SHARED) busy = ARENA_SHARED_BUSY;
        else return state;
        if (keel_rt_atomic_cas(&lease->state, &state, busy,
                                                    memory_order_acquire, memory_order_acquire)) {
            return busy;
        }
    }
}

static void publish_arena(arena_lease_t* lease, enum arena_state state) {
    keel_rt_atomic_store(&lease->state, state, memory_order_release);
}

static void leave_arena(arena_lease_t* lease, enum arena_state state) {
    if (state == ARENA_PRIVATE_BUSY) publish_arena(lease, ARENA_PRIVATE);
    if (state == ARENA_SHARED_BUSY) publish_arena(lease, ARENA_SHARED);
}

/* Chunks are indexed before binding. Exclusive admission publishes the
 * transition and gives each indexed chunk one lease reference. */
static enum arena_state share_arena(arena_lease_t* lease) {
    lease->refs += lease->available.count + lease->oversized.count;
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
    hdr->island_flags = mgr->modal ? &mgr->island_flags : NULL;
    if (shared) ++mgr->lease.refs;
    entry->arena = &mgr->lease;
    chain_append(arena_chain(entry), entry);
    if (entry->kind == CHUNK_ARENA) mgr->current = entry;
    keel_rt_atomic_store(&entry->binding, ARENA_BOUND, memory_order_release);
}

static keel_chunk_mgr_t* create_chunk_mgr(int64_t budget_bytes, bool modal) {
    arena_cache_t* cache = thread_cache();
    arena_mgr_t* mgr;
    if (cache && cache->manager_count) {
        mgr = cache->managers[--cache->manager_count];
        publish_arena(&mgr->lease, ARENA_PRIVATE_BUSY);
    } else {
        mgr = malloc(sizeof(*mgr));
        if (!mgr) return NULL;
        keel_rt_atomic_init(&mgr->lease.state, ARENA_PRIVATE_BUSY);
    }
    chunk_record_t* entry = take_cached_chunk(cache);
    if (!entry) {
        lock_chunks();
        entry = acquire_arena_chunk(CHUNK_ARENA, KEEL_CHUNK_SIZE);
        unlock_chunks();
        if (!entry) { free(mgr); return NULL; }
    }
    if (!owner_id) owner_id = keel_rt_atomic_add(&next_owner_id, 1, memory_order_relaxed);
    mgr->owner_id = owner_id;
    mgr->modal = modal;
    mgr->island_flags = 0;
    uint64_t id = new_arena_id(cache);
    mgr->public = (keel_chunk_mgr_t){entry->base, id, id,
                                    budget_bytes > 0 ? budget_bytes : (int64_t)KEEL_CHUNK_SIZE};
    mgr->lease.available = (chunk_chain_t){0};
    mgr->lease.oversized = (chunk_chain_t){0};
    mgr->lease.stats = (keel_chunk_mgr_stats_t){.used_bytes = ARENA_START};
    mgr->lease.refs = 1;
    bind_arena_chunk(mgr, entry, modal);
    publish_arena(&mgr->lease, modal ? ARENA_SHARED : ARENA_PRIVATE);
    return &mgr->public;
}

keel_chunk_mgr_t* keel_chunk_mgr_create(int64_t budget_bytes) {
    return create_chunk_mgr(budget_bytes, false);
}

uint32_t keel_chunk_flags(const keel_chunk_hdr_t* chunk) {
    return chunk && chunk->island_flags ? *chunk->island_flags : 0;
}

static void poison_arena_chunk(chunk_record_t* entry) {
    keel_chunk_hdr_t* hdr = entry->base;
    memset((unsigned char*)hdr + ARENA_START, KEEL_MEM_POISON_BYTE,
           (size_t)hdr->used_bytes - ARENA_START);
}

static void poison_arena_chain(const chunk_chain_t* chain) {
    for (chunk_record_t* entry = chain->first; entry; entry = entry->arena_next) {
        poison_arena_chunk(entry);
    }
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
        unsigned old = keel_rt_atomic_and(&entry->binding, ~ARENA_BOUND, memory_order_acq_rel);
        pinned |= (old & ARENA_PINNED) != 0;
    }
    if (sanitize_enabled()) poison_arena_chain(&lease->available);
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
    keel_rt_atomic_store(&cache->chunk_count, cached, memory_order_relaxed);
}

static void retire_shared(arena_mgr_t* mgr) {
    arena_lease_t* lease = &mgr->lease;
    bool poison = sanitize_enabled();
    if (poison) {
        poison_arena_chain(&lease->available);
        poison_arena_chain(&lease->oversized);
    }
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
        /* Sanitized islands retain their poison while the chunk is cached. */
        if (!(mgr->modal && poison) && cached_arena_chunks.count >= KEEL_CHUNK_POOL_RECLAIM_WATERMARK &&
            advise_chunk_reclaim(entry->base)) ++global_chunks.lazy_reclaims;
        chain_append(&cached_arena_chunks, entry);
    }
    while (lease->oversized.first) delete_first_chunk(&lease->oversized);
}

static bool try_retire_cached(arena_mgr_t* mgr) {
    arena_lease_t* lease = &mgr->lease;
    enum arena_state state = admit_manager(mgr);
    if (state != ARENA_PRIVATE_BUSY && state != ARENA_SHARED_BUSY) return state == ARENA_RETIRED_CACHED;
    arena_cache_t* cache = current_cache();
    if (!mgr->modal && cache && !lease->oversized.count && !lease->stats.active_borrows) {
        unsigned cached = keel_rt_atomic_load(&cache->chunk_count, memory_order_relaxed);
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
    if (!impl->modal && try_retire_cached(impl)) {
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
    if (mgr->island_flags & KEEL_CHUNK_FROZEN) return ref;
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
    if (!mgr || size > SIZE_MAX - KEEL_CHUNK_SIZE - ARENA_START) return ref;
#if SIZE_MAX > INT64_MAX
    if (size > INT64_MAX - KEEL_CHUNK_SIZE) return ref;
#endif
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
    if (!keel_rt_atomic_cas(&entry->binding, &expected, ARENA_BOUND | ARENA_PINNED,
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
    keel_rt_atomic_and(&entry->binding, ~ARENA_PINNED, memory_order_release);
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
    int8_t borrows;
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
    hdr->generation = keel_rt_atomic_add(&next_generation, 1, memory_order_relaxed);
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
        slot->generation = keel_rt_atomic_add(&next_generation, 1, memory_order_relaxed);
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
        if (!slot->borrows) {
            if (sanitize_enabled()) memset(ref.ptr, KEEL_MEM_POISON_BYTE, mgr->stride);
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

static int8_t* borrow_slot(chunk_record_t* entry, const void* ptr, const uint64_t* generation,
                            bool ending, enum arena_state* state) {
    const keel_chunk_hdr_t* hdr = entry->base;
    if (entry->kind == CHUNK_SLAB) {
        pool_slot_t* slot = slab_slot(entry->slab, ptr);
        if (slot && slot->live && (!generation || slot->generation == *generation)) return &slot->borrows;
    } else if (is_arena_chunk(entry) && admit_arena_ref(entry, ptr, generation, ending, state)) {
        if (hdr->island_flags) {
            leave_arena(entry->arena, *state);
            return NULL;
        }
        if (!entry->legacy_borrows && !ending) {
            entry->legacy_borrows = calloc(KEEL_CHUNK_SIZE / ARENA_ALIGNMENT, sizeof(int8_t));
        }
        if (entry->legacy_borrows) {
            size_t index = ((uintptr_t)ptr - (uintptr_t)hdr) / ARENA_ALIGNMENT;
            return &entry->legacy_borrows[index];
        }
        leave_arena(entry->arena, *state);
    }
    return NULL;
}

static bool adjust_borrow(const void* ptr, const uint64_t* generation, bool write, bool ending) {
    if (!ptr) return false;
    lock_chunks();
    chunk_record_t* entry = find_chunk(keel_chunk_from_ptr(ptr));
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
            if (entry->kind == CHUNK_SLAB) {
                if (ending) --entry->slab->mgr->stats.active_borrows;
                else ++entry->slab->mgr->stats.active_borrows;
            } else {
                arena_lease_t* lease = entry->arena;
                lease->stats.active_borrows += delta;
                if (!ending && hdr->active_borrows == 1) {
                    chain_remove(arena_chain(entry), entry);
                } else if (ending && hdr->active_borrows == 0) {
                    free(entry->legacy_borrows);
                    entry->legacy_borrows = NULL;
                    if (state == ARENA_SHARED_BUSY) {
                        chain_append(arena_chain(entry), entry);
                    } else {
                        if (sanitize_enabled()) poison_arena_chunk(entry);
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

keel_island_t* keel_island_create(int64_t budget_bytes) {
    keel_island_t* island = calloc(1, sizeof(*island));
    if (!island) return NULL;
    island->chunk_mgr = create_chunk_mgr(budget_bytes, true);
    if (!island->chunk_mgr) {
        free(island);
        return NULL;
    }
    island->mgr_id = island->chunk_mgr->mgr_id;
    keel_rt_atomic_init(&island->island_refs, 0);
    return island;
}

static bool island_require_mut(const keel_island_t* island) {
    if (island && island->mode == KEEL_ISLAND_LOCAL_MUT) return true;
    keel_trap("operation requires a mutable island");
    return false;
}

static bool island_require_frozen(const keel_island_t* island) {
    if (keel_island_is_frozen(island)) return true;
    keel_trap("operation requires a frozen island");
    return false;
}

static bool island_require_unpinned(uint32_t pin_depth) {
    if (!pin_depth) return true;
    keel_trap("operation requires an unpinned island");
    return false;
}

static void island_pin_mut(uint32_t* depth, uint64_t* pinned_fiber, uint64_t fiber_id) {
    if (*depth && *pinned_fiber != fiber_id) {
        keel_trap("mutable island is pinned by another fiber");
        return;
    }
    if (*depth == UINT32_MAX) {
        keel_trap("mutable island pin overflow");
        return;
    }
    *pinned_fiber = fiber_id;
    ++*depth;
}

static bool island_unpin_mut(uint32_t* depth, uint64_t* pinned_fiber, uint64_t fiber_id) {
    if (!*depth || *pinned_fiber != fiber_id) {
        keel_trap("invalid mutable island unpin");
        return false;
    }
    if (--*depth == 0) {
        *pinned_fiber = 0;
        return true;
    }
    return false;
}

void keel_island_pin_mut(keel_island_t* island, uint64_t fiber_id) {
    if (!island_require_mut(island)) return;
    island_pin_mut(&island->pin_depth, &island->pinned_fiber, fiber_id);
}

void keel_island_unpin_mut(keel_island_t* island, uint64_t fiber_id) {
    if (!island_require_mut(island)) return;
    island_unpin_mut(&island->pin_depth, &island->pinned_fiber, fiber_id);
}

bool keel_island_is_pinned(const keel_island_t* island) { return island && island->pin_depth != 0; }
bool keel_island_is_frozen(const keel_island_t* island) {
    return island && island->mode == KEEL_ISLAND_FROZEN_RO;
}
uint64_t keel_island_mgr_id(const keel_island_t* island) { return island ? island->mgr_id : 0; }
void* keel_island_get_root(const keel_island_t* island) { return island ? island->root : NULL; }

void keel_island_set_root(keel_island_t* island, void* root) {
    if (!island_require_mut(island)) return;
    if (root) {
        arena_mgr_t* mgr = (arena_mgr_t*)island->chunk_mgr;
        lock_chunks();
        chunk_record_t* entry = find_chunk(keel_chunk_from_ptr(root));
        enum arena_state state;
        bool admitted = entry && is_arena_chunk(entry) && admit_arena_ref(entry, root, NULL, false, &state);
        bool valid = admitted && entry->arena == &mgr->lease;
        if (admitted) leave_arena(entry->arena, state);
        unlock_chunks();

        /* An over-aligned root can start past the first page of a large chunk. */
        for (entry = mgr->lease.oversized.first; !valid && entry; entry = entry->arena_next) {
            valid = arena_contains(entry->base, root);
        }
        if (!valid) {
            keel_trap("island root must belong to its island");
            return;
        }
    }
    island->root = root;
}

keel_island_t* keel_island_freeze(keel_island_t* island) {
    if (!island_require_mut(island) || !island_require_unpinned(island->pin_depth)) return NULL;
    arena_mgr_t* mgr = (arena_mgr_t*)island->chunk_mgr;
    enum arena_state state = admit_arena(&mgr->lease);
    mgr->island_flags = KEEL_CHUNK_FROZEN;
    island->mode = KEEL_ISLAND_FROZEN_RO;
    keel_rt_atomic_store(&island->island_refs, 1, memory_order_relaxed);
    leave_arena(&mgr->lease, state);
    return island;
}

keel_island_t* keel_island_retain_frozen(keel_island_t* island) {
    if (!island_require_frozen(island)) return NULL;
    uint64_t refs = keel_rt_atomic_load(&island->island_refs, memory_order_relaxed);
    do {
        if (!refs || refs == UINT64_MAX) {
            keel_trap("invalid frozen island retain");
            return NULL;
        }
    } while (!keel_rt_atomic_cas_weak(&island->island_refs, &refs, refs + 1,
                                                    memory_order_relaxed, memory_order_relaxed));
    return island;
}

static size_t island_import_index(keel_island_t* const* imports, size_t count, uint64_t id) {
    size_t lo = 0;
    size_t hi = count;
    while (lo < hi) {
        size_t mid = lo + (hi - lo) / 2;
        if (imports[mid]->mgr_id < id) lo = mid + 1;
        else hi = mid;
    }
    return lo;
}

static bool island_reserve_imports(keel_island_t*** imports, size_t count, size_t* capacity, size_t extra) {
    const size_t limit = SIZE_MAX / sizeof(**imports);
    if (extra > limit - count) return false;
    size_t need = count + extra;
    if (need <= *capacity) return true;
    size_t cap = *capacity < 4 ? 4 : *capacity;
    while (cap < need) cap = cap > limit / 2 ? need : cap * 2;
    keel_island_t** resized = realloc(*imports, cap * sizeof(*resized));
    if (!resized) return false;
    *imports = resized;
    *capacity = cap;
    return true;
}

static const void* island_import_frozen(keel_island_t*** imports, size_t* count, size_t* capacity,
                                        keel_island_t* src) {
    if (!island_require_frozen(src)) return NULL;
    size_t pos = island_import_index(*imports, *count, src->mgr_id);
    if (pos == *count || (*imports)[pos] != src) {
        if (!island_reserve_imports(imports, *count, capacity, 1)) {
            keel_trap("island import allocation failed");
            return NULL;
        }
        if (!keel_island_retain_frozen(src)) return NULL;
        memmove(*imports + pos + 1, *imports + pos, (*count - pos) * sizeof(**imports));
        (*imports)[pos] = src;
        ++*count;
    }
    return src->root;
}

const void* keel_island_import_frozen(keel_island_t* dst, keel_island_t* src) {
    if (!island_require_mut(dst)) return NULL;
    return island_import_frozen(&dst->imports, &dst->import_count, &dst->import_capacity, src);
}

static void island_move_chunks(arena_mgr_t* parent, arena_mgr_t* child,
                               chunk_chain_t* target, chunk_chain_t* source) {
    for (chunk_record_t* entry = source->first; entry; entry = entry->arena_next) {
        keel_chunk_hdr_t* hdr = entry->base;
        hdr->mgr_id = parent->public.mgr_id;
        hdr->island_flags = &parent->island_flags;
        entry->arena = &parent->lease;
        /* Existing German values keep their allocation origin as a token. */
        if (!entry->origin) {
            entry->origin = &child->lease;
            ++child->lease.refs;
        }
    }
    parent->lease.refs += source->count;
    child->lease.refs -= source->count;
    chain_splice(target, source);
}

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

void* keel_island_adopt(keel_island_t* parent, keel_island_t* child) {
    if (!island_require_mut(parent) || !island_require_mut(child) ||
        !island_require_unpinned(child->pin_depth)) return NULL;
    if (parent == child) {
        keel_trap("an island cannot adopt itself");
        return NULL;
    }

    arena_mgr_t* dst = (arena_mgr_t*)parent->chunk_mgr;
    arena_mgr_t* src = (arena_mgr_t*)child->chunk_mgr;
    int64_t remaining = dst->public.budget_bytes - dst->lease.stats.used_bytes;
    if (src->lease.stats.used_bytes > remaining) {
        keel_trap("island adoption exceeds the destination budget");
        return NULL;
    }
    if (!island_reserve_imports(&parent->imports, parent->import_count, &parent->import_capacity,
                                child->import_count)) {
        keel_trap("island import allocation failed");
        return NULL;
    }

    lock_chunks();
    enum arena_state dst_state = admit_arena(&dst->lease);
    admit_arena(&src->lease);
    island_move_chunks(dst, src, &dst->lease.available, &src->lease.available);
    island_move_chunks(dst, src, &dst->lease.oversized, &src->lease.oversized);
    dst->lease.stats.used_bytes += src->lease.stats.used_bytes;
    dst->lease.stats.live_objects += src->lease.stats.live_objects;
    dst->current = src->current;
    src->public.chunk = NULL;
    src->current = NULL;
    publish_arena(&src->lease, ARENA_RETIRED_SHARED);
    release_arena_lease(&src->lease);
    leave_arena(&dst->lease, dst_state);
    unlock_chunks();

    island_merge_imports(parent, child);
    void* root = child->root;
    free(child->imports);
    free(child);
    return root;
}

/* A zero-ref island belongs exclusively to the release worklist. Iteration
 * permits arbitrary DAG depth with no extra allocations or native recursion. */
static void island_drop_ref(keel_island_t* island, keel_island_t** pending) {
    if (keel_rt_atomic_sub(&island->island_refs, 1, memory_order_acq_rel) == 1) {
        island->release_next = *pending;
        *pending = island;
    }
}

static void island_reclaim(keel_island_t* pending) {
    while (pending) {
        keel_island_t* island = pending;
        pending = island->release_next;
        keel_chunk_mgr_dispose(island->chunk_mgr);
        for (size_t i = 0; i < island->import_count; ++i) {
            island_drop_ref(island->imports[i], &pending);
        }
        free(island->imports);
        free(island);
    }
}

void keel_island_release_frozen(keel_island_t* island) {
    if (!island_require_frozen(island)) return;
    keel_island_t* pending = NULL;
    island_drop_ref(island, &pending);
    island_reclaim(pending);
}

void keel_island_destroy(keel_island_t* island) {
    if (!island || !island_require_unpinned(island->pin_depth)) return;
    if (keel_island_is_frozen(island)) keel_island_release_frozen(island);
    else island_reclaim(island);
}

/* Pointer ABI used by the typed std.mem building blocks. */
keel_island_t* keel_island_create_root(int64_t budget, int64_t size, int64_t align) {
    keel_island_t* island = keel_island_create(budget);
    if (island && size >= 0 && align > 0) {
        island->root = keel_chunk_mgr_alloc_aligned(island->chunk_mgr, (size_t)size, (size_t)align);
        if (island->root) return island;
    }
    keel_island_destroy(island);
    keel_trap("island root allocation failed");
    return NULL;
}

void* keel_mem_cell_alloc(int64_t size, int64_t align) {
    void* cell = size >= 0 && align > 0
        ? keel_mem_scoped_alloc(keel_mem_current(), (size_t)size, (size_t)align)
        : NULL;
    if (!cell) keel_trap("UnsafeCell allocation failed");
    return cell;
}

static bool is_pow2(size_t x) { return x > 0 && (x & (x - 1)) == 0; }

enum {
    LOCAL_GC_SMALL_MAX = 128,
    LOCAL_GC_SMALL_CLASSES = LOCAL_GC_SMALL_MAX / 8,
    LOCAL_GC_LARGE_CLASS = LOCAL_GC_SMALL_CLASSES + 8, /* 64 KiB, one slot */
    LOCAL_GC_CLASS_COUNT = LOCAL_GC_LARGE_CLASS + 1,
};

typedef struct {
    const keel_type_trace_info_t* trace;
    uint32_t size_class;
    uint32_t mark_epoch;
} local_gc_object_t;

typedef struct local_gc_slot {
    /* Freelist link when free, intrusive mark stack link during collection. */
    struct local_gc_slot* next;
    local_gc_object_t object;
} local_gc_slot_t;

typedef struct local_gc_chunk {
    keel_chunk_hdr_t header;
    struct local_gc_chunk* next;
    chunk_record_t* entry;
    uint32_t size_class;
    uint32_t stride;
    uint32_t first_payload;
    uint32_t slot_capacity;
    uint32_t slot_count;
    struct local_gc_chunk* hash_next;
} local_gc_chunk_t;

struct keel_local_gc {
    uint64_t mgr_id;
    uint64_t budget_bytes;
    local_gc_chunk_t* chunks;
    local_gc_chunk_t** chunk_buckets;
    size_t chunk_bucket_count;
    size_t chunk_count;
    local_gc_chunk_t* current[LOCAL_GC_CLASS_COUNT];
    local_gc_slot_t* free_slots[LOCAL_GC_CLASS_COUNT];
    uint64_t pinned_fiber;
    uint32_t pin_depth;
    uint32_t mark_epoch;
    void* root;
    const keel_type_trace_info_t* root_trace;
    keel_island_t** imports;
    size_t import_count;
    size_t import_capacity;
    keel_local_gc_stats_t stats;
};

keel_local_gc_t* keel_local_gc_create(int64_t budget_bytes) {
    keel_local_gc_t* gc = calloc(1, sizeof(*gc));
    if (!gc) return NULL;
    gc->mgr_id = new_arena_id(NULL);
    gc->budget_bytes = budget_bytes > 0 ? (uint64_t)budget_bytes : KEEL_CHUNK_SIZE;
    return gc;
}

static size_t local_gc_chunk_bucket(const void* base, size_t bucket_count) {
    uintptr_t index = (uintptr_t)base / KEEL_CHUNK_SIZE;
    return (index ^ (index >> 12)) & (bucket_count - 1);
}

static void local_gc_index_chunk(local_gc_chunk_t** buckets, size_t count, local_gc_chunk_t* chunk) {
    size_t bucket = local_gc_chunk_bucket(chunk, count);
    chunk->hash_next = buckets[bucket];
    buckets[bucket] = chunk;
}

static bool local_gc_reserve_chunk(keel_local_gc_t* gc) {
    if (gc->chunk_count < gc->chunk_bucket_count) return true;
    if (gc->chunk_bucket_count > SIZE_MAX / 2 / sizeof(*gc->chunk_buckets)) return false;
    size_t count = gc->chunk_bucket_count ? 2 * gc->chunk_bucket_count : 8;
    local_gc_chunk_t** buckets = calloc(count, sizeof(*buckets));
    if (!buckets) return false;
    for (local_gc_chunk_t* chunk = gc->chunks; chunk; chunk = chunk->next) {
        local_gc_index_chunk(buckets, count, chunk);
    }
    free(gc->chunk_buckets);
    gc->chunk_buckets = buckets;
    gc->chunk_bucket_count = count;
    return true;
}

static void local_gc_return_chunk(keel_local_gc_t* gc, local_gc_chunk_t* chunk) {
    size_t bucket = local_gc_chunk_bucket(chunk, gc->chunk_bucket_count);
    local_gc_chunk_t** link = &gc->chunk_buckets[bucket];
    while (*link != chunk) link = &(*link)->hash_next;
    *link = chunk->hash_next;
    --gc->chunk_count;
    chunk->header.mgr_id = 0;
    lock_chunks();
    release_chunk(chunk->entry, false);
    unlock_chunks();
}

void keel_local_gc_destroy(keel_local_gc_t* gc) {
    if (!gc || !island_require_unpinned(gc->pin_depth)) return;
    while (gc->chunks) {
        local_gc_chunk_t* chunk = gc->chunks;
        gc->chunks = chunk->next;
        local_gc_return_chunk(gc, chunk);
    }
    keel_island_t* pending = NULL;
    for (size_t i = 0; i < gc->import_count; ++i) island_drop_ref(gc->imports[i], &pending);
    island_reclaim(pending);
    free(gc->imports);
    free(gc->chunk_buckets);
    free(gc);
}

void keel_local_gc_pin_mut(keel_local_gc_t* gc, uint64_t fiber_id) {
    if (gc) island_pin_mut(&gc->pin_depth, &gc->pinned_fiber, fiber_id);
}

void keel_local_gc_unpin_mut(keel_local_gc_t* gc, uint64_t fiber_id) {
    if (gc && island_unpin_mut(&gc->pin_depth, &gc->pinned_fiber, fiber_id)) {
        keel_local_gc_maybe_collect(gc);
    }
}

static local_gc_chunk_t* local_gc_add_chunk(keel_local_gc_t* gc, uint32_t size_class,
                                            size_t stride, size_t start, size_t capacity) {
    if (!local_gc_reserve_chunk(gc)) return NULL;
    lock_chunks();
    chunk_record_t* entry = acquire_chunk(&global_chunks);
    if (entry) entry->kind = CHUNK_LOCAL_GC;
    unlock_chunks();
    if (!entry) return NULL;
    local_gc_chunk_t* chunk = entry->base;
    *chunk = (local_gc_chunk_t){
        .header = {.mgr_id = gc->mgr_id, .generation = gc->mgr_id},
        .next = gc->chunks,
        .entry = entry,
        .size_class = size_class,
        .stride = (uint32_t)stride,
        .first_payload = (uint32_t)start,
        .slot_capacity = (uint32_t)capacity,
    };
    local_gc_index_chunk(gc->chunk_buckets, gc->chunk_bucket_count, chunk);
    ++gc->chunk_count;
    gc->chunks = chunk;
    gc->current[size_class] = chunk;
    return chunk;
}

static local_gc_slot_t* local_gc_slot_at(local_gc_chunk_t* chunk, uint32_t index) {
    size_t offset = chunk->first_payload + index * chunk->stride;
    return (local_gc_slot_t*)((unsigned char*)chunk + offset - sizeof(local_gc_slot_t));
}

void* keel_local_gc_alloc(keel_local_gc_t* gc, const keel_type_trace_info_t* trace) {
    if (!gc || !trace || !is_pow2(trace->align) || trace->align >= KEEL_CHUNK_SIZE ||
        trace->size >= KEEL_CHUNK_SIZE || (trace->ref_mut_count && !trace->ref_mut_offsets)) return NULL;
    size_t size = trace->size ? trace->size : 1;
    if (size > gc->budget_bytes - gc->stats.live_bytes) return NULL;

    size_t align = trace->align < 8 ? 8 : trace->align;
    size_t needed = ALIGN_TO(sizeof(local_gc_slot_t) + size, align);
    size_t stride = needed;
    uint32_t size_class;
    if (needed <= LOCAL_GC_SMALL_MAX) {
        size_class = (uint32_t)(stride / 8 - 1);
    } else {
        stride = LOCAL_GC_SMALL_MAX;
        size_class = LOCAL_GC_SMALL_CLASSES - 1;
        do {
            stride *= 2;
            ++size_class;
        } while (stride < needed && size_class < LOCAL_GC_LARGE_CLASS);
    }

    local_gc_slot_t* slot = gc->free_slots[size_class];
    local_gc_chunk_t* chunk;
    if (slot) {
        gc->free_slots[size_class] = slot->next;
        chunk = (local_gc_chunk_t*)keel_chunk_from_ptr(slot);
    } else {
        chunk = gc->current[size_class];
        if (!chunk || chunk->slot_count == chunk->slot_capacity) {
            /* The low bit of a regular stride gives the alignment shared by
             * every payload in the class. The largest class uses one slot. */
            bool large = size_class == LOCAL_GC_LARGE_CLASS;
            size_t payload_align = large ? align : stride & (0 - stride);
            size_t start = ALIGN_TO(sizeof(local_gc_chunk_t) + sizeof(local_gc_slot_t), payload_align);
            if (start + size > KEEL_CHUNK_SIZE) return NULL;
            size_t capacity = large ? 1 : (KEEL_CHUNK_SIZE - start + sizeof(local_gc_slot_t)) / stride;
            chunk = local_gc_add_chunk(gc, size_class, stride, start, capacity);
            if (!chunk) return NULL;
        }
        slot = local_gc_slot_at(chunk, chunk->slot_count++);
    }
    slot->object = (local_gc_object_t){.trace = trace, .size_class = size_class};
    void* payload = slot + 1;
    memset(payload, 0, size);
    ++chunk->header.live_objects;
    chunk->header.used_bytes += (int64_t)size;
    ++gc->stats.live_objects;
    gc->stats.live_bytes += size;
    return payload;
}

static local_gc_slot_t* local_gc_find_slot(const keel_local_gc_t* gc, const void* ptr) {
    if (!gc->chunk_bucket_count) return NULL;
    const void* base = keel_chunk_from_ptr(ptr);
    size_t bucket = local_gc_chunk_bucket(base, gc->chunk_bucket_count);
    local_gc_chunk_t* chunk = gc->chunk_buckets[bucket];
    /* A traced address may mask to an unmapped page or foreign payload. */
    while (chunk && chunk != base) chunk = chunk->hash_next;
    if (!chunk || !chunk->size_class || !chunk->stride) return NULL;
    uintptr_t offset = (uintptr_t)ptr - (uintptr_t)base;
    if (offset < chunk->first_payload) return NULL;
    offset -= chunk->first_payload;
    if (offset % chunk->stride || offset / chunk->stride >= chunk->slot_count) return NULL;
    local_gc_slot_t* slot = local_gc_slot_at(chunk, (uint32_t)(offset / chunk->stride));
    return slot->object.trace && slot->object.size_class == chunk->size_class ? slot : NULL;
}

void keel_local_gc_set_root(keel_local_gc_t* gc, void* root, const keel_type_trace_info_t* root_trace) {
    if (!gc) return;
    bool valid = !root && !root_trace;
    if (root && root_trace) {
        local_gc_slot_t* slot = local_gc_find_slot(gc, root);
        valid = slot && slot->object.trace == root_trace;
    }
    if (!valid) {
        keel_trap("local GC root must be a live object with its exact trace descriptor");
        return;
    }
    gc->root = root;
    gc->root_trace = root_trace;
}

void* keel_local_gc_get_root(const keel_local_gc_t* gc) { return gc ? gc->root : NULL; }
uint64_t keel_local_gc_mgr_id(const keel_local_gc_t* gc) { return gc ? gc->mgr_id : 0; }

const void* keel_local_gc_import_frozen(keel_local_gc_t* gc, keel_island_t* src) {
    if (!gc) return NULL;
    return island_import_frozen(&gc->imports, &gc->import_count, &gc->import_capacity, src);
}

static void local_gc_push(local_gc_slot_t** work, local_gc_slot_t* slot, uint32_t epoch) {
    slot->object.mark_epoch = epoch;
    slot->next = *work;
    *work = slot;
}

static bool local_gc_mark(keel_local_gc_t* gc, uint32_t epoch) {
    if (!gc->root) return true;
    local_gc_slot_t* work = NULL;
    local_gc_push(&work, (local_gc_slot_t*)gc->root - 1, epoch);
    const keel_type_trace_info_t* trace = gc->root_trace;
    while (work) {
        local_gc_slot_t* slot = work;
        work = slot->next;
        const unsigned char* payload = (const unsigned char*)(slot + 1);
        for (uint32_t i = 0; i < trace->ref_mut_count; ++i) {
            uint32_t offset = trace->ref_mut_offsets[i];
            if (offset > trace->size || trace->size - offset < sizeof(void*)) {
                keel_trap("local GC trace offset exceeds object size");
                return false;
            }
            void* child;
            memcpy(&child, payload + offset, sizeof(child));
            if (!child) continue;
            local_gc_slot_t* next = local_gc_find_slot(gc, child);
            if (next && next->object.mark_epoch != epoch) local_gc_push(&work, next, epoch);
        }
        if (work) trace = work->object.trace;
    }
    return true;
}

static void local_gc_sweep(keel_local_gc_t* gc, uint32_t epoch) {
    memset(gc->free_slots, 0, sizeof(gc->free_slots));
    bool poison = sanitize_enabled();
    for (local_gc_chunk_t** link = &gc->chunks; *link;) {
        local_gc_chunk_t* chunk = *link;
        uint32_t size_class = chunk->size_class;
        local_gc_slot_t* free_slots = gc->free_slots[size_class];
        for (uint32_t i = 0; i < chunk->slot_count; ++i) {
            local_gc_slot_t* slot = local_gc_slot_at(chunk, i);
            const keel_type_trace_info_t* trace = slot->object.trace;
            if (trace) {
                if (slot->object.mark_epoch == epoch) continue;
                size_t size = trace->size ? trace->size : 1;
                if (poison) memset(slot + 1, KEEL_MEM_POISON_BYTE, size);
                slot->object.trace = NULL;
                --chunk->header.live_objects;
                chunk->header.used_bytes -= (int64_t)size;
                --gc->stats.live_objects;
                gc->stats.live_bytes -= size;
                ++gc->stats.total_reclaimed_objects;
                gc->stats.total_reclaimed_bytes += size;
            }
            slot->next = free_slots;
            free_slots = slot;
        }
        if (chunk->header.live_objects) {
            gc->free_slots[size_class] = free_slots;
            link = &chunk->next;
        } else {
            *link = chunk->next;
            if (gc->current[size_class] == chunk) gc->current[size_class] = NULL;
            local_gc_return_chunk(gc, chunk);
            ++gc->stats.empty_chunks_returned;
        }
    }
}

void keel_local_gc_collect(keel_local_gc_t* gc) {
    if (!gc || !island_require_unpinned(gc->pin_depth)) return;
    if (++gc->mark_epoch == 0) {
        /* Clear old marks before reusing the first nonzero epoch. */
        for (local_gc_chunk_t* chunk = gc->chunks; chunk; chunk = chunk->next) {
            for (uint32_t i = 0; i < chunk->slot_count; ++i) {
                local_gc_slot_at(chunk, i)->object.mark_epoch = 0;
            }
        }
        gc->mark_epoch = 1;
    }
    if (!local_gc_mark(gc, gc->mark_epoch)) return;
    local_gc_sweep(gc, gc->mark_epoch);
    ++gc->stats.total_collections;
}

void keel_local_gc_maybe_collect(keel_local_gc_t* gc) {
    if (gc && !gc->pin_depth && gc->stats.live_bytes > gc->budget_bytes - gc->budget_bytes / 4) {
        keel_local_gc_collect(gc);
    }
}

keel_local_gc_stats_t keel_local_gc_stats(const keel_local_gc_t* gc) {
    return gc ? gc->stats : (keel_local_gc_stats_t){0};
}

uint64_t keel_local_gc_used_bytes(const keel_local_gc_t* gc) {
    return keel_local_gc_stats(gc).live_bytes;
}

uint64_t keel_local_gc_live_objects(const keel_local_gc_t* gc) {
    return keel_local_gc_stats(gc).live_objects;
}

uint64_t keel_local_gc_reclaimed_objects(const keel_local_gc_t* gc) {
    return keel_local_gc_stats(gc).total_reclaimed_objects;
}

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
    if (!fba || !fba->buf || layout.size == 0 || !is_pow2(layout.align)) {
        if (err) *err = KEEL_ALLOC_INVALID_LAYOUT;
        return NULL;
    }
    size_t offset = fba->offset;
    uintptr_t address = (uintptr_t)fba->buf + offset;
    size_t padding = (size_t)(0 - address) & (layout.align - 1);
    if (offset > fba->cap || padding > fba->cap - offset ||
        layout.size > fba->cap - offset - padding) {
        if (err) *err = KEEL_ALLOC_OOM;
        return NULL;
    }
    size_t aligned_off = offset + padding;
    fba->offset = aligned_off + layout.size;
    if (err) *err = KEEL_ALLOC_OK;
    return fba->buf + aligned_off;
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
