#pragma once

#include "keel/runtime/rt_mem.h"

#if !defined(KEEL_WASM_MINIMAL) && !defined(__wasm__)
#define KEEL_NATIVE_ARENA_OBS 1
#ifdef __cplusplus
extern "C" {
#endif

enum {
    KEEL_MEM_PC_DEPTH = 4,
    KEEL_MEM_PC_SLOTS = 2048,
    KEEL_MEM_PC_OVERFLOW = KEEL_MEM_PC_SLOTS + 1,
    KEEL_MEM_MAX_START_OFFSET = 512,
    /* Limit for reporting a path back to gc->root. */
    KEEL_MEM_GC_ROOT_DEPTH = 8,
};

typedef enum {
    KEEL_MEM_OBS_OFF,
    KEEL_MEM_CENSUS,
    KEEL_MEM_SAFE_RECLAIM,
} keel_mem_obs_mode_t;

/* Both observation modes record subsequent growth. Existing records persist. */
void keel_mem_set_obs_mode(keel_mem_obs_mode_t mode);
/* An all-zero stack is unknown (ID 0). Slot IDs are stable for process life.
 * Zero frames pad short stacks. UINT64_MAX is reserved for the padding encoding. */
uint32_t keel_mem_pc_intern(const uint64_t pcs[KEEL_MEM_PC_DEPTH]);
bool keel_mem_pc_lookup(uint32_t id, uint64_t out[KEEL_MEM_PC_DEPTH]);
/* Resolves the chunk for a live arena ref while its lease is admitted. */
bool keel_mem_chunk_birth(keel_managed_ref_t ref, keel_chunk_birth_t* out);

#ifdef __cplusplus
}
#endif
#endif

#ifndef __cplusplus
#include "keel/runtime/rt_alloc.h"
#define KEEL_RT_WASM_INTERNAL
#include "keel/runtime/rt_wasm.h"

#if !defined(__wasm__)
#include "keel/runtime/rt_internal.h"
#include <stdlib.h>
#include <string.h>
#endif

#if defined(KEEL_WASM_MINIMAL) && !defined(__wasm_atomics__)
#define KEEL_WASM_LEAN_MEM 1
#endif

#define ARENA_ALIGNMENT 64
#define ARENA_BYTE_ALIGNMENT 16
#define ALIGN_TO(value, alignment) (((value) + (alignment) - 1) & ~((alignment) - 1))
#define ARENA_START ALIGN_TO(sizeof(keel_chunk_hdr_t), ARENA_ALIGNMENT)
#define SLAB_START ARENA_START
#define ARENA_LARGE_THRESHOLD (60 * 1024)

static inline bool keel_mem_arena_contains(const keel_chunk_hdr_t* hdr, const void* ptr) {
    uintptr_t offset = (uintptr_t)ptr - (uintptr_t)hdr;
#if defined(KEEL_NATIVE_ARENA_OBS)
    size_t first = hdr->arena_first_offset;
#else
    size_t first = ARENA_START;
#endif
    return offset >= first && offset < (uintptr_t)hdr->used_bytes;
}

#if defined(KEEL_WASM_LEAN_MEM)
bool keel_mem_arena_owns(const keel_chunk_mgr_t* mgr, const void* ptr);
void keel_mem_arena_freeze(keel_chunk_mgr_t* mgr);
void keel_mem_arena_adopt(keel_chunk_mgr_t* dst, keel_chunk_mgr_t* src);
#else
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
#if defined(KEEL_NATIVE_ARENA_OBS)
    /* Translate the unshifted arena boundary into physical coordinates.
     * The bump limit is the earlier of the logical and physical boundaries. */
    uint32_t logical_end;
    uint32_t bump_limit;
#endif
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

extern keel_chunk_pool_t keel_mem_global_chunks;
extern chunk_chain_t keel_mem_cached_arena_chunks;
extern arena_cache_t* keel_mem_arena_caches;

