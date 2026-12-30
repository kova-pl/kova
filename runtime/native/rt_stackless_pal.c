#include "carrier_heartbeat.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_keel_abi.h"
#include "kova/runtime/rt_perf_counters.h"
#include "rt_alloc_alignment.h"
#include "rt_execution_facts.h"
#include "rt_causal_internal.h"
#include "rt_sched_park.h"
#include "rt_sched_sync_internal.h"
#include "rt_stackless_internal.h"
#include "rt_task_local_internal.h"
#include "task_envelope.h"

#include <stdlib.h>
#include <string.h>

extern struct keel_cancel_owner* kova_task_inherit_cancel(const struct keel_cancel_state* state);

typedef struct {
    void* task;
    _Atomic size_t claimed;
    _Atomic uint32_t gen;
} sl_wait_target_t;

/* Kova owns the record and queues. Keep C-owned storage in the same
 * allocation so that the scheduler needs no additional task allocations. */
typedef struct {
    keel_os_mutex_t gate;
    kova_sched_park_t park;
    keel_deadline_queue_t timers;
    _Atomic uintptr_t handle;
} sl_sched_platform_t;

typedef struct {
    keel_os_mutex_t* gate;
    kova_sched_park_t* park;
    keel_deadline_queue_t* timers;
    keel_ws_sched_t* pool;
} sl_sched_view_t;

typedef struct {
    keel_task_ctx_t ctx;
    struct keel_cancel_owner* inherited_cancel;
    struct keel_cancel_state* saved_cancel;
    keel_task_envelope_64b_t* saved_envelope;
    keel_exec_rec_t* bound_carrier;
    sl_wait_target_t wake_target;
    _Atomic uint32_t wait_reg_gen;
    bool started;
} sl_task_platform_t;

typedef struct sl_task_view {
    keel_timer_node_t timer;
    sl_task_platform_t* platform;
    keel_async_slab_t* slab;
    keel_task_envelope_64b_t* envelope;
    keel_task_causal_slot_t* causal;
    keel_task_local_t** task_local;
    keel_wait_op_t* wait;
    keel_carrier_wait_node_t* node;
} sl_task_view_t;

typedef struct {
    keel_os_mutex_t* cpu_gate;
    uintptr_t cpu, sched;
    _Atomic uintptr_t stackless;
    size_t workers, max_tasks;
    bool isolated;
    _Atomic bool shutdown;
    bool draining, pump_sl, retiring, drained;
    uint64_t owner, id, next, users, cleanup_failure, offloads;
    keel_os_mutex_t* sl_gate;
} sl_manager_view_t;

#define CHECK_OFFSET(type, field, offset) _Static_assert(offsetof(type, field) == KOVA_##offset, #offset)
_Static_assert(sizeof(sl_sched_view_t) == KOVA_S_READY_HEAD && _Alignof(sl_sched_view_t) == 8,
               "scheduler platform prefix");
CHECK_OFFSET(sl_sched_view_t, gate, S_GATE);
CHECK_OFFSET(sl_sched_view_t, park, S_PARK);
CHECK_OFFSET(sl_sched_view_t, timers, S_TIMERS);
CHECK_OFFSET(sl_sched_view_t, pool, S_POOL);
_Static_assert(sizeof(sl_task_view_t) == KOVA_T_SCHED && _Alignof(sl_task_view_t) == 8,
               "task platform prefix");
_Static_assert(offsetof(sl_task_view_t, platform) == 32, "task platform pointer");
CHECK_OFFSET(sl_task_view_t, slab, T_SLAB);
CHECK_OFFSET(sl_task_view_t, envelope, T_ENVELOPE);
CHECK_OFFSET(sl_task_view_t, causal, T_CAUSAL);
CHECK_OFFSET(sl_task_view_t, task_local, T_LOCAL_SLOT);
CHECK_OFFSET(sl_task_view_t, wait, T_WAIT_OP);
CHECK_OFFSET(sl_task_view_t, node, T_WAIT_NODE);
CHECK_OFFSET(keel_sl_task_layout_t, deadline, T_DEADLINE);
CHECK_OFFSET(keel_sl_task_layout_t, run.next_ready, T_NEXT_READY);
CHECK_OFFSET(keel_sl_task_layout_t, sched_deadline_ns, T_SCHED_DEADLINE);
CHECK_OFFSET(keel_sl_task_layout_t, sched_priority, T_SCHED_PRIORITY);
CHECK_OFFSET(keel_sl_task_layout_t, sched_flags, T_SCHED_FLAGS);
CHECK_OFFSET(keel_sl_task_layout_t, mail_next, T_MAIL_NEXT);
CHECK_OFFSET(keel_sl_task_layout_t, bytes, T_BYTES);
_Static_assert(sizeof(sl_manager_view_t) == KOVA_M_BYTES && _Alignof(sl_manager_view_t) == 8,
               "virtual thread manager");
CHECK_OFFSET(sl_manager_view_t, cpu_gate, M_CPU_GATE);
CHECK_OFFSET(sl_manager_view_t, stackless, M_STACKLESS);
CHECK_OFFSET(sl_manager_view_t, shutdown, M_SHUTDOWN);
CHECK_OFFSET(sl_manager_view_t, sl_gate, M_SL_GATE);
#undef CHECK_OFFSET

typedef struct {
    sl_task_view_t* task;
    int64_t status;
} sl_tls_t;

static KEEL_THREAD_LOCAL keel_task_ctx_t* g_current_task_ctx;

keel_task_ctx_t* keel_sl_current_ctx(void) {
    return g_current_task_ctx;
}

keel_task_ctx_t* keel_sl_swap_ctx(keel_task_ctx_t* next) {
    keel_task_ctx_t* previous = g_current_task_ctx;
    g_current_task_ctx = next;
    return previous;
}

keel_scope_stacks_t* keel_task_ctx_scopes(keel_task_ctx_t* ctx) {
    if (!ctx) return NULL;
    if (!ctx->scopes) {
        keel_scope_stacks_t* scopes = malloc(sizeof(*scopes));
        if (!scopes) keel_rt_fatal_trap("out of memory allocating task evidence stacks");
        memset(scopes, 0, offsetof(keel_scope_stacks_t, legacy_mem));
        ctx->scopes = scopes;
    }
    return ctx->scopes;
}

