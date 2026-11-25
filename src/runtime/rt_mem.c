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
enum chunk_kind { CHUNK_RAW, CHUNK_ARENA, CHUNK_SLAB };

typedef struct keel_pool_slab keel_pool_slab_t;
typedef struct keel_chunk_record {
    void* base;
    keel_chunk_pool_t* pool;
    enum chunk_state state;
    enum chunk_kind kind;
    keel_pool_slab_t* slab;
    struct keel_chunk_record* hash_next;
    struct keel_chunk_record* pool_next;
    struct keel_chunk_record** pool_link;
} chunk_record_t;

#define CHUNK_BUCKETS 1024
static chunk_record_t* chunk_index[CHUNK_BUCKETS];
static keel_chunk_pool_t global_chunks;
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
    chunk_record_t** link = &chunk_index[chunk_bucket(entry->base)];
    while (*link != entry) link = &(*link)->hash_next;
    *link = entry->hash_next;
    *entry->pool_link = entry->pool_next;
    if (entry->pool_next) entry->pool_next->pool_link = entry->pool_link;
    free(entry);
}

static void delete_chunk(chunk_record_t* entry) {
    void* base = entry->base;
    detach_chunk(entry);
    keel_aligned_free(base);
}

static chunk_record_t* acquire_chunk(keel_chunk_pool_t* pool) {
    if (pool->closed) return NULL;
    chunk_record_t* entry;
    if (pool->free_count) {
        entry = find_chunk(pool->free_chunks[--pool->free_count]);
        pool->free_chunks[pool->free_count] = NULL;
        ++pool->total_reused;
    } else {
        entry = calloc(1, sizeof(*entry));
        if (!entry) return NULL;
        entry->base = keel_aligned_alloc(KEEL_CHUNK_SIZE, KEEL_CHUNK_SIZE);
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
        chunk_index[bucket] = entry;
        ++pool->total_allocated;
    }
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
    hdr->used_bytes = kind == CHUNK_ARENA ? ARENA_START : SLAB_START;
    entry->kind = kind;
}

static _Atomic int32_t* active_borrows(keel_chunk_hdr_t* hdr) {
    return (_Atomic int32_t*)&hdr->active_borrows;
}

static _Atomic int8_t* slot_borrows(keel_chunk_hdr_t* hdr, size_t slot) {
    return (_Atomic int8_t*)&hdr->slot_borrows[slot];
}

keel_chunk_mgr_t* keel_chunk_mgr_create(int64_t budget_bytes) {
    keel_chunk_mgr_t* mgr = calloc(1, sizeof(*mgr));
    if (!mgr) return NULL;
    lock_chunks();
    chunk_record_t* entry = acquire_chunk(&global_chunks);
    if (entry) {
        init_managed_chunk(entry, CHUNK_ARENA, next_mgr_id++);
        mgr->chunk = entry->base;
        mgr->mgr_id = mgr->chunk->mgr_id;
        mgr->generation = mgr->chunk->generation;
        mgr->budget_bytes = budget_bytes > 0 ? budget_bytes : (int64_t)KEEL_CHUNK_SIZE;
    }
    unlock_chunks();
    if (!entry) { free(mgr); return NULL; }
    return mgr;
}

void keel_chunk_mgr_destroy(keel_chunk_mgr_t* mgr) {
    if (!mgr) return;
    lock_chunks();
    keel_chunk_hdr_t* hdr = mgr->chunk;
    if (hdr) {
        mgr->chunk = NULL;
        hdr->destroyed = true;
        hdr->live_objects = 0;
        if (atomic_load_explicit(active_borrows(hdr), memory_order_relaxed) == 0) {
            release_chunk(find_chunk(hdr), false);
        }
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
    keel_chunk_hdr_t* hdr = mgr->chunk;
    if (hdr) {
        stats = (keel_chunk_mgr_stats_t){hdr->used_bytes, hdr->live_objects,
            atomic_load_explicit(active_borrows(hdr), memory_order_relaxed)};
    }
    unlock_chunks();
    return stats;
}

keel_managed_ref_t keel_chunk_mgr_alloc(keel_chunk_mgr_t* mgr, size_t size) {
    keel_managed_ref_t ref = {NULL, 0};
    if (!mgr || size > KEEL_CHUNK_SIZE - ARENA_START) return ref;
    size_t aligned = ALIGN_TO(size ? size : 1, ARENA_ALIGNMENT);
    lock_chunks();
    keel_chunk_hdr_t* hdr = mgr->chunk;
    if (hdr && hdr->used_bytes + (int64_t)aligned <= mgr->budget_bytes &&
        hdr->used_bytes + (int64_t)aligned <= (int64_t)KEEL_CHUNK_SIZE) {
        ref = (keel_managed_ref_t){(uint8_t*)hdr + hdr->used_bytes, mgr->generation};
        hdr->used_bytes += (int64_t)aligned;
        ++hdr->live_objects;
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
    bool valid = entry && entry->kind == CHUNK_ARENA && !hdr->destroyed &&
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
        if (!atomic_load_explicit(slot_borrows(slot->slab->entry->base, index), memory_order_relaxed)) {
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
    if (entry->kind == CHUNK_ARENA && (ending || !hdr->destroyed) &&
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
        _Atomic int8_t* counter = slot_borrows(hdr, index);
        int8_t count = atomic_load_explicit(counter, memory_order_relaxed);
        changed = write ? count == (ending ? -1 : 0)
                        : (ending ? count > 0 : count >= 0 && count < INT8_MAX);
        if (changed) {
            int delta = ending ? -1 : 1;
            atomic_store_explicit(counter, write ? (ending ? 0 : -1) : count + delta,
                                  memory_order_relaxed);
            int32_t prior = atomic_fetch_add_explicit(active_borrows(hdr), delta, memory_order_relaxed);
            if (entry->kind == CHUNK_SLAB) {
                if (ending) --entry->slab->mgr->stats.active_borrows;
                else ++entry->slab->mgr->stats.active_borrows;
            } else if (ending && prior == 1 && hdr->destroyed) {
                release_chunk(entry, false);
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