void keel_mem_lock_chunks(void);
void keel_mem_unlock_chunks(void);
bool keel_mem_sanitize_enabled(void);
uint64_t keel_mem_next_id(void);
arena_cache_t* keel_mem_current_cache(void);
chunk_record_t* keel_mem_find_chunk(const void* base);
chunk_record_t* keel_mem_acquire_chunk(keel_chunk_pool_t* pool);
void keel_mem_release_chunk(chunk_record_t* entry, bool advise_reclaim);
void keel_mem_detach_chunk(chunk_record_t* entry);
void keel_mem_delete_chunk(chunk_record_t* entry);
void keel_mem_delete_first_chunk(chunk_chain_t* chain);
void keel_mem_chain_splice(chunk_chain_t* dst, chunk_chain_t* src);
void keel_mem_release_arena_lease(arena_lease_t* lease);
keel_chunk_mgr_t* keel_mem_create_chunk_mgr(int64_t budget_bytes, bool modal);
bool keel_mem_is_arena_chunk(const chunk_record_t* entry);
enum arena_state keel_mem_admit_arena(arena_lease_t* lease);
void keel_mem_leave_arena(arena_lease_t* lease, enum arena_state state);
void keel_mem_publish_arena(arena_lease_t* lease, enum arena_state state);
bool keel_mem_admit_arena_ref(chunk_record_t* entry, const void* ptr, const uint64_t* generation,
                     bool ending, enum arena_state* admitted);
void keel_mem_adjust_arena_borrows(chunk_record_t* entry, int delta, enum arena_state state);
#endif

static inline bool island_require_frozen(const keel_island_t* island) {
    if (keel_island_is_frozen(island)) return true;
    keel_trap(KEEL_RT_TRAP_TEXT("operation requires a frozen island"));
    return false;
}

static inline bool keel_mem_island_require_unpinned(uint32_t pin_depth) {
    if (!pin_depth) return true;
    keel_trap(KEEL_RT_TRAP_TEXT("operation requires an unpinned island"));
    return false;
}

static inline void keel_mem_island_pin_mut(uint32_t* depth, uint64_t* pinned_fiber, uint64_t fiber_id) {
    if (*depth && *pinned_fiber != fiber_id) {
        keel_trap(KEEL_RT_TRAP_TEXT("mutable island is pinned by another fiber"));
        return;
    }
    if (*depth == UINT32_MAX) {
        keel_trap(KEEL_RT_TRAP_TEXT("mutable island pin overflow"));
        return;
    }
    *pinned_fiber = fiber_id;
    ++*depth;
}

static inline bool keel_mem_island_unpin_mut(uint32_t* depth, uint64_t* pinned_fiber, uint64_t fiber_id) {
    if (!*depth || *pinned_fiber != fiber_id) {
        keel_trap(KEEL_RT_TRAP_TEXT("invalid mutable island unpin"));
        return false;
    }
    if (--*depth == 0) {
        *pinned_fiber = 0;
        return true;
    }
    return false;
}

static inline size_t island_import_index(keel_island_t* const* imports, size_t count, uint64_t id) {
    size_t lo = 0;
    size_t hi = count;
    while (lo < hi) {
        size_t mid = lo + (hi - lo) / 2;
        if (imports[mid]->mgr_id < id) lo = mid + 1;
        else hi = mid;
    }
    return lo;
}

static inline bool island_reserve_imports(keel_island_t*** imports, size_t count, size_t* capacity, size_t extra) {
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

static inline const void* keel_mem_island_import_frozen(keel_island_t*** imports, size_t* count, size_t* capacity,
                                        keel_island_t* src) {
    if (!island_require_frozen(src)) return NULL;
    size_t pos = island_import_index(*imports, *count, src->mgr_id);
    if (pos == *count || (*imports)[pos] != src) {
        if (!island_reserve_imports(imports, *count, capacity, 1)) {
            keel_trap(KEEL_RT_TRAP_TEXT("island import allocation failed"));
            return NULL;
        }
        if (!keel_island_retain_frozen(src)) return NULL;
        memmove(*imports + pos + 1, *imports + pos, (*count - pos) * sizeof(**imports));
        (*imports)[pos] = src;
        ++*count;
    }
    return src->root;
}
#if !defined(KEEL_WASM_LEAN_MEM)
void keel_mem_island_drop_ref(keel_island_t* island, keel_island_t** pending);
void keel_mem_island_reclaim(keel_island_t* pending);
#endif
#endif /* !__cplusplus */