void keel_task_ctx_init(keel_task_ctx_t* ctx, size_t frame_limit) {
    if (!ctx) return;
    memset(ctx, 0, sizeof(*ctx));
    const keel_context_frame_t* parent = keel_current_frame();
    if (parent) ctx->ctx_frame = *parent;
    ctx->ctx_frame.shared_write_lock_depth = 0;
    ctx->ctx_frame_ptr = &ctx->ctx_frame;
    ctx->shield_cancel.shielded = true;
    keel_cancel_shield_state_t sh = keel_task_shield_state();
    keel_task_ctx_t* parent_sl = keel_sl_current_ctx();
    if (sh.depth > 0) {
        ctx->cancel_shield_depth = sh.depth;
        ctx->cancel_shield_deadline = sh.deadline_ns;
        ctx->shield_cancel.deadline_ns = sh.deadline_ns > INT64_MAX ? INT64_MAX : (int64_t)sh.deadline_ns;
    } else if (parent_sl && parent_sl->cleanup_depth > 0) {
        ctx->cancel_shield_depth = 1;
    }
    atomic_init(&ctx->canceled, 0);
    ctx->envelope = keel_task_envelope_inherit(keel_obs_task_envelope_current());
    ctx->task_local = keel_task_local_retain(*keel_task_local_current());
    keel_async_slab_init(&ctx->arena, frame_limit ? frame_limit : KEEL_ASYNC_FRAME_LIMIT);
}

void keel_task_ctx_destroy(keel_task_ctx_t* ctx) {
    if (!ctx) return;
    if (ctx->park_cancel_fn) {
        void (*cancel_fn)(void*) = ctx->park_cancel_fn;
        void* cancel_arg = ctx->park_cancel_arg;
        ctx->park_cancel_fn = NULL;
        ctx->park_cancel_arg = NULL;
        cancel_fn(cancel_arg);
    }
    if (!keel_trap_unwinding()) keel_trap_info_clear(&ctx->isolation);
    keel_async_slab_destroy(&ctx->arena);
    free(ctx->scopes);
    ctx->scopes = NULL;
    keel_task_envelope_release(&ctx->envelope);
    keel_task_local_release(ctx->task_local);
    ctx->task_local = NULL;
    keel_task_causal_clear_admissions(&ctx->causal);
}

keel_task_ctx_t* keel_task_ctx_create(size_t frame_limit) {
    keel_task_ctx_t* ctx = keel_task_aligned_alloc(sizeof(*ctx));
    if (!ctx) return NULL;
    keel_task_ctx_init(ctx, frame_limit);
    return ctx;
}

void keel_task_ctx_free(keel_task_ctx_t* ctx) {
    if (!ctx) return;
    keel_task_ctx_destroy(ctx);
    keel_task_aligned_free(ctx);
}

void* kova_sl_tls(void) {
    static KEEL_THREAD_LOCAL sl_tls_t slot;
    return &slot;
}

static keel_task_ctx_t* current_bound_ctx(void) {
    keel_task_ctx_t* ctx = g_current_task_ctx;
    if (!ctx) return NULL;
    if (ctx->sched_task_view) {
        sl_task_view_t* view = (sl_task_view_t*)ctx->sched_task_view;
        if (view->platform->bound_carrier != keel_task_current_exec()) return NULL;
    }
    return ctx;
}

keel_async_slab_t* kova_sl_current_slab(void) {
    keel_task_ctx_t* ctx = g_current_task_ctx;
    return ctx ? &ctx->arena : NULL;
}

keel_async_frame_hdr_t** keel_async_frame_slot(void) {
    keel_task_ctx_t* ctx = g_current_task_ctx;
    return ctx ? &ctx->frame_head : NULL;
}

uint64_t* keel_stackless_owner_id_slot(void) {
    keel_task_ctx_t* ctx = g_current_task_ctx;
    return ctx ? &ctx->envelope.task_id_gen : NULL;
}

keel_task_causal_slot_t* keel_stackless_causal_slot(void) {
    keel_task_ctx_t* ctx = current_bound_ctx();
    return ctx ? &ctx->causal : NULL;
}

keel_task_local_t** keel_stackless_task_local_slot(void) {
    keel_task_ctx_t* ctx = current_bound_ctx();
    return ctx ? &ctx->task_local : NULL;
}

/* Only the running step owns the task. A parked task carries its own
 * cleanup state. Neither a carrier TLS slot nor a parent task owns it. */
static keel_task_ctx_t* current_ctx(void) {
    keel_task_ctx_t* ctx = g_current_task_ctx;
    if (!ctx) {
        sl_task_view_t* view = ((sl_tls_t*)kova_sl_tls())->task;
        if (view) ctx = &view->platform->ctx;
    }
    if (!ctx) keel_rt_fatal_trap("managed coroutine outside a task");
    return ctx;
}

void keel_sl_cleanup_claim(void) {
    keel_task_ctx_t* ctx = current_ctx();
    if (ctx->draining_frames == UINT32_MAX) keel_rt_fatal_trap("too many live cleanup frames");
    ++ctx->draining_frames;
}

void keel_sl_cleanup_finish(void) {
    keel_task_ctx_t* ctx = current_ctx();
    if (!ctx->draining_frames) keel_rt_fatal_trap("cleanup frame already finished");
    --ctx->draining_frames;
}

void kova_sl_check_pending_destroy(void) {
    keel_task_ctx_t* ctx = g_current_task_ctx;
    if (!ctx) {
        sl_task_view_t* view = ((sl_tls_t*)kova_sl_tls())->task;
        if (view) ctx = &view->platform->ctx;
    }
    if (ctx && ctx->draining_frames)
        keel_rt_fatal_trap("pending cleanup requires cooperative drain");
}

static void mask_cleanup_ctx(keel_task_ctx_t* ctx) {
    sl_task_view_t* view = (sl_task_view_t*)ctx->sched_task_view;
    if (view) {
        view->platform->saved_cancel = ctx->ctx_frame.cancel_state;
        ctx->ctx_frame.cancel_state = NULL;
    } else if (ctx->sync_wait) {
        ctx->sync_wait->saved_cancel = ctx->ctx_frame.cancel_state;
        ctx->ctx_frame.cancel_state = NULL;
    }
}

/* No sidecar dependency in the default runtime. Only an attached meter
 * installs the process-wide observer, shared by all dispatch threads. */
static _Atomic(KovaCleanupHook) cleanup_hook;

void kova_sl_install_cleanup_hook(KovaCleanupHook hook) {
    if (!atomic_load_explicit(&cleanup_hook, memory_order_relaxed))
        atomic_store_explicit(&cleanup_hook, hook, memory_order_relaxed);
}

