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
#if !defined(_WIN32) && (defined(__GNUC__) || defined(__clang__))
#define SEED_WEAK __attribute__((weak))
#else
#define SEED_WEAK
#endif

/* The stage-1 compiler does not execute application synchronization or I/O.
 * Keep the native runtime's optional Kova-owned hooks weak until the full
 * standard library exports are linked into a normal program. */
#if defined(_WIN32)
#define SEED_KOVA_HOOK(name) \
    int64_t seed_##name(void) { return 0; }
#else
#define SEED_KOVA_HOOK(name) \
    SEED_WEAK int64_t name(void); \
    int64_t name(void) { return 0; }
#endif
SEED_KOVA_HOOK(kova_sl_arm_comutex_uninterruptible)
SEED_KOVA_HOOK(kova_sl_arm_semaphore_uninterruptible)
#if defined(_WIN32)
#pragma comment(linker, "/alternatename:kova_sl_arm_comutex_uninterruptible=seed_kova_sl_arm_comutex_uninterruptible")
#pragma comment(linker, "/alternatename:kova_sl_arm_semaphore_uninterruptible=seed_kova_sl_arm_semaphore_uninterruptible")
#endif
#undef SEED_KOVA_HOOK

#if defined(_WIN32)
#define SEED_KEEL_HOOK(name) \
    int64_t seed_##name(void) { return 0; }
#else
#define SEED_KEEL_HOOK(name) \
    SEED_WEAK int64_t name(void); \
    int64_t name(void) { return 0; }
#endif
SEED_KEEL_HOOK(keel_tcp_close)
SEED_KEEL_HOOK(keel_bytes_data)
SEED_KEEL_HOOK(keel_bytes_len)
SEED_KEEL_HOOK(keel_bytes_capacity)
SEED_KEEL_HOOK(keel_bytes_commit)
#if defined(_WIN32)
#pragma comment(linker, "/alternatename:keel_tcp_close=seed_keel_tcp_close")
#pragma comment(linker, "/alternatename:keel_bytes_data=seed_keel_bytes_data")
#pragma comment(linker, "/alternatename:keel_bytes_len=seed_keel_bytes_len")
#pragma comment(linker, "/alternatename:keel_bytes_capacity=seed_keel_bytes_capacity")
#pragma comment(linker, "/alternatename:keel_bytes_commit=seed_keel_bytes_commit")
#endif
#undef SEED_KEEL_HOOK
