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

/* The stackless runtime references this Kova sync export while the
 * bootstrap compiler is being linked, before the full std.sync exports exist.
 * A bootstrap compiler never executes a vscope wait, so a closed result is
 * sufficient here. A normal Kova binary supplies the strong export. */
SEED_WEAK int32_t kova_vscope_join_arm_stackless(int64_t scope, void* op, void* ctx,
                                                 void* state, uint64_t* out_deadline,
                                                 int32_t* out_phase, int32_t* out_result);
int32_t kova_vscope_join_arm_stackless(int64_t scope, void* op, void* ctx,
                                       void* state, uint64_t* out_deadline,
                                       int32_t* out_phase, int32_t* out_result) {
    (void)scope;
    (void)op;
    (void)ctx;
    (void)state;
    (void)out_deadline;
    (void)out_phase;
    if (out_result) *out_result = -1;
    return 4;
}

SEED_WEAK int32_t kova_http_shutdown_wait_finish(void* stop, int32_t status);
int32_t kova_http_shutdown_wait_finish(void* stop, int32_t status) {
    (void)stop;
    return status;
}

SEED_WEAK int32_t kova_vscope_join_complete_stackless(int64_t scope, int32_t status, int32_t phase,
                                                      void* op, void* ctx, void* state,
                                                      uint64_t* out_deadline, int32_t* out_phase,
                                                      int32_t* out_result);
int32_t kova_vscope_join_complete_stackless(int64_t scope, int32_t status, int32_t phase,
                                            void* op, void* ctx, void* state,
                                            uint64_t* out_deadline, int32_t* out_phase,
                                            int32_t* out_result) {
    (void)scope;
    (void)status;
    (void)phase;
    (void)op;
    (void)ctx;
    (void)state;
    (void)out_deadline;
    (void)out_phase;
    if (out_result) *out_result = -1;
    return 1;
}

/* The stage-1 compiler does not execute application synchronization or I/O.
 * Keep the native runtime's optional Kova-owned hooks weak until the full
 * standard library exports are linked into a normal program. */
#define SEED_KOVA_HOOK(name) \
    SEED_WEAK int64_t name(void); \
    int64_t name(void) { return 0; }
SEED_KOVA_HOOK(kova_sl_note_suspend)
SEED_KOVA_HOOK(kova_sl_wait_wake)
SEED_KOVA_HOOK(kova_sl_park_link_task)
SEED_KOVA_HOOK(kova_sl_park_unlink_task)
SEED_KOVA_HOOK(kova_sl_wait_finish_stackless)
SEED_KOVA_HOOK(kova_sl_wait_abort_stackless)
SEED_KOVA_HOOK(kova_sl_wait_state_size)
SEED_KOVA_HOOK(kova_sl_arm_comutex)
SEED_KOVA_HOOK(kova_sl_arm_comutex_uninterruptible)
SEED_KOVA_HOOK(kova_sl_arm_semaphore)
SEED_KOVA_HOOK(kova_sl_arm_semaphore_uninterruptible)
SEED_KOVA_HOOK(kova_sl_arm_rwlock)
SEED_KOVA_HOOK(kova_sl_rwlock_republish_exclusive)
SEED_KOVA_HOOK(kova_sl_arm_completion)
SEED_KOVA_HOOK(kova_sl_arm_oneshot)
SEED_KOVA_HOOK(kova_sl_arm_watch)
SEED_KOVA_HOOK(kova_sl_arm_broadcast)
SEED_KOVA_HOOK(kova_sl_arm_mpmc_chan)
SEED_KOVA_HOOK(kova_select_arm_stackless)
SEED_KOVA_HOOK(kova_select_finish_stackless)
SEED_KOVA_HOOK(kova_sl_mutex_try_step)
SEED_KOVA_HOOK(kova_sl_rwlock_try_read_step)
SEED_KOVA_HOOK(kova_sl_rwlock_try_write_step)
SEED_KOVA_HOOK(kova_vsupervisor_drain_arm_stackless)
SEED_KOVA_HOOK(kova_vscope_release_stackless_child)
SEED_KOVA_HOOK(kova_vthread_poll_idle)
SEED_KOVA_HOOK(kova_http_shutdown_wait_parts)
#undef SEED_KOVA_HOOK

#define SEED_KEEL_HOOK(name) \
    SEED_WEAK int64_t name(void); \
    int64_t name(void) { return 0; }
SEED_KEEL_HOOK(keel_once_begin_stackless)
SEED_KEEL_HOOK(keel_singleflight_begin_stackless)
SEED_KEEL_HOOK(keel_singleflight_finish_stackless)
SEED_KEEL_HOOK(keel_singleflight_commit)
SEED_KEEL_HOOK(keel_tcp_connect_addr)
SEED_KEEL_HOOK(keel_tcp_close)
SEED_KEEL_HOOK(keel_bytes_data)
SEED_KEEL_HOOK(keel_bytes_len)
SEED_KEEL_HOOK(keel_bytes_capacity)
SEED_KEEL_HOOK(keel_bytes_commit)
#undef SEED_KEEL_HOOK

/* The ring uses this address to identify arena retirement events. */
SEED_WEAK void keel_mem_warn_arena_bloat(uintptr_t label, int64_t used, int64_t live);
void keel_mem_warn_arena_bloat(uintptr_t label, int64_t used, int64_t live) {
    (void)label;
    (void)used;
    (void)live;
}