static void observe_cleanup(keel_task_ctx_t* ctx, bool entering) {
    KovaCleanupHook hook = atomic_load_explicit(&cleanup_hook, memory_order_relaxed);
    if (hook && ctx->sched_task_view) hook((uintptr_t)ctx->sched_task_view, entering);
}

void keel_sl_cleanup_enter(void) {
    keel_task_ctx_t* ctx = current_ctx();
    if (!ctx->draining_frames || ctx->cleanup_depth == UINT32_MAX)
        keel_rt_fatal_trap("invalid deferred cleanup entry");
    if (!ctx->cleanup_depth) {
        /* Latch before shielding, for the whole LIFO sequence. A cancellation
         * while parked in cleanup cannot change this scope's exit reason. */
        ctx->cancelled_exit = keel_task_is_cancelled() ? 1 : 0;
        mask_cleanup_ctx(ctx);
        observe_cleanup(ctx, true);
    }
    ++ctx->cleanup_depth;
}

bool keel_sl_cleanup_cancelled(void) {
    keel_task_ctx_t* ctx = current_ctx();
    return ctx->cleanup_depth ? (ctx->cancelled_exit != 0) : keel_task_is_cancelled();
}

void keel_sl_cleanup_leave(void) {
    keel_task_ctx_t* ctx = current_ctx();
    if (!ctx->cleanup_depth) keel_rt_fatal_trap("unbalanced deferred cleanup");
    if (!--ctx->cleanup_depth) {
        observe_cleanup(ctx, false);
        sl_task_view_t* view = (sl_task_view_t*)ctx->sched_task_view;
        if (view) {
            ctx->ctx_frame.cancel_state = view->platform->saved_cancel;
        } else if (ctx->sync_wait) {
            ctx->ctx_frame.cancel_state = ctx->sync_wait->saved_cancel;
        }
    }
}

void* kova_sl_stat_storage(void) {
    static _Atomic int64_t counters[5];
    return counters;
}

#define SL_SCHED_REG_BLOCK_CAP 64u
#define SL_REG_MAX_BLOCKS      1024u
#define SL_REG_MAX_SLOTS       65535u /* slot indices 0..65534 -> handle idx1 1..65535 */

#define SL_REG_REF_MASK        0xFFFFULL           /* bits 0..15: up to 65,535 concurrent callers */
#define SL_REG_OPEN_BIT        (1ULL << 16)        /* bit 16 */
#define SL_REG_GEN_SHIFT       17u
#define SL_REG_GEN_MASK        0x7FFFFFFFULL       /* bits 17..47: 31-bit non-zero generation */

#define SL_HANDLE_IDX_MASK     0xFFFFULL           /* bits 0..15: slot_idx + 1 (1..65535) */
#define SL_HANDLE_GEN_SHIFT    16u
#define SL_HANDLE_GEN_MASK     SL_REG_GEN_MASK     /* bits 16..46: exact same 31-bit gen */

typedef struct sl_sched_reg_slot {
    _Alignas(64) _Atomic(void*) sched;
    _Atomic uint64_t state;
} sl_sched_reg_slot_t;

typedef struct sl_sched_reg_block {
    sl_sched_reg_slot_t slots[SL_SCHED_REG_BLOCK_CAP];
} sl_sched_reg_block_t;

_Static_assert(_Alignof(sl_sched_reg_block_t) == 64, "registry block requires 64-byte alignment");
_Static_assert((SL_REG_MAX_BLOCKS * SL_SCHED_REG_BLOCK_CAP) >= SL_REG_MAX_SLOTS,
               "registry block array covers all handle indices");

static sl_sched_reg_block_t g_sl_sched_reg_head;
static _Atomic(sl_sched_reg_block_t*) g_sl_sched_reg_blocks[SL_REG_MAX_BLOCKS] = {
    &g_sl_sched_reg_head,
};
static _Atomic size_t g_sl_sched_reg_count;
static _Atomic uint32_t g_sl_sched_reg_lock;

static void sl_reg_lock(void) {
    while (atomic_exchange_explicit(&g_sl_sched_reg_lock, 1u, memory_order_acquire) != 0u) {
        keel_wait_spin_yield();
    }
}

static void sl_reg_unlock(void) {
    atomic_store_explicit(&g_sl_sched_reg_lock, 0u, memory_order_release);
}

static sl_sched_reg_block_t* sl_reg_alloc_block(void) {
    const size_t align = _Alignof(sl_sched_reg_block_t);
    const size_t size = sizeof(sl_sched_reg_block_t);
    void* mem = NULL;
#if defined(_WIN32)
    mem = _aligned_malloc(size, align);
#else
    if (posix_memalign(&mem, align, size) != 0) mem = NULL;
#endif
    if (mem) memset(mem, 0, size);
    return (sl_sched_reg_block_t*)mem;
}

static sl_sched_reg_slot_t* sl_reg_lookup_handle(uintptr_t handle, uint64_t* out_gen) {
    if (handle == 0u) return NULL;
    uint64_t raw = (uint64_t)handle;
    uint64_t idx1 = raw & SL_HANDLE_IDX_MASK;
    uint64_t gen = raw >> SL_HANDLE_GEN_SHIFT;
    if (idx1 == 0u || gen == 0u || (gen & ~SL_HANDLE_GEN_MASK) != 0u) return NULL;
    size_t idx = (size_t)(idx1 - 1u);
    size_t count = atomic_load_explicit(&g_sl_sched_reg_count, memory_order_acquire);
    if (idx >= count) return NULL;
    sl_sched_reg_block_t* block = atomic_load_explicit(
        &g_sl_sched_reg_blocks[idx / SL_SCHED_REG_BLOCK_CAP], memory_order_acquire);
    if (!block) return NULL;
    *out_gen = gen;
    return &block->slots[idx % SL_SCHED_REG_BLOCK_CAP];
}

#ifndef KOVA_SL_SCHED_REG_MAX_GEN
#define KOVA_SL_SCHED_REG_MAX_GEN SL_REG_GEN_MASK
#endif

static sl_sched_platform_t* sl_sched_platform_from_view(void* view) {
    const size_t offset = (KOVA_S_SCHED_BYTES + _Alignof(sl_sched_platform_t) - 1) &
                          ~(size_t)(_Alignof(sl_sched_platform_t) - 1);
    return (sl_sched_platform_t*)((char*)view + offset);
}

uintptr_t kova_sl_sched_handle(void* view) {
    if (!view) return 0u;
    return atomic_load_explicit(&sl_sched_platform_from_view(view)->handle, memory_order_acquire);
}

