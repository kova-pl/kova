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

bool keel_seed_atomic_cmpxchg_u64(uintptr_t addr, uint64_t expected, uint64_t desired, uintptr_t out);

bool keel_seed_atomic_cmpxchg_u64(uintptr_t addr, uint64_t expected, uint64_t desired, uintptr_t out) {
    bool exchanged = atomic_compare_exchange_strong_explicit(
        (_Atomic uint64_t*)addr, &expected, desired, memory_order_acq_rel, memory_order_acquire);
    if (out) *(uint64_t*)out = expected;
    return exchanged;
}

uint32_t keel_seed_atomic_load_u32(uintptr_t addr, int32_t order);
void keel_seed_atomic_store_u32(uintptr_t addr, uint32_t value, int32_t order);
bool keel_seed_atomic_cmpxchg_u32(uintptr_t addr, uint32_t expected, uint32_t desired, uintptr_t out);

uint32_t keel_seed_atomic_load_u32(uintptr_t addr, int32_t order) {
    return atomic_load_explicit((const _Atomic uint32_t*)addr,
        order == 0 ? memory_order_relaxed : order == 4 ? memory_order_seq_cst : memory_order_acquire);
}

void keel_seed_atomic_store_u32(uintptr_t addr, uint32_t value, int32_t order) {
    atomic_store_explicit((_Atomic uint32_t*)addr, value,
        order == 0 ? memory_order_relaxed : order == 4 ? memory_order_seq_cst : memory_order_release);
}

bool keel_seed_atomic_cmpxchg_u32(uintptr_t addr, uint32_t expected, uint32_t desired, uintptr_t out) {
    bool exchanged = atomic_compare_exchange_strong_explicit(
        (_Atomic uint32_t*)addr, &expected, desired, memory_order_acq_rel, memory_order_acquire);
    if (out) *(uint32_t*)out = expected;
    return exchanged;
}
