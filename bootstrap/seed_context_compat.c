/* Frozen bootstrap compilers and the first objects they generate may use
 * these entry points. Application runtime archives omit them. */
#include "keel/runtime/rt_internal.h"

#include <stdatomic.h>
#include <stdlib.h>

typedef struct {
    keel_evidence_frame_t frame;
    keel_cleanup_node_t cleanup;
    keel_ctx_evidence_t entry;
} seed_context_binding_t;

static void seed_context_release(void* context, keel_cleanup_reason_t reason) {
    (void)reason;
    free(context);
}

void keel_ctx_push(uint64_t id, const void* value);
void keel_ctx_pop(uint64_t id);
const void* keel_ctx_get(uint64_t id);

void keel_ctx_push(uint64_t id, const void* value) {
    seed_context_binding_t* binding = malloc(sizeof(*binding));
    if (!binding) keel_trap("cannot allocate bootstrap context binding");
    binding->entry = (keel_ctx_evidence_t){id, value};
    binding->frame = (keel_evidence_frame_t){NULL, &binding->entry};
    keel_cleanup_push(&binding->cleanup, KEEL_CLEANUP_KIND_EVIDENCE, seed_context_release, &binding->frame);
}

void keel_ctx_pop(uint64_t id) {
    for (keel_cleanup_node_t* node = keel_cleanup_top(); node; node = node->prev) {
        if (node->fn != seed_context_release) continue;
        seed_context_binding_t* binding = node->ctx;
        if (binding->entry.type_id == id) {
            if (!keel_cleanup_try_remove(node)) keel_trap("invalid bootstrap context binding");
            free(binding);
        }
        return;
    }
}

const void* keel_ctx_get(uint64_t id) {
    for (const keel_cleanup_node_t* node = keel_cleanup_top(); node; node = node->prev) {
        if (node->fn != seed_context_release) continue;
        const seed_context_binding_t* binding = node->ctx;
        if (binding->entry.type_id == id) return binding->entry.value;
    }
    return keel_evidence_manager_get(id);
}

#define SEED_CMPXCHG(width, type) \
    bool keel_seed_atomic_cmpxchg_##width(uintptr_t addr, type expected, type desired, uintptr_t out); \
    bool keel_seed_atomic_cmpxchg_##width(uintptr_t addr, type expected, type desired, uintptr_t out) { \
        bool exchanged = atomic_compare_exchange_strong_explicit( \
            (_Atomic type*)addr, &expected, desired, memory_order_acq_rel, memory_order_acquire); \
        if (out) *(type*)out = expected; \
        return exchanged; \
    }
SEED_CMPXCHG(u32, uint32_t)
SEED_CMPXCHG(u64, uint64_t)

uint32_t keel_seed_atomic_load_u32(uintptr_t addr, int32_t order);
uint32_t keel_seed_atomic_load_u32(uintptr_t addr, int32_t order) {
    return atomic_load_explicit((const _Atomic uint32_t*)addr,
        order == 0 ? memory_order_relaxed : order == 4 ? memory_order_seq_cst : memory_order_acquire);
}

void keel_seed_atomic_store_u32(uintptr_t addr, uint32_t value, int32_t order);
void keel_seed_atomic_store_u32(uintptr_t addr, uint32_t value, int32_t order) {
    atomic_store_explicit((_Atomic uint32_t*)addr, value,
        order == 0 ? memory_order_relaxed : order == 4 ? memory_order_seq_cst : memory_order_release);
}

/* The bootstrap recorder references these hooks before libkova_rt_core
 * exists. The public compiler links without this seed archive. */
#if defined(__GNUC__) || defined(__clang__)
#define SEED_WEAK __attribute__((weak))
#else
#define SEED_WEAK
#endif

SEED_WEAK void kova_obs_install(uintptr_t cell, uint32_t elevated);
void kova_obs_install(uintptr_t cell, uint32_t elevated) {
    (void)cell;
    (void)elevated;
}

SEED_WEAK void kova_obs_manager(uint16_t kind, uint32_t loc, uint64_t arena,
    uint64_t ledger, uint64_t bytes, uint8_t reason);
void kova_obs_manager(uint16_t kind, uint32_t loc, uint64_t arena,
    uint64_t ledger, uint64_t bytes, uint8_t reason) {
    (void)kind;
    (void)loc;
    (void)arena;
    (void)ledger;
    (void)bytes;
    (void)reason;
}

/* The ring uses this address to identify arena retirement events. */
SEED_WEAK void keel_mem_warn_arena_bloat(uintptr_t label, int64_t used, int64_t live);
void keel_mem_warn_arena_bloat(uintptr_t label, int64_t used, int64_t live) {
    (void)label;
    (void)used;
    (void)live;
}