uintptr_t kova_sl_sched_reg_publish(void* sched) {
    if (!sched) return 0u;
    sl_reg_lock();
    size_t count = atomic_load_explicit(&g_sl_sched_reg_count, memory_order_relaxed);
    for (size_t idx = 0; idx < SL_REG_MAX_SLOTS; ++idx) {
        size_t blk_idx = idx / SL_SCHED_REG_BLOCK_CAP;
        size_t slot_idx = idx % SL_SCHED_REG_BLOCK_CAP;
        sl_sched_reg_block_t* block = atomic_load_explicit(
            &g_sl_sched_reg_blocks[blk_idx], memory_order_relaxed);
        if (!block) {
            block = sl_reg_alloc_block();
            if (!block) {
                sl_reg_unlock();
                return 0u;
            }
            atomic_store_explicit(&g_sl_sched_reg_blocks[blk_idx], block, memory_order_release);
        }
        sl_sched_reg_slot_t* slot = &block->slots[slot_idx];
        uint64_t cur = atomic_load_explicit(&slot->state, memory_order_acquire);
        uint64_t cur_gen = cur >> SL_REG_GEN_SHIFT;
        if (atomic_load_explicit(&slot->sched, memory_order_relaxed) == NULL &&
            (cur & (SL_REG_OPEN_BIT | SL_REG_REF_MASK)) == 0ULL &&
            cur_gen < KOVA_SL_SCHED_REG_MAX_GEN) {
            uint64_t next_gen = cur_gen + 1ULL;
            uintptr_t handle = (uintptr_t)((next_gen << SL_HANDLE_GEN_SHIFT) |
                                           (uint64_t)(idx + 1u));
            atomic_store_explicit(&sl_sched_platform_from_view(sched)->handle, handle,
                                  memory_order_release);
            atomic_store_explicit(&slot->sched, sched, memory_order_release);
            atomic_store_explicit(&slot->state,
                                  (next_gen << SL_REG_GEN_SHIFT) | SL_REG_OPEN_BIT,
                                  memory_order_release);
            if (idx + 1u > count) {
                atomic_store_explicit(&g_sl_sched_reg_count, idx + 1u, memory_order_release);
            }
            sl_reg_unlock();
            return handle;
        }
    }
    sl_reg_unlock();
    return 0u;
}

void kova_sl_sched_reg_test_set_slot_gen(uintptr_t handle, uint64_t gen) {
    uint64_t cur_gen = 0;
    sl_sched_reg_slot_t* slot = sl_reg_lookup_handle(handle, &cur_gen);
    if (!slot || gen == 0ULL || gen > KOVA_SL_SCHED_REG_MAX_GEN) return;
    sl_reg_lock();
    uint64_t cur = atomic_load_explicit(&slot->state, memory_order_relaxed);
    if ((cur >> SL_REG_GEN_SHIFT) == cur_gen) {
        uint64_t keep = cur & (SL_REG_OPEN_BIT | SL_REG_REF_MASK);
        void* sched = atomic_load_explicit(&slot->sched, memory_order_relaxed);
        if (sched) {
            uintptr_t new_handle = (uintptr_t)((gen << SL_HANDLE_GEN_SHIFT) |
                                               ((uint64_t)handle & SL_HANDLE_IDX_MASK));
            atomic_store_explicit(&sl_sched_platform_from_view(sched)->handle, new_handle,
                                  memory_order_release);
        }
        atomic_store_explicit(&slot->state, (gen << SL_REG_GEN_SHIFT) | keep,
                              memory_order_release);
    }
    sl_reg_unlock();
}

void* kova_sl_sched_reg_acquire(uintptr_t handle, void** out_sched) {
    if (out_sched) *out_sched = NULL;
    uint64_t gen = 0;
    sl_sched_reg_slot_t* slot = sl_reg_lookup_handle(handle, &gen);
    if (!slot) return NULL;
    uint64_t cur = atomic_load_explicit(&slot->state, memory_order_acquire);
    for (;;) {
        if ((cur >> SL_REG_GEN_SHIFT) != gen) return NULL;
        if ((cur & SL_REG_OPEN_BIT) == 0ULL) return NULL;
        if ((cur & SL_REG_REF_MASK) >= SL_REG_REF_MASK) return NULL;
        uint64_t next = cur + 1ULL;
        if (atomic_compare_exchange_weak_explicit(&slot->state, &cur, next,
                                                  memory_order_acq_rel,
                                                  memory_order_acquire)) {
            void* sched = atomic_load_explicit(&slot->sched, memory_order_acquire);
            if (!sched) {
                atomic_fetch_sub_explicit(&slot->state, 1ULL, memory_order_release);
                return NULL;
            }
            if (out_sched) *out_sched = sched;
            return slot;
        }
    }
}

void kova_sl_sched_reg_release(void* raw_slot) {
    if (!raw_slot) return;
    sl_sched_reg_slot_t* slot = (sl_sched_reg_slot_t*)raw_slot;
    atomic_fetch_sub_explicit(&slot->state, 1ULL, memory_order_release);
}

bool kova_sl_sched_reg_close(void* raw_slot) {
    if (!raw_slot) return false;
    sl_sched_reg_slot_t* slot = (sl_sched_reg_slot_t*)raw_slot;
    uint64_t prev = atomic_fetch_and_explicit(&slot->state, ~SL_REG_OPEN_BIT,
                                              memory_order_acq_rel);
    return (prev & SL_REG_OPEN_BIT) != 0ULL;
}

void kova_sl_sched_reg_finish(void* raw_slot) {
    if (!raw_slot) return;
    sl_sched_reg_slot_t* slot = (sl_sched_reg_slot_t*)raw_slot;
    while ((atomic_load_explicit(&slot->state, memory_order_acquire) & SL_REG_REF_MASK) != 0ULL) {
        keel_wait_spin_yield();
    }
    sl_reg_lock();
    atomic_store_explicit(&slot->sched, NULL, memory_order_release);
    sl_reg_unlock();
}

void* kova_sl_sched_raw_ptr(uintptr_t handle) {
    uint64_t gen = 0;
    sl_sched_reg_slot_t* slot = sl_reg_lookup_handle(handle, &gen);
    if (!slot) return NULL;
    if ((atomic_load_explicit(&slot->state, memory_order_acquire) >> SL_REG_GEN_SHIFT) != gen) {
        return NULL;
    }
    return atomic_load_explicit(&slot->sched, memory_order_acquire);
}

