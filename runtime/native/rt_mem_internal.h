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
