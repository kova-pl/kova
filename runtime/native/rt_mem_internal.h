#pragma once

#include "kova/runtime/rt_mem.h"

#if !defined(KEEL_WASM_MINIMAL) && !defined(__wasm__)
#ifdef __cplusplus
extern "C" {
#endif

enum {
    KEEL_MEM_PC_DEPTH = 4,
    KEEL_MEM_PC_SLOTS = 2048,
    KEEL_MEM_PC_OVERFLOW = KEEL_MEM_PC_SLOTS + 1,
    KEEL_MEM_MAX_START_OFFSET = 512,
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
/* Global pool spans and shared quarantine, plus process RSS (zero if unavailable). */
typedef struct { uint64_t live_bytes, cached_bytes, quarantine_bytes, committed_bytes, resident_bytes; } keel_arena_memory_t;
void keel_mem_arena_memory(keel_arena_memory_t* out);

typedef enum {
    KOVA_ARENA_RETENTION_BOUNDED_LIVE = 0,
    KOVA_ARENA_RETENTION_INTENTIONAL_FROZEN = 1,
    KOVA_ARENA_RETENTION_INTENTIONAL_PINNED = 2,
    KOVA_ARENA_RETENTION_SUSPECT_GROWTH = 3,
    KOVA_ARENA_RETENTION_UNCERTAIN = 4,
} kova_arena_retention_class_t;

enum {
    KOVA_ARENA_UNCERTAINTY_NONE = 0u,
    KOVA_ARENA_UNCERTAINTY_INITIAL_UNATTRIBUTED = 1u << 0,
    KOVA_ARENA_UNCERTAINTY_OBS_OFF_CHUNKS = 1u << 1,
    KOVA_ARENA_UNCERTAINTY_STACK_OVERFLOW = 1u << 2,
    KOVA_ARENA_UNCERTAINTY_MISSING_RELEASE = 1u << 3,
    KOVA_ARENA_UNCERTAINTY_TRACKER_DROPPED = 1u << 4,
    KOVA_ARENA_UNCERTAINTY_DETACHED_BORROWS = 1u << 5,
};

typedef struct {
    uint64_t origin_mgr_id;
    uint64_t committed_bytes;
    uint64_t live_used_bytes;
    uint32_t grow_stack_id;
    uint32_t chunk_count;
    uint32_t transferred_chunks;
    uint32_t reserved;
} kova_arena_site_attribution_t;

typedef struct {
    uint64_t owner_mgr_id;
    uint64_t generation;
    uint64_t frozen_refs;
    uint64_t live_used_bytes;
    uint64_t committed_chunk_bytes;
    uint64_t attributed_bytes;
    uint64_t unattributed_bytes;
    uint64_t transferred_bytes;
    uint64_t metadata_bytes_this;
    uint64_t metadata_bytes_1gib;
    uint64_t top_site_bytes;
    uint64_t dropped_release_events;
    uint32_t island_mode;
    uint32_t pin_depth;
    uint32_t active_borrows;
    uint32_t imported_frozen_count;
    uint32_t total_chunks;
    uint32_t observed_chunks;
    uint32_t unattributed_chunks;
    uint32_t overflow_chunks;
    uint32_t transferred_chunks;
    uint32_t sampling_stride_bytes;
    uint32_t sampling_rate_ppm;
    uint32_t obs_mode;
    uint32_t depot_used_slots;
    uint32_t depot_capacity_slots;
    uint32_t top_grow_stack_id;
    uint32_t site_count;
    uint32_t retention_class;
    uint32_t uncertainty_flags;
    bool is_confirmed_leak;
    bool is_reclamation_license;
    uint8_t reserved[6];
} kova_arena_attribution_report_t;

uint32_t kova_mem_obs_mode(void);
uint32_t kova_mem_obs_depot_used(void);
uint64_t kova_mem_obs_per_chunk_metadata_bytes(void);
uint64_t kova_mem_obs_metadata_bytes_1gib(void);
/* Read-only census for a live arena manager or ArenaIsland/FrozenIsland.
 * Diagnostic-only: never mutates, reclaims, or frees any live resource. */
bool kova_mem_arena_census(const keel_chunk_mgr_t* mgr,
                           kova_arena_attribution_report_t* out_report,
                           kova_arena_site_attribution_t* out_sites,
                           size_t sites_cap);
bool kova_mem_island_census(const keel_island_t* island,
                            kova_arena_attribution_report_t* out_report,
                            kova_arena_site_attribution_t* out_sites,
                            size_t sites_cap);
/* Honest diagnostic classifier. Always preserves is_reclamation_license=false
 * and refuses confirmed-leak assertions whenever release visibility has gaps. */
void kova_mem_attribution_classify(kova_arena_attribution_report_t* report,
                                   uint64_t growth_threshold_bytes,
                                   uint64_t observed_resets,
                                   uint64_t dropped_release_events,
                                   uint64_t tracker_dropped_events);

#ifdef __cplusplus
}
#endif
#endif

#ifndef __cplusplus
#include "kova/runtime/rt_alloc.h"
#define KEEL_RT_WASM_INTERNAL
#include "kova/runtime/rt_wasm.h"

#if !defined(__wasm__)
#include "kova/runtime/rt_internal.h"
typedef struct arena_cache arena_cache_t;
typedef struct {
    struct keel_chunk_record* first;
    struct keel_chunk_record* last;
    size_t count;
} chunk_chain_t;

void keel_mem_drain_shared_cache(void);
void kova_mem_destroy_thread_cache(arena_cache_t* cache);
bool keel_mem_asan_active(void);
void keel_mem_asan_poison(void* addr, size_t size);
void keel_mem_asan_unpoison(void* addr, size_t size);
#endif
#endif /* !__cplusplus */