void* kova_sl_sched_alloc(size_t bytes, size_t workers) {
    const size_t offset = (bytes + _Alignof(sl_sched_platform_t) - 1) &
                          ~(size_t)(_Alignof(sl_sched_platform_t) - 1);
    (void)workers;
    sl_sched_view_t* view = calloc(1, offset + sizeof(sl_sched_platform_t));
    if (!view) return NULL;
    sl_sched_platform_t* platform = (void*)((char*)view + offset);
    if (!keel_os_mutex_init(&platform->gate)) {
        free(view);
        return NULL;
    }
    atomic_init(&platform->park.epoch, 0);
    atomic_init(&platform->park.sleepers, 0);
    atomic_init(&platform->handle, 0u);
    *view = (sl_sched_view_t){&platform->gate, &platform->park, &platform->timers, NULL};
    return view;
}

#define TASK_PLATFORM_OFFSET(n) (((n) + KEEL_TASK_ENVELOPE_BYTES - 1) & ~(size_t)(KEEL_TASK_ENVELOPE_BYTES - 1))
#define TASK_ALLOCATION(n) (TASK_PLATFORM_OFFSET(n) + sizeof(sl_task_platform_t))
_Static_assert(TASK_ALLOCATION(KOVA_T_BYTES) == TASK_ALLOCATION(232), "preserve task allocation size");

void* kova_sl_task_alloc(size_t bytes) {
    const size_t offset = TASK_PLATFORM_OFFSET(bytes);
    const size_t allocation = TASK_ALLOCATION(bytes);
    sl_task_view_t* view = keel_task_aligned_alloc(allocation);
    if (!view) return NULL;
    memset(view, 0, allocation);
    atomic_init(&((keel_sl_task_layout_t*)view)->mail_next, 0);
    sl_task_platform_t* platform = (void*)((char*)view + offset);
    keel_task_ctx_t* ctx = &platform->ctx;
    ctx->sched_task_view = view;
    const keel_context_frame_t* parent = keel_current_frame();
    if (parent) ctx->ctx_frame = *parent;
    /* A spawned task may outlive the spawning frame's scoped arena or ledger. */
    ctx->ctx_frame.mem_mgr = NULL;
    ctx->ctx_frame.mem_ledger = 0;
    ctx->ctx_frame.shared_write_lock_depth = 0;
    ctx->ctx_frame_ptr = &ctx->ctx_frame;
    ctx->shield_cancel.shielded = true;
    atomic_init(&ctx->canceled, 0);
    ctx->envelope = keel_task_envelope_inherit(keel_obs_task_envelope_current());
    ctx->task_local = keel_task_local_retain(*keel_task_local_current());
    /* Only heap-owned lineage may outlive the spawning frame. */
    ctx->ctx_frame.deadline_ns = 0;
    platform->inherited_cancel = kova_task_inherit_cancel(keel_task_ambient_cancel());
    ctx->ctx_frame.cancel_state = (struct keel_cancel_state*)platform->inherited_cancel;
    platform->wake_target.task = view;
    atomic_init(&platform->wake_target.claimed, 0);
    atomic_init(&platform->wake_target.gen, 0);
    atomic_init(&platform->wait_reg_gen, 0);
    keel_async_slab_init(&ctx->arena, KEEL_ASYNC_FRAME_LIMIT);
    view->platform = platform;
    view->slab = &ctx->arena;
    view->envelope = &ctx->envelope;
    view->causal = &ctx->causal;
    view->task_local = &ctx->task_local;
    view->wait = &ctx->wait_op;
    view->node = &ctx->wait_node;
    return view;
}

void kova_sl_task_release(sl_task_view_t* view) {
    sl_task_platform_t* platform = view->platform;
    keel_task_ctx_t* ctx = &platform->ctx;
    if (ctx->draining_frames || ctx->cleanup_depth)
        keel_rt_fatal_trap("task retired with active deferred cleanup");
    if (ctx->park_cancel_fn) {
        void (*cancel_fn)(void*) = ctx->park_cancel_fn;
        void* cancel_arg = ctx->park_cancel_arg;
        ctx->park_cancel_fn = NULL;
        ctx->park_cancel_arg = NULL;
        cancel_fn(cancel_arg);
    }
    keel_trap_info_clear(&ctx->isolation);
    keel_async_slab_destroy(&ctx->arena);
    free(ctx->scopes);
    ctx->scopes = NULL;
    keel_task_envelope_release(&ctx->envelope);
    keel_task_local_release(ctx->task_local);
    ctx->task_local = NULL;
    keel_cancel_owner_release(platform->inherited_cancel);
    platform->inherited_cancel = NULL;
    keel_task_causal_clear_admissions(&ctx->causal);
}

void kova_sl_task_free(sl_task_view_t* view) {
    kova_sl_task_release(view);
    keel_task_aligned_free(view);
}

/* Bind TaskLocalCtx into the carrier's TLS slot for the duration of one step
 * (including cooperative destruction) and restore before parking or exit. */
static _Atomic uint64_t sl_starts, thread_starts, sl_steals, ready_hits, budget_yields, stalls;

void kova_record_carrier_stall(void) {
    atomic_fetch_add_explicit(&stalls, 1, memory_order_relaxed);
}

/* Only a continuation boundary can suspend. A ready operation can debit
 * the current poll, but it must finish writing its result first. */
bool kova_sl_poll_due(keel_task_ctx_t* ctx) {
    keel_sl_task_layout_t* task = ctx->sched_task_view;
    if (!task) return false;
    if (task->run.budget) {
        --task->run.budget;
        return false;
    }
    atomic_fetch_add_explicit(&budget_yields, 1, memory_order_relaxed);
    return true;
}

void kova_sl_record_ready(void) {
    keel_task_ctx_t* ctx = keel_sl_current_ctx();
    keel_sl_task_layout_t* task = ctx ? ctx->sched_task_view : NULL;
    if (task && task->run.budget) --task->run.budget;
    atomic_fetch_add_explicit(&ready_hits, 1, memory_order_relaxed);
}

void* kova_sl_channel_storage(void* op, void* node, size_t bytes) {
    keel_task_ctx_t* ctx = keel_sl_current_ctx();
    if (!ctx || op != &ctx->wait_op || node != &ctx->wait_node || ctx->single_wait.owner ||
        bytes > sizeof(ctx->single_wait.state)) return NULL;
    return ctx->single_wait.state;
}

void kova_record_sl_steal(void) {
    atomic_fetch_add_explicit(&sl_steals, 1, memory_order_relaxed);
}

void kova_record_task_thread(void) {
    atomic_fetch_add_explicit(&thread_starts, 1, memory_order_relaxed);
}

keel_execution_stats_t keel_execution_stats(void) {
    return (keel_execution_stats_t){
        atomic_load_explicit(&sl_starts, memory_order_relaxed),
        atomic_load_explicit(&thread_starts, memory_order_relaxed),
        atomic_load_explicit(&sl_steals, memory_order_relaxed),
        atomic_load_explicit(&ready_hits, memory_order_relaxed),
        atomic_load_explicit(&budget_yields, memory_order_relaxed),
        atomic_load_explicit(&stalls, memory_order_relaxed)
    };
}

void kova_sl_bind_ctx(sl_task_view_t* view) {
    ((keel_sl_task_layout_t*)view)->run.budget = 128;
    sl_task_platform_t* platform = view->platform;
    keel_task_ctx_t* ctx = &platform->ctx;
    platform->bound_carrier = keel_task_current_exec();
    ctx->saved_ctx = keel_sl_swap_ctx(ctx);
    platform->saved_envelope = keel_task_envelope_swap(&ctx->envelope);
    if (ctx->cleanup_depth) mask_cleanup_ctx(ctx);
}

void kova_sl_unbind_ctx(sl_task_view_t* view) {
    sl_task_platform_t* platform = view->platform;
    keel_task_ctx_t* ctx = &platform->ctx;
    if (ctx->cleanup_depth) {
        ctx->ctx_frame.cancel_state = platform->saved_cancel;
    }
    keel_task_envelope_swap(platform->saved_envelope);
    platform->saved_envelope = NULL;
    keel_sl_swap_ctx(ctx->saved_ctx);
    ctx->saved_ctx = NULL;
    platform->bound_carrier = NULL;
}

/* Legacy aliases retained while stackless.kova transitions cleanly. */
void kova_sl_bind_cancel(sl_task_view_t* view) { kova_sl_bind_ctx(view); }
void kova_sl_unbind_cancel(sl_task_view_t* view) { kova_sl_unbind_ctx(view); }

void kova_sl_task_set_m23(sl_task_view_t* view, keel_sl_init_fn_t init_fn, void* arg, void* out) {
    if (!view) return;
    keel_task_ctx_t* ctx = &view->platform->ctx;
    ctx->is_m23_frame = 1;
    ctx->m23_started = 0;
    ctx->init_fn = init_fn;
    ctx->init_arg = arg;
    ctx->init_out = out;
}

bool kova_sl_task_is_m23(sl_task_view_t* view) {
    return view && view->platform->ctx.is_m23_frame != 0;
}

int32_t kova_sl_task_step_m23(sl_task_view_t* view) {
    keel_task_ctx_t* ctx = &view->platform->ctx;
    if (!ctx->m23_started) {
        ctx->m23_started = 1;
        if (ctx->init_fn) {
            keel_coro_frame_hdr_t* root = ctx->init_fn(ctx, ctx->init_arg, ctx->init_out);
            if (root) {
                ctx->active_frame = root;
                ctx->frame_head = &root->async_hdr;
            }
        }
    }
    return keel_sl_trampoline_run(ctx);
}

extern bool kova_sl_scope_child_abort_unstarted(keel_sl_init_fn_t init_fn, void* raw_desc);

int32_t kova_sl_task_cancel_m23(sl_task_view_t* view) {
    if (!view) return KEEL_POLL_READY;
    keel_task_ctx_t* ctx = &view->platform->ctx;
    if (ctx->park_cancel_fn) {
        void (*cancel_fn)(void*) = ctx->park_cancel_fn;
        void* cancel_arg = ctx->park_cancel_arg;
        ctx->park_cancel_fn = NULL;
        ctx->park_cancel_arg = NULL;
        cancel_fn(cancel_arg);
    }
    if (!ctx->is_m23_frame) return KEEL_POLL_READY;
    if (!ctx->m23_started) {
        ctx->m23_started = 1;
        keel_sl_init_fn_t init_fn = ctx->init_fn;
        void* init_arg = ctx->init_arg;
        ctx->init_fn = NULL;
        ctx->init_arg = NULL;
        (void)kova_sl_scope_child_abort_unstarted(init_fn, init_arg);
    }
    const int32_t status = keel_sl_trampoline_cancel(ctx);
    if (status == KEEL_POLL_PENDING &&
        ctx->park_kind == KEEL_SL_PARK_NONE) {
        ctx->park_kind = KEEL_SL_PARK_YIELD;
    }
    return status;
}

uint32_t kova_sl_task_park_kind(sl_task_view_t* view) {
    return view ? view->platform->ctx.park_kind : KEEL_SL_PARK_NONE;
}

uint64_t kova_sl_task_park_deadline(sl_task_view_t* view) {
    return view ? view->platform->ctx.park_deadline_ns : 0;
}

void kova_sl_task_clear_park(sl_task_view_t* view) {
    if (!view) return;
    view->platform->ctx.park_kind = KEEL_SL_PARK_NONE;
    view->platform->ctx.park_deadline_ns = 0;
}

const keel_async_frame_hdr_t* kova_sl_task_frame_head(sl_task_view_t* view) {
    return view ? view->platform->ctx.frame_head : NULL;
}

void kova_sl_task_set_pin_tls(sl_task_view_t* view, uintptr_t tls_addr) {
    if (!view) return;
    keel_task_ctx_t* ctx = &view->platform->ctx;
    ctx->pin_worker_tls = tls_addr;
    if (ctx->active_frame) ctx->active_frame->flags |= KEEL_CORO_HDR_PINNED;
}

extern void kova_sl_wait_wake(void* task, int32_t status);
extern int32_t kova_sl_wait_wake_gen(void* task, int32_t status, uint32_t expected_gen);

static uint32_t sl_next_nonzero_gen(_Atomic uint32_t* slot) {
    uint32_t cur = atomic_load_explicit(slot, memory_order_relaxed);
    for (;;) {
        uint32_t next = cur + 1u;
        if (next == 0u) next = 1u;
        if (atomic_compare_exchange_weak_explicit(slot, &cur, next,
                                                  memory_order_acq_rel,
                                                  memory_order_relaxed)) {
            return next;
        }
    }
}

uint32_t kova_sl_task_begin_wait_gen(keel_task_ctx_t* ctx) {
    if (!ctx || !ctx->sched_task_view) return 0u;
    sl_task_view_t* view = (sl_task_view_t*)ctx->sched_task_view;
    return sl_next_nonzero_gen(&view->platform->wait_reg_gen);
}

uint32_t kova_sl_task_begin_wait_gen_task(sl_task_view_t* view) {
    if (!view || !view->platform) return 0u;
    return sl_next_nonzero_gen(&view->platform->wait_reg_gen);
}

void kova_sl_task_invalidate_wait_gen(keel_task_ctx_t* ctx, uint32_t expected_gen) {
    if (!ctx || !ctx->sched_task_view || expected_gen == 0u) return;
    sl_task_view_t* view = (sl_task_view_t*)ctx->sched_task_view;
    uint32_t next = expected_gen + 1u;
    if (next == 0u) next = 1u;
    (void)atomic_compare_exchange_strong_explicit(&view->platform->wait_reg_gen,
                                                  &expected_gen, next,
                                                  memory_order_acq_rel,
                                                  memory_order_relaxed);
}

uint32_t kova_sl_task_wait_gen(sl_task_view_t* view) {
    return view && view->platform
        ? atomic_load_explicit(&view->platform->wait_reg_gen, memory_order_acquire)
        : 0u;
}

void* kova_sl_ctx_sched_task(keel_task_ctx_t* ctx) {
    return ctx ? ctx->sched_task_view : NULL;
}

static void sl_wait_retain(keel_wake_target_t* target) {
    sl_wait_target_t* wake = (void*)target;
    atomic_fetch_add_explicit(&wake->claimed, 1, memory_order_relaxed);
}

static void sl_wait_release(keel_wake_target_t* target) {
    sl_wait_target_t* wake = (void*)target;
    atomic_fetch_sub_explicit(&wake->claimed, 1, memory_order_release);
}

static void sl_wait_wake(keel_wake_target_t* target) {
    sl_wait_target_t* wake = (void*)target;
    sl_task_view_t* view = wake->task;
    uint32_t gen = atomic_load_explicit(&wake->gen, memory_order_acquire);
    keel_wait_gate_lock(&view->wait->gate);
    keel_wait_outcome_t outcome = keel_wait_op_outcome(view->wait);
    keel_wait_gate_unlock(&view->wait->gate);
    (void)kova_sl_wait_wake_gen(view, outcome, gen);
}

static const keel_wake_ops_t g_sl_wait_ops = {sl_wait_retain, sl_wait_release, sl_wait_wake};

static void sync_wait_retain(keel_wake_target_t* target) {
    keel_sl_sync_wait_t* sw = (keel_sl_sync_wait_t*)(void*)target;
    atomic_fetch_add_explicit(&sw->refs, 1, memory_order_relaxed);
}

static void sync_wait_release(keel_wake_target_t* target) {
    keel_sl_sync_wait_t* sw = (keel_sl_sync_wait_t*)(void*)target;
    if (atomic_fetch_sub_explicit(&sw->refs, 1, memory_order_acq_rel) == 1) {
        keel_os_cond_destroy(&sw->cond);
        keel_os_mutex_destroy(&sw->gate);
        free(sw);
    }
}

static void sync_wait_wake(keel_wake_target_t* target) {
    keel_sl_sync_wait_t* sw = (keel_sl_sync_wait_t*)(void*)target;
    keel_os_mutex_lock(&sw->gate);
    sw->notified = true;
    if (sw->carrier.target) keel_waker_wake(sw->carrier);
    else keel_os_cond_signal(&sw->cond);
    keel_os_mutex_unlock(&sw->gate);
}

static const keel_wake_ops_t g_sync_wait_ops = {sync_wait_retain, sync_wait_release, sync_wait_wake};

keel_carrier_waker_t kova_sl_ctx_waker(keel_task_ctx_t* ctx) {
    if (!ctx) return (keel_carrier_waker_t){NULL, NULL};
    if (ctx->sched_task_view) {
        sl_task_view_t* view = (sl_task_view_t*)ctx->sched_task_view;
        uint32_t gen = kova_sl_task_begin_wait_gen(ctx);
        atomic_store_explicit(&view->platform->wake_target.gen, gen, memory_order_release);
        return (keel_carrier_waker_t){(keel_wake_target_t*)&view->platform->wake_target, &g_sl_wait_ops};
    }
    if (ctx->sync_wait) {
        return (keel_carrier_waker_t){(keel_wake_target_t*)ctx->sync_wait, &g_sync_wait_ops};
    }
    return (keel_carrier_waker_t){NULL, NULL};
}

void kova_sl_wait_drain(sl_task_view_t* view) {
    if (!view || !view->platform) return;
    /* The channel waiter is already unregistered. A claimed wake can still
     * hold the task and take the scheduler gate until delivery finishes. */
    while (atomic_load_explicit(&view->platform->wake_target.claimed, memory_order_acquire) != 0)
        keel_wait_spin_yield();
}

void kova_sl_ctx_wait_drain(keel_task_ctx_t* ctx) {
    /* Only scheduled tasks use sl_wait_target_t.claimed; sync block_on contexts
     * have sched_task_view == NULL and keep their refcounted sync_wait path. */
    if (!ctx || !ctx->sched_task_view) return;
    kova_sl_wait_drain((sl_task_view_t*)ctx->sched_task_view);
}

void kova_sl_ctx_wait_reset(keel_task_ctx_t* ctx) {
    if (!ctx) return;
    kova_sl_ctx_wait_drain(ctx);
    keel_wait_op_reset(&ctx->wait_op);
    ctx->wait_op.waker = kova_sl_ctx_waker(ctx);
    ctx->wait_node = (keel_carrier_wait_node_t){0};
}

void kova_sl_wait_reset(sl_task_view_t* view) {
    kova_sl_ctx_wait_reset(&view->platform->ctx);
}

_Static_assert(sizeof(keel_heartbeat_snapshot_t) == 40, "Kova heartbeat storage");

void kova_sl_heartbeat_enter(uint64_t now, const keel_async_frame_hdr_t* frame,
                             keel_heartbeat_snapshot_t* previous) {
    sl_task_view_t* view = keel_sl_current_ctx()->sched_task_view;
    if (!view->platform->started) {
        view->platform->started = true;
        atomic_fetch_add_explicit(&sl_starts, 1, memory_order_relaxed);
    }
    uint32_t sites[4] = {0};
    keel_sl_heartbeat_flatten_sites(frame, sites);
    *previous = keel_heartbeat_enter(now, sites[0], sites);
    keel_carrier_hb128_record_task_polled(keel_carrier_hb128_current());
}

void kova_sl_heartbeat_leave(const keel_heartbeat_snapshot_t* previous) {
    keel_heartbeat_leave(*previous);
}

void kova_sl_perf_suspend(void) { keel_perf_count(KEEL_PERF_stackless_suspends, 1); }
void kova_sl_perf_fallback(void) { keel_perf_count(KEEL_PERF_stackless_fallbacks, 1); }

/* Keep the target C structure-return convention at the exported boundary. */
extern void kova_sl_read_stats(keel_sl_sched_t*, keel_sl_stats_t*, bool global);

keel_sl_stats_t keel_sl_sched_stats(keel_sl_sched_t* sched) {
    keel_sl_stats_t stats;
    kova_sl_read_stats(sched, &stats, false);
    return stats;
}

keel_sl_stats_t keel_sl_global_stats(void) {
    keel_sl_stats_t stats;
    kova_sl_read_stats(NULL, &stats, true);
    return stats;
}

typedef struct {
    int64_t entry;
    int64_t arg;
} kova_dispatch_call_t;

extern void kova_fn_keel_vthread_entry(int64_t entry, int64_t arg);

#if defined(__APPLE__)
#define KOVA_WEAK_VTHREAD_SL_INIT_ASM "_kova_fn_keel_vthread_entry$sl_init"
#elif !defined(_MSC_VER)
#define KOVA_WEAK_VTHREAD_SL_INIT_ASM "kova_fn_keel_vthread_entry$sl_init"
#endif

#if !defined(_MSC_VER)
__attribute__((weak, noinline))
keel_coro_frame_hdr_t* kova_vthread_entry_sl_init_fallback(
    keel_task_ctx_t* ctx, int64_t entry, int64_t arg, void* out)
    __asm__(KOVA_WEAK_VTHREAD_SL_INIT_ASM);
keel_coro_frame_hdr_t* kova_vthread_entry_sl_init_fallback(
    keel_task_ctx_t* ctx, int64_t entry, int64_t arg, void* out) {
    (void)ctx;
    (void)out;
    kova_fn_keel_vthread_entry(entry, arg);
    return NULL;
}
#endif

static keel_coro_frame_hdr_t* kova_vthread_dispatch_sl_init(
    keel_task_ctx_t* ctx, void* arg, void* out) {
    kova_dispatch_call_t* call = (kova_dispatch_call_t*)arg;
    int64_t entry = call->entry;
    int64_t carg = call->arg;
    free(call);
#if !defined(_MSC_VER)
    return kova_vthread_entry_sl_init_fallback(ctx, entry, carg, out);
#else
    (void)ctx;
    (void)out;
    kova_fn_keel_vthread_entry(entry, carg);
    return NULL;
#endif
}

uintptr_t kova_vthread_dispatch_sl_init_addr(void) {
    return (uintptr_t)&kova_vthread_dispatch_sl_init;
}

typedef struct {
    void (*fn)(void*);
    void* arg;
} kova_sync_task_call_t;

static keel_coro_frame_hdr_t* kova_sl_sync_entry_init(
    keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)ctx;
    (void)out;
    kova_sync_task_call_t* call = (kova_sync_task_call_t*)raw_arg;
    void (*fn)(void*) = call->fn;
    void* arg = call->arg;
    free(call);
    if (fn) fn(arg);
    return NULL;
}

uintptr_t kova_sl_sync_entry_init_addr(void) {
    return (uintptr_t)&kova_sl_sync_entry_init;
}

/* Relocated from deleted rt_coro_pal.c: shared sync & vthread PAL helpers. */
_Static_assert(sizeof(keel_comutex_t) == sizeof(bool) && sizeof(keel_semaphore_t) == 32 &&
               sizeof(keel_completion_t) == 32, "Kova sync handle layouts");

void* kova_sync_share_storage(void) {
    static struct { _Atomic uint64_t gate; void* first; int64_t sequence; } shares;
    return &shares;
}

size_t kova_sync_malloc_alignment(void) { return KOVA_MALLOC_ALIGNMENT; }

/* Native mutex storage (CPU pool gate and stackless admission gate) follows
 * the Kova manager in the same allocation. Preserves offsets 0, 24, 49 and
 * writes the per-manager stackless admission gate pointer at offset 104. */
void* kova_vthread_alloc(size_t bytes) {
    if (bytes < sizeof(sl_manager_view_t)) return NULL;
    const size_t alignment = _Alignof(keel_os_mutex_t);
    const size_t offset = (bytes + alignment - 1) & ~(alignment - 1);
    char* manager = calloc(1, offset + 2 * sizeof(keel_os_mutex_t));
    if (!manager) return NULL;
    keel_os_mutex_t* gates = (void*)(manager + offset);
    if (!keel_os_mutex_init(&gates[0])) {
        free(manager);
        return NULL;
    }
    if (!keel_os_mutex_init(&gates[1])) {
        keel_os_mutex_destroy(&gates[0]);
        free(manager);
        return NULL;
    }
    sl_manager_view_t* view = (void*)manager;
    view->cpu_gate = &gates[0];
    view->sl_gate = &gates[1];
    atomic_init(&view->stackless, 0);
    atomic_init(&view->shutdown, false);
    return manager;
}

void* kova_vthread_stackless_gate(void) {
    static _Atomic uint32_t gate;
    return &gate;
}

void* kova_vthread_registry(void) {
    static struct { int64_t last; uintptr_t bucket[64]; } registry;
    return &registry;
}

void kova_vthread_stackful_stats(void* sched, bool isolated, keel_task_stats_t* out) {
    *out = isolated ? keel_ws_sched_stats(sched) : keel_local_sched_stats(sched);
}

extern void kova_legacy_task_mgr_stats(const keel_task_mgr_t*, keel_task_stats_t*);

keel_task_stats_t keel_task_mgr_stats(const keel_task_mgr_t* manager) {
    keel_task_stats_t stats;
    kova_legacy_task_mgr_stats(manager, &stats);
    return stats;
}

/* Link-time fallback for kova_fn_keel_vthread_entry when app does not define one. */
extern void keel_trap(const char* message);
#if defined(_MSC_VER)
#pragma comment(linker, "/alternatename:kova_fn_keel_vthread_entry=keel_missing_vthread_entry")
#define KEEL_ENTRY_FALLBACK keel_missing_vthread_entry
#else
#define KEEL_ENTRY_FALLBACK kova_fn_keel_vthread_entry
__attribute__((weak, noinline))
#endif
void KEEL_ENTRY_FALLBACK(int64_t entry, int64_t arg) {
    (void)entry;
    (void)arg;
    keel_trap("virtual-thread spawn requires keel_vthread_entry");
}
#undef KEEL_ENTRY_FALLBACK
