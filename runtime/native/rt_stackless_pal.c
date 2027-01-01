#include "carrier_heartbeat.h"
#include "kova/runtime/task_layout_consts.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_keel_abi.h"
#include "kova/runtime/rt_perf_counters.h"
#include "rt_alloc_alignment.h"
#include "rt_execution_facts.h"
#include "rt053_hooks.h"
#include "rt_latency.h"
#include "obs_runtime_hooks.h"

/* Non-fixture executables also link the hook-enabled runtime archive. */
#ifdef KOVA_RT_TEST_HOOKS
void (*kova_sl_test_cancel_interleave)(void* task, bool draining);
#if defined(_MSC_VER)
void rt053_no_hook(rt053_hook_t point, void* task, uint64_t gen) {
    (void)point; (void)task; (void)gen;
}
#pragma comment(linker, "/alternatename:rt053_test_hook=rt053_no_hook")
#else
__attribute__((weak)) void rt053_test_hook(rt053_hook_t point, void* task, uint64_t gen) {
    (void)point; (void)task; (void)gen;
}
#endif
#endif
#include "rt_causal_internal.h"
#include "rt_mem_internal.h"
#include "rt_sched_internal.h"
#include "rt_sched_mail.h"
#include "rt_sched_sysmon.h"
#include "rt_sched_precise.h"
#include "rt_completion.h"
#include "rt_sched_park.h"
#include "rt_sched_sync_internal.h"
#include "rt_stackless_internal.h"
#include "rt_task_local_internal.h"
#include "task_envelope.h"

#include <stdlib.h>
#include <string.h>

extern uint64_t kova_core_os_thread_id(void);
extern struct keel_cancel_owner* kova_task_inherit_cancel(const struct keel_cancel_state* state);

typedef struct sl_task_slab_bucket {
    _Alignas(64) void* local_head;
    size_t local_count;
    uint64_t hits;
    uint64_t misses;
    uint64_t local_frees;
    void* remote_cursor;
    size_t remote_cursor_count; /* records consumed from this detached list */
    _Alignas(64) _Atomic(void*) remote_head;
    _Atomic size_t remote_count;
    _Atomic uint64_t remote_frees;
    uint64_t last_hits, last_misses, trim_after;
} sl_task_slab_bucket_t;

_Static_assert(_Alignof(sl_task_slab_bucket_t) == 64, "slab bucket cacheline alignment");

typedef struct sl_task_slab_ext_mag {
    _Alignas(64) keel_lightlock_t gate;
    void* head;
    size_t count;
    uint64_t hits;
    uint64_t misses;
    uint64_t frees;
    uint64_t refills;
    uint64_t flushes;
} sl_task_slab_ext_mag_t;

_Static_assert(_Alignof(sl_task_slab_ext_mag_t) == 64, "ext mag cacheline alignment");

typedef struct sl_task_slab_pool {
    void* ws_pool;
    uint64_t owner_tid;
    size_t num_buckets;
    size_t num_ext_mags;
    size_t ext_mag_mask;
    size_t allocation_bytes;
    sl_task_slab_bucket_t* buckets;
    sl_task_slab_ext_mag_t* ext_mags;
    keel_lightlock_t spill_gate;
    void* spill_head;
    _Atomic size_t spill_count;
} sl_task_slab_pool_t;

typedef struct {
    _Atomic size_t claimed;
    _Atomic uint32_t gen;
    _Atomic uint32_t wait_reg_gen;
} sl_wait_target_t;

typedef struct sl_tw_sleep_pool sl_tw_sleep_pool_t;
static sl_tw_sleep_pool_t** sl_tw_pools_create(size_t count);
static void sl_tw_pools_destroy(sl_tw_sleep_pool_t** pools, size_t count);

/* Kova owns the record and queues. Keep C-owned storage in the same
 * allocation so that the scheduler needs no additional task allocations. */
#define SL_LIVE_CHUNK_CAP 1024u

typedef struct sl_live_chunk {
    struct sl_live_chunk* next;
    _Atomic(void*) slots[SL_LIVE_CHUNK_CAP];
} sl_live_chunk_t;

typedef struct sl_live_task_shard {
    _Alignas(64) keel_lightlock_t lock;
    sl_live_chunk_t* head;
    sl_live_chunk_t* tail;
    size_t tail_used;
    sl_live_chunk_t* scan_chunk;
    size_t scan_idx;
    _Alignas(64) _Atomic uint32_t enum_active;
} sl_live_task_shard_t;
_Static_assert(_Alignof(sl_live_task_shard_t) == 64, "live task shard alignment");

typedef struct sl_pressure {
    kova_frame_counters_t frames;
    kova_park_stripe_t stripes[64];
} sl_pressure_t;

typedef struct sl_slot_page {
    struct sl_slot_page* next;
    kova_task_slot_t slots[1024];
} sl_slot_page_t;

typedef struct {
    keel_os_mutex_t gate;
    kova_sched_park_t park;
    keel_deadline_queue_t timers;
    _Atomic uintptr_t handle;
    sl_task_slab_pool_t* slab_pool;
    sl_tw_sleep_pool_t** tw_pools;
    size_t tw_pool_count;
    sl_live_task_shard_t* live_shards;
    size_t live_shard_count;
    keel_lightlock_t slot_gate;
    sl_pressure_t* pressure;
    sl_slot_page_t* pages;
    uint32_t page_count;
    kova_task_slot_t* free_slots;
    kova_task_slot_t* reclaim;
} sl_sched_platform_t;

typedef struct {
    keel_os_mutex_t* gate;
    kova_sched_park_t* park;
    keel_deadline_queue_t* timers;
    keel_ws_sched_t* pool;
} sl_sched_view_t;

typedef struct {
    union {
        keel_task_ctx_t ctx;                                                  /*   0..479 payload (bytes 480..511 are trailing alignment pad) */
        struct {
            uint8_t _ctx_bytes[KEEL_TASK_CTX_PAYLOAD_BYTES];                  /*   0..479 */
            _Alignas(KOVA_MALLOC_ALIGNMENT) uint8_t inline_frame[KEEL_TASK_INLINE_FRAME_BYTES]; /* 480..671 (192B) */
            struct keel_cancel_owner* inherited_cancel;                       /* 672..679 */
            struct keel_cancel_state* saved_cancel;                           /* 680..687 */
            keel_task_envelope_64b_t* saved_envelope;                         /* 688..695 */
            keel_exec_rec_t* bound_carrier;                                   /* 696..703 */
            sl_wait_target_t wake_target;                                     /* 704..719 (claimed, gen, wait_reg_gen) */
            _Atomic(void*) tw_sleep_entry;                                    /* 720..727 */
            /* Wave 2/3: 64-bit generation-protected atomic task control word. */
            _Alignas(8) _Atomic uint64_t ctrl;                                /* 728..735 */
            union { /* Live slot and allocator linkage never coexist. */
                void* slab_next;
                kova_task_slot_t* sched_slot;
            };
            _Atomic uint8_t wait_mode;                                        /* 744 */
            uint8_t ever_atomic;                                              /* 745 */
            _Atomic uint8_t force_destroy;                                    /* 746 */
            bool started;                                                     /* 747 */
            int16_t slab_owner_idx;                                           /* 748..749 */
            uint8_t slab_in_cache;                                            /* 750 */
            /* Persistent across slab recycle (cleared only on fresh alloc). */
            uint8_t live_linked;                                              /* 751 */
            _Atomic uint32_t enum_refs;                                       /* 752..755 */
            uint16_t live_shard;                                              /* 756..757 */
            uint16_t live_pad;                                                /* 758..759 */
            _Atomic(void*)* live_slot_ptr;                                    /* 760..767 */
        };
    };
} sl_task_platform_t;
_Static_assert(offsetof(sl_task_platform_t, inline_frame) == KEEL_TASK_CTX_PAYLOAD_BYTES,
               "inline_frame must immediately follow keel_task_ctx_t payload");
_Static_assert(offsetof(sl_task_platform_t, sched_slot) == KEEL_TASK_SLOT_OFFSET, "live slot");
_Static_assert(sizeof(sl_task_platform_t) == KEEL_TASK_PLATFORM_BYTES, "task platform extent");

typedef struct sl_task_view {
    keel_timer_node_t timer;
    sl_task_platform_t* platform;
    union {
        keel_async_slab_t* slab;
        void* cache_token; // After release, through slab pop or eviction.
    };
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
    uint64_t owner;
    int64_t id;
    uintptr_t next;
    _Atomic uint64_t admission;
    _Atomic uint64_t cleanup_failure;
    _Atomic uint64_t offloads;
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
_Static_assert(offsetof(keel_sl_task_layout_t, slab) == offsetof(sl_task_view_t, cache_token),
               "slab/cache_token offset");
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
CHECK_OFFSET(sl_manager_view_t, id, M_ID);
CHECK_OFFSET(sl_manager_view_t, admission, M_ADMISSION);
CHECK_OFFSET(sl_manager_view_t, cleanup_failure, M_CLEANUP_FAILURE);
CHECK_OFFSET(sl_manager_view_t, offloads, M_OFFLOADS);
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

static _Atomic uint64_t g_slab_hits;
static _Atomic uint64_t g_slab_misses;
static _Atomic uint64_t g_slab_local_frees;
static _Atomic uint64_t g_slab_remote_frees;
static _Atomic uint64_t g_slab_spill_pushes;
static _Atomic uint64_t g_slab_spill_pops;
static _Atomic uint64_t g_slab_overflow_frees;
static _Atomic uint64_t g_slab_drain_frees;
enum {
    SL_DIAG_SHARDS = 64u,
    SL_STAT_COUNT  = 5u,
};

typedef struct {
    _Alignas(64) _Atomic uint64_t inline_hits;
    _Atomic uint64_t inline_misses;
    _Atomic uint64_t inline_frees;
} sl_inline_diag_shard_t;
_Static_assert(sizeof(sl_inline_diag_shard_t) == 64, "inline diag shard fits one cache line");

typedef struct {
    _Alignas(64) _Atomic int64_t counters[SL_STAT_COUNT];
} sl_stat_shard_t;
_Static_assert(sizeof(sl_stat_shard_t) == 64, "stat shard fits one cache line");

static sl_inline_diag_shard_t g_inline_diag_shards[SL_DIAG_SHARDS];
static sl_stat_shard_t g_sl_stat_shards[SL_DIAG_SHARDS];
static _Atomic uint32_t g_diag_tls_next;
static KEEL_THREAD_LOCAL uint32_t g_diag_tls_shard = UINT32_MAX;

static inline uint32_t sl_diag_shard_index(void) {
    int64_t widx = keel_vthread_worker_index();
    if (widx >= 0) return (uint32_t)widx & (SL_DIAG_SHARDS - 1u);
    uint32_t s = g_diag_tls_shard;
    if (s == UINT32_MAX) {
        s = atomic_fetch_add_explicit(&g_diag_tls_next, 1u, memory_order_relaxed) &
            (SL_DIAG_SHARDS - 1u);
        g_diag_tls_shard = s;
    }
    return s;
}

static _Atomic uint64_t g_cold_allocs;
static _Atomic uint64_t g_cold_frees;
static _Atomic uint64_t g_wait_frame_allocs;
static _Atomic uint64_t g_wait_frame_frees;

sl_waitop_frame_t* keel_task_ctx_single_wait_ensure(keel_task_ctx_t* ctx) {
    if (!ctx) return NULL;
    if (!ctx->single_wait) {
        sl_waitop_frame_t* frame = calloc(1, sizeof(*frame));
        if (!frame) keel_rt_fatal_trap("out of memory allocating standalone wait frame");
        ctx->single_wait = frame;
        atomic_fetch_add_explicit(&g_wait_frame_allocs, 1u, memory_order_relaxed);
    }
    return ctx->single_wait;
}

void keel_task_ctx_single_wait_free(keel_task_ctx_t* ctx) {
    if (!ctx || !ctx->single_wait) return;
    sl_waitop_frame_t* frame = ctx->single_wait;
    ctx->single_wait = NULL;
    free(frame);
    atomic_fetch_add_explicit(&g_wait_frame_frees, 1u, memory_order_relaxed);
}

void kova_sl_inline_frame_record(bool hit, bool is_free) {
    sl_inline_diag_shard_t* s = &g_inline_diag_shards[sl_diag_shard_index()];
    if (is_free) {
        atomic_fetch_add_explicit(&s->inline_frees, 1u, memory_order_relaxed);
    } else if (hit) {
        atomic_fetch_add_explicit(&s->inline_hits, 1u, memory_order_relaxed);
    } else {
        atomic_fetch_add_explicit(&s->inline_misses, 1u, memory_order_relaxed);
    }
}

static keel_lightlock_t g_cold_cancel_locks[16];

static inline keel_lightlock_t* sl_cold_cancel_lock(const keel_task_ctx_t* ctx) {
    const uintptr_t key = (uintptr_t)ctx;
    return &g_cold_cancel_locks[((key >> 6) ^ (key >> 14)) & 15u];
}

static keel_sl_task_cancel_box_t* sl_cancel_box_retain(keel_sl_task_cancel_box_t* box) {
    if (!box) return NULL;
    atomic_fetch_add_explicit(&box->refs, 1u, memory_order_relaxed);
    return box;
}

static void sl_cancel_box_release(keel_sl_task_cancel_box_t* box) {
    if (!box) return;
    if (atomic_fetch_sub_explicit(&box->refs, 1u, memory_order_acq_rel) == 1u) {
        free(box);
    }
}

static void sl_notify_cancel_box(keel_sl_task_cancel_box_t* box) {
    if (!box) return;
    /* Fast path only: box is retained by the caller across keel_cancel_notify_task,
     * which deduplicates under registry.gate. Store notified=1 AFTER propagation
     * completes so any caller observing notified==1 sees the registry bit set. */
    if (atomic_load_explicit(&box->notified, memory_order_acquire) != 0u) return;
    keel_cancel_notify_task(NULL, &box->state);
    atomic_store_explicit(&box->notified, 1u, memory_order_release);
}

keel_cancel_state_t* keel_task_ctx_task_cancel_retain(keel_task_ctx_t* ctx) {
    keel_task_cold_t* cold = keel_task_ctx_cold(ctx);
    if (!cold || !cold->task_cancel_box) return NULL;
    return &sl_cancel_box_retain(cold->task_cancel_box)->state;
}

void keel_task_ctx_task_cancel_release(keel_cancel_state_t* state) {
    if (!state) return;
    sl_cancel_box_release((keel_sl_task_cancel_box_t*)state);
}

static void sl_sync_cold_cancel(keel_task_ctx_t* ctx, keel_task_cold_t* cold,
                                memory_order order) {
    if (atomic_load_explicit(&ctx->canceled, order) != 0u && cold->task_cancel_box &&
        !atomic_load_explicit(&cold->task_cancel_box->notified, memory_order_acquire)) {
        keel_sl_task_cancel_box_t* box = sl_cancel_box_retain(cold->task_cancel_box);
        sl_notify_cancel_box(box);
        sl_cancel_box_release(box);
    }
}

void keel_task_ctx_notify_canceled(keel_task_ctx_t* ctx) {
    if (!ctx) return;
    atomic_exchange_explicit(&ctx->canceled, 1u, memory_order_seq_cst);
    keel_lightlock_t* lock = sl_cold_cancel_lock(ctx);
    keel_lightlock_lock(lock);
    keel_task_cold_t* cold = atomic_load_explicit(&ctx->cold, memory_order_seq_cst);
    keel_sl_task_cancel_box_t* box =
        (cold && cold->task_cancel_box) ? sl_cancel_box_retain(cold->task_cancel_box) : NULL;
    keel_lightlock_unlock(lock);
    if (box) {
        sl_notify_cancel_box(box);
        sl_cancel_box_release(box);
    }
}

keel_task_cold_t* keel_task_ctx_cold(keel_task_ctx_t* ctx) {
    if (!ctx) return NULL;
    keel_task_cold_t* cold = atomic_load_explicit(&ctx->cold, memory_order_acquire);
    if (cold) {
        sl_sync_cold_cancel(ctx, cold, memory_order_acquire);
        return cold;
    }
    keel_task_cold_t* fresh = calloc(1, sizeof(*fresh));
    if (!fresh) keel_rt_fatal_trap("out of memory allocating cold task state");
    keel_sl_task_cancel_box_t* fresh_box = calloc(1, sizeof(*fresh_box));
    if (!fresh_box) keel_rt_fatal_trap("out of memory allocating task cancel state");
    atomic_init(&fresh_box->refs, 1u);
    atomic_init(&fresh_box->notified, 0u);
    fresh->task_cancel_box = fresh_box;
    fresh->shield_cancel.shielded = true;
    fresh->shield_cancel.deadline_ns =
        ctx->cancel_shield_deadline > (uint64_t)INT64_MAX
            ? INT64_MAX
            : (int64_t)ctx->cancel_shield_deadline;
    keel_task_cold_t* expected = NULL;
    if (atomic_compare_exchange_strong_explicit(&ctx->cold, &expected, fresh,
                                                memory_order_seq_cst,
                                                memory_order_acquire)) {
        cold = fresh;
        if (ctx->sched_task_view) {
            ((sl_task_view_t*)ctx->sched_task_view)->causal = &cold->causal;
        }
        atomic_fetch_add_explicit(&g_cold_allocs, 1u, memory_order_relaxed);
    } else {
        free(fresh_box);
        free(fresh);
        cold = expected;
    }
    /* Dekker handshake: observe any cancellation ordered before cold publication. */
    sl_sync_cold_cancel(ctx, cold, memory_order_seq_cst);
    return cold;
}

static void keel_task_ctx_release_cold(keel_task_ctx_t* ctx, bool check_unwinding) {
    if (!ctx) return;
    keel_lightlock_t* lock = sl_cold_cancel_lock(ctx);
    keel_lightlock_lock(lock);
    keel_task_cold_t* cold = atomic_exchange_explicit(&ctx->cold, NULL, memory_order_acq_rel);
    keel_lightlock_unlock(lock);
    if (!cold) return;
    if (!check_unwinding || !keel_trap_unwinding()) {
        keel_trap_info_clear(&cold->isolation);
    }
    keel_task_causal_clear_admissions(&cold->causal);
    while (cold->frame_cleanups) {
        keel_frame_cleanup_mark_t* mark = cold->frame_cleanups;
        cold->frame_cleanups = mark->prev;
        free(mark);
    }
    if (ctx->sched_task_view) {
        ((sl_task_view_t*)ctx->sched_task_view)->causal = NULL;
    }
    keel_sl_task_cancel_box_t* box = cold->task_cancel_box;
    cold->task_cancel_box = NULL;
    free(cold);
    sl_cancel_box_release(box);
    atomic_fetch_add_explicit(&g_cold_frees, 1u, memory_order_relaxed);
}

void keel_task_ctx_record_frame_cleanup(keel_task_ctx_t* ctx, keel_cleanup_node_t* prev_top) {
    if (!ctx || !ctx->active_frame) return;
    keel_task_cold_t* cold = keel_task_ctx_cold(ctx);
    if (!cold) return;
    if (cold->frame_cleanups && cold->frame_cleanups->frame == ctx->active_frame) {
        return;
    }
    keel_frame_cleanup_mark_t* mark = malloc(sizeof(*mark));
    if (!mark) keel_rt_fatal_trap("out of memory recording frame cleanup mark");
    mark->prev = cold->frame_cleanups;
    mark->frame = ctx->active_frame;
    mark->base = prev_top;
    cold->frame_cleanups = mark;
}

void keel_task_ctx_drop_frame_cleanup_mark(keel_task_ctx_t* ctx, void* frame) {
    if (!ctx || !frame) return;
    keel_task_cold_t* cold = keel_task_ctx_cold_ro(ctx);
    if (!cold || !cold->frame_cleanups) return;
    keel_frame_cleanup_mark_t** link = &cold->frame_cleanups;
    while (*link) {
        if ((*link)->frame == (keel_coro_frame_hdr_t*)frame) {
            keel_frame_cleanup_mark_t* mark = *link;
            *link = mark->prev;
            free(mark);
            return;
        }
        link = &(*link)->prev;
    }
}

void keel_task_ctx_unwind_frame_cleanups(keel_task_ctx_t* ctx, void* frame, size_t bytes,
                                         keel_cleanup_reason_t reason, bool only_embedded) {
    if (!ctx || !frame) return;
    const uintptr_t lo = (uintptr_t)frame;
    const uintptr_t hi = (bytes <= UINTPTR_MAX - lo) ? (lo + bytes) : UINTPTR_MAX;
    keel_task_cold_t* cold = keel_task_ctx_cold_ro(ctx);
    keel_cleanup_node_t* base = NULL;
    bool have_mark = false;
    if (cold && cold->frame_cleanups) {
        keel_frame_cleanup_mark_t** link = &cold->frame_cleanups;
        while (*link) {
            if ((*link)->frame == (keel_coro_frame_hdr_t*)frame) {
                keel_frame_cleanup_mark_t* mark = *link;
                *link = mark->prev;
                base = mark->base;
                free(mark);
                have_mark = true;
                break;
            }
            link = &(*link)->prev;
        }
    }
    if (!ctx->cleanup_top) return;

    keel_task_ctx_t* prev_ctx = NULL;
    keel_task_envelope_64b_t* prev_env = NULL;
    bool bound = false;
    const bool need_bind = (keel_sl_current_ctx() != ctx);

    if (!only_embedded && have_mark) {
        bool reachable = (base == NULL);
        for (keel_cleanup_node_t* n = ctx->cleanup_top; n != NULL && !reachable; n = n->prev) {
            if (n == base) reachable = true;
        }
        if (reachable && ctx->cleanup_top != base) {
            if (need_bind && !bound) {
                prev_ctx = keel_sl_swap_ctx(ctx);
                prev_env = keel_task_envelope_swap(&ctx->envelope);
                bound = true;
            }
            keel_cleanup_unwind_to(base, reason);
        }
    }

    /* Always detach+unwind any cleanup nodes physically stored inside [lo, hi)
     * before frame storage can be reclaimed (covers normal free, unreachable
     * mark->base, and shadowed/missing marks alike). */
    if (bytes != 0u && ctx->cleanup_top != NULL) {
        for (;;) {
            keel_cleanup_node_t** link = &ctx->cleanup_top;
            keel_cleanup_node_t* hit = NULL;
            while (*link) {
                uintptr_t addr = (uintptr_t)*link;
                if (addr >= lo && addr < hi) {
                    hit = *link;
                    break;
                }
                link = &(*link)->prev;
            }
            if (!hit) break;
            const keel_cleanup_node_t detached = *hit;
            *link = detached.prev;
            hit->armed = 0;
            if (detached.armed && detached.fn &&
                (detached.kind != KEEL_CLEANUP_KIND_ERRDEFER || reason != KEEL_CLEANUP_NORMAL)) {
                if (need_bind && !bound) {
                    prev_ctx = keel_sl_swap_ctx(ctx);
                    prev_env = keel_task_envelope_swap(&ctx->envelope);
                    bound = true;
                }
                detached.fn(detached.ctx, reason);
            }
        }
    }

    if (bound) {
        keel_task_envelope_swap(prev_env);
        keel_sl_swap_ctx(prev_ctx);
    }
}

void keel_task_ctx_init(keel_task_ctx_t* ctx, size_t frame_limit) {
    if (!ctx) return;
    memset(ctx, 0, sizeof(*ctx));
    const keel_context_frame_t* parent = keel_current_frame();
    if (parent) ctx->ctx_frame = *parent;
    ctx->ctx_frame.shared_write_lock_depth = 0;
    ctx->ctx_frame_ptr = &ctx->ctx_frame;
    keel_cancel_shield_state_t sh = keel_task_shield_state();
    keel_task_ctx_t* parent_sl = keel_sl_current_ctx();
    if (sh.depth > 0) {
        ctx->cancel_shield_depth = sh.depth;
        ctx->cancel_shield_deadline = sh.deadline_ns;
    } else if (parent_sl && parent_sl->cleanup_depth > 0) {
        ctx->cancel_shield_depth = 1;
    }
    atomic_init(&ctx->cold, NULL);
    atomic_init(&ctx->wait_status, 0);
    atomic_init(&ctx->wait_result, 0);
    atomic_init(&ctx->wait_phase, KEEL_SL_WAIT_IDLE);
    atomic_init(&ctx->canceled, 0);
    ctx->envelope = keel_task_envelope_inherit(keel_obs_task_envelope_current());
    ctx->task_local = keel_task_local_retain(*keel_task_local_current());
    keel_async_slab_init(&ctx->arena, frame_limit ? frame_limit : KEEL_ASYNC_FRAME_LIMIT);
}

static void sl_task_unwind_cleanup(keel_task_ctx_t* ctx, keel_cleanup_reason_t reason) {
    if (!ctx || !ctx->cleanup_top) return;
    if (keel_sl_current_ctx() == ctx) {
        keel_cleanup_unwind_to(NULL, reason);
        return;
    }
    keel_task_ctx_t* prev_ctx = keel_sl_swap_ctx(ctx);
    keel_task_envelope_64b_t* prev_env = keel_task_envelope_swap(&ctx->envelope);
    keel_cleanup_unwind_to(NULL, reason);
    keel_task_envelope_swap(prev_env);
    keel_sl_swap_ctx(prev_ctx);
}

void keel_task_ctx_destroy(keel_task_ctx_t* ctx) {
    if (!ctx) return;
    if (keel_task_ctx_has_park_cancel(ctx)) {
        void (*cancel_fn)(void*) = ctx->park_cancel_fn;
        void* cancel_arg = ctx->park_cancel_arg;
        ctx->park_cancel_fn = NULL;
        ctx->park_cancel_arg = NULL;
        cancel_fn(cancel_arg);
    }
    ctx->inline_frame_in_use = 0u;
    keel_async_slab_destroy(&ctx->arena);
    free(ctx->scopes);
    ctx->scopes = NULL;
    keel_task_envelope_release(&ctx->envelope);
    keel_task_local_release(ctx->task_local);
    ctx->task_local = NULL;
    keel_task_ctx_single_wait_free(ctx);
    keel_task_ctx_release_cold(ctx, true);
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

keel_task_causal_slot_t* keel_stackless_causal_slot_peek(void) {
    keel_task_ctx_t* ctx = current_bound_ctx();
    return ctx ? keel_task_ctx_causal_peek(ctx) : NULL;
}

keel_task_causal_slot_t* keel_stackless_causal_slot_ensure(void) {
    keel_task_ctx_t* ctx = current_bound_ctx();
    return ctx ? keel_task_ctx_causal_ensure(ctx) : NULL;
}

static bool stackless_causal_capture_required(const keel_task_ctx_t* ctx) {
    if (keel_obs_causal_capture_active()) return true;
    return ctx->envelope.trace_id_hi != 0u ||
           ctx->envelope.trace_id_lo != 0u ||
           ctx->envelope.span_id != 0u;
}

keel_task_causal_slot_t* keel_stackless_causal_slot(void) {
    keel_task_ctx_t* ctx = current_bound_ctx();
    if (!ctx) return NULL;
    keel_task_causal_slot_t* existing = keel_task_ctx_causal_peek(ctx);
    if (existing) return existing;
    if (!stackless_causal_capture_required(ctx)) return NULL;
    return keel_task_ctx_causal_ensure(ctx);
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
    } else {
        keel_sl_sync_wait_t* sw = atomic_load_explicit(&ctx->sync_wait, memory_order_acquire);
        if (sw) {
            sw->saved_cancel = ctx->ctx_frame.cancel_state;
            ctx->ctx_frame.cancel_state = NULL;
        }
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
        } else {
            keel_sl_sync_wait_t* sw = atomic_load_explicit(&ctx->sync_wait, memory_order_acquire);
            if (sw) {
                ctx->ctx_frame.cancel_state = sw->saved_cancel;
            }
        }
    }
}

void* kova_sl_stat_storage(void) {
    return g_sl_stat_shards[0].counters;
}

void kova_sl_stat_add(size_t index, int64_t delta) {
    if (index >= SL_STAT_COUNT) return;
    sl_stat_shard_t* s = &g_sl_stat_shards[sl_diag_shard_index()];
    atomic_fetch_add_explicit(&s->counters[index], delta, memory_order_relaxed);
}

int64_t kova_sl_stat_sum(size_t index) {
    if (index >= SL_STAT_COUNT) return 0;
    int64_t total = 0;
    for (size_t i = 0; i < SL_DIAG_SHARDS; ++i) {
        total += atomic_load_explicit(&g_sl_stat_shards[i].counters[index], memory_order_relaxed);
    }
    return total;
}

void kova_sl_stat_read_all(int64_t out[5]) {
    if (!out) return;
    for (size_t k = 0; k < SL_STAT_COUNT; ++k) out[k] = 0;
    for (size_t i = 0; i < SL_DIAG_SHARDS; ++i) {
        for (size_t k = 0; k < SL_STAT_COUNT; ++k) {
            out[k] += atomic_load_explicit(&g_sl_stat_shards[i].counters[k], memory_order_relaxed);
        }
    }
}

void kova_sl_stat_reset_all(void) {
    for (size_t i = 0; i < SL_DIAG_SHARDS; ++i) {
        for (size_t k = 0; k < SL_STAT_COUNT; ++k) {
            atomic_store_explicit(&g_sl_stat_shards[i].counters[k], 0, memory_order_relaxed);
        }
    }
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
            keel_ws_sched_t* pool = sl_sched_platform_from_view(sched)->slab_pool->ws_pool;
            if (pool) kova_sl_publish_trim_handle(pool, handle);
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

_Static_assert(KEEL_TASK_ENVELOPE_BYTES == KOVA_ABI_KEEL_TASK_ENVELOPE_BYTES, "task alignment");
_Static_assert(KEEL_TASK_ALLOCATION(KOVA_T_BYTES) == KEEL_TASK_ALLOC_BYTES, "task allocation");
_Static_assert(KEEL_TASK_ALLOCATION(KOVA_T_BYTES) == KEEL_TASK_ALLOCATION(232), "preserve task allocation size");

#define KEEL_TASK_SLAB_EXT_MAG_CAP 64u
#define KEEL_TASK_SLAB_EXT_REFILL  32u
#define KEEL_TASK_SLAB_EXT_FLUSH   32u

static KEEL_THREAD_LOCAL uint8_t g_sl_ext_mag_tls_anchor;

static size_t sl_next_pow2(size_t n) {
    if (n <= 1u) return 1u;
    size_t p = 1u;
    while (p < n && p <= (SIZE_MAX >> 1)) {
        p <<= 1;
    }
    return p;
}

static inline size_t sl_ext_mag_index(const sl_task_slab_pool_t* pool) {
    uint64_t h = (uint64_t)(uintptr_t)&g_sl_ext_mag_tls_anchor;
    h ^= h >> 30;
    h *= 0xbf58476d1ce4e5b9ULL;
    h ^= h >> 27;
    h *= 0x94d049bb133111ebULL;
    h ^= h >> 31;
    return (size_t)(h & (uint64_t)pool->ext_mag_mask);
}

static void* sl_aligned_alloc_zero(size_t alignment, size_t bytes) {
    void* ptr = NULL;
#if defined(_WIN32)
    ptr = _aligned_malloc(bytes, alignment);
#else
    if (posix_memalign(&ptr, alignment, bytes) != 0) ptr = NULL;
#endif
    if (ptr) memset(ptr, 0, bytes);
    return ptr;
}

static void sl_aligned_free_mem(void* ptr) {
    if (!ptr) return;
#if defined(_WIN32)
    _aligned_free(ptr);
#else
    free(ptr);
#endif
}

static sl_task_slab_pool_t* sl_task_slab_pool_create(size_t workers, size_t allocation_bytes) {
    sl_task_slab_pool_t* pool = calloc(1, sizeof(*pool));
    if (!pool) return NULL;
    size_t num_buckets = workers ? workers : 1u;
    size_t bsize = num_buckets * sizeof(sl_task_slab_bucket_t);
    void* buckets = sl_aligned_alloc_zero(_Alignof(sl_task_slab_bucket_t), bsize);
    if (!buckets) {
        free(pool);
        return NULL;
    }
    size_t num_ext_mags = sl_next_pow2(num_buckets);
    size_t msize = num_ext_mags * sizeof(sl_task_slab_ext_mag_t);
    sl_task_slab_ext_mag_t* ext_mags =
        (sl_task_slab_ext_mag_t*)sl_aligned_alloc_zero(_Alignof(sl_task_slab_ext_mag_t), msize);
    if (!ext_mags) {
        sl_aligned_free_mem(buckets);
        free(pool);
        return NULL;
    }
    if (!keel_lightlock_init(&pool->spill_gate)) {
        sl_aligned_free_mem(ext_mags);
        sl_aligned_free_mem(buckets);
        free(pool);
        return NULL;
    }
    for (size_t i = 0; i < num_ext_mags; ++i) {
        if (!keel_lightlock_init(&ext_mags[i].gate)) {
            while (i > 0u) {
                --i;
                keel_lightlock_destroy(&ext_mags[i].gate);
            }
            keel_lightlock_destroy(&pool->spill_gate);
            sl_aligned_free_mem(ext_mags);
            sl_aligned_free_mem(buckets);
            free(pool);
            return NULL;
        }
    }
    pool->buckets = (sl_task_slab_bucket_t*)buckets;
    for (size_t i = 0; i < num_buckets; ++i) {
        atomic_init(&pool->buckets[i].remote_head, NULL);
        atomic_init(&pool->buckets[i].remote_count, 0u);
        atomic_init(&pool->buckets[i].remote_frees, 0u);
    }
    pool->ext_mags = ext_mags;
    pool->num_buckets = num_buckets;
    pool->num_ext_mags = num_ext_mags;
    pool->ext_mag_mask = num_ext_mags - 1u;
    pool->allocation_bytes = allocation_bytes;
    pool->owner_tid = kova_core_os_thread_id();
    return pool;
}

static inline sl_task_platform_t* sl_task_platform_of(sl_task_view_t* view) {
    return (sl_task_platform_t*)((char*)view + KEEL_TASK_PLATFORM_OFFSET(KOVA_T_BYTES));
}

static uint64_t sl_free_task_chain(void* head) {
    uint64_t count = 0;
    while (head) {
        sl_task_view_t* view = (sl_task_view_t*)head;
        sl_task_platform_t* platform = sl_task_platform_of(view);
        head = platform->slab_next;
        platform->slab_next = NULL;
        if (platform->live_linked)
            kova_sl_live_reg_remove((void*)(uintptr_t)((keel_sl_task_layout_t*)view)->sched, view);
        if (view->cache_token) kova_task_block_evict(&view->cache_token);
        keel_task_aligned_free(view);
        ++count;
    }
    return count;
}

static void sl_task_slab_pool_destroy(sl_task_slab_pool_t* pool) {
    if (!pool) return;
    uint64_t hits = 0, misses = 0, local_frees = 0, remote_frees = 0, drained = 0;
    for (size_t i = 0; i < pool->num_buckets; ++i) {
        sl_task_slab_bucket_t* b = &pool->buckets[i];
        hits += b->hits;
        misses += b->misses;
        local_frees += b->local_frees;
        remote_frees += atomic_load_explicit(&b->remote_frees, memory_order_relaxed);
        drained += sl_free_task_chain(b->local_head);
        b->local_head = NULL;
        b->local_count = 0;
        void* remote = atomic_exchange_explicit(&b->remote_head, NULL, memory_order_acq_rel);
        drained += sl_free_task_chain(remote);
        drained += sl_free_task_chain(b->remote_cursor);
        b->remote_cursor = NULL;
        atomic_store_explicit(&b->remote_count, 0u, memory_order_relaxed);
    }
    if (pool->ext_mags) {
        for (size_t i = 0; i < pool->num_ext_mags; ++i) {
            sl_task_slab_ext_mag_t* m = &pool->ext_mags[i];
            hits += m->hits;
            misses += m->misses;
            drained += sl_free_task_chain(m->head);
            m->head = NULL;
            m->count = 0u;
            keel_lightlock_destroy(&m->gate);
        }
        sl_aligned_free_mem(pool->ext_mags);
        pool->ext_mags = NULL;
    }
    drained += sl_free_task_chain(pool->spill_head);
    pool->spill_head = NULL;
    pool->spill_count = 0;
    if (hits) atomic_fetch_add_explicit(&g_slab_hits, hits, memory_order_relaxed);
    if (misses) atomic_fetch_add_explicit(&g_slab_misses, misses, memory_order_relaxed);
    if (local_frees) atomic_fetch_add_explicit(&g_slab_local_frees, local_frees, memory_order_relaxed);
    if (remote_frees) atomic_fetch_add_explicit(&g_slab_remote_frees, remote_frees, memory_order_relaxed);
    if (drained) atomic_fetch_add_explicit(&g_slab_drain_frees, drained, memory_order_relaxed);
    keel_lightlock_destroy(&pool->spill_gate);
    sl_aligned_free_mem(pool->buckets);
    free(pool);
}

static inline int64_t sl_pool_local_bucket(const sl_task_slab_pool_t* pool) {
    if (!pool || pool->num_buckets == 0u) return -1;
    if (!pool->ws_pool) {
        return (kova_core_os_thread_id() == pool->owner_tid) ? 0 : -1;
    }
    int64_t idx = kova_ws_physical_worker_index((keel_ws_sched_t*)pool->ws_pool);
    return (idx >= 0 && (size_t)idx < pool->num_buckets) ? idx : -1;
}

static void sl_spill_push_chain(sl_task_slab_pool_t* pool, void* head, void* tail, size_t count) {
    if (!head || count == 0u) return;
    void* overflow = NULL;
    uint64_t pushed = 0u;
    keel_lightlock_lock(&pool->spill_gate);
    size_t used = atomic_load_explicit(&pool->spill_count, memory_order_relaxed);
    if (used < KEEL_TASK_SLAB_SPILL_CAP) {
        size_t room = KEEL_TASK_SLAB_SPILL_CAP - used;
        if (count <= room) {
            sl_task_platform_of((sl_task_view_t*)tail)->slab_next = pool->spill_head;
            pool->spill_head = head;
            atomic_store_explicit(&pool->spill_count, used + count, memory_order_relaxed);
            pushed = count;
        } else {
            void* keep_tail = head;
            for (size_t i = 1; i < room; ++i) {
                keep_tail = sl_task_platform_of((sl_task_view_t*)keep_tail)->slab_next;
            }
            overflow = sl_task_platform_of((sl_task_view_t*)keep_tail)->slab_next;
            sl_task_platform_of((sl_task_view_t*)keep_tail)->slab_next = pool->spill_head;
            pool->spill_head = head;
            atomic_store_explicit(&pool->spill_count, used + room, memory_order_relaxed);
            pushed = room;
        }
    } else {
        overflow = head;
    }
    keel_lightlock_unlock(&pool->spill_gate);
    if (pushed) atomic_fetch_add_explicit(&g_slab_spill_pushes, pushed, memory_order_relaxed);
    if (overflow) {
        uint64_t freed = sl_free_task_chain(overflow);
        atomic_fetch_add_explicit(&g_slab_overflow_frees, freed, memory_order_relaxed);
    }
}

static void* sl_spill_pop_batch(sl_task_slab_pool_t* pool, size_t max_count, size_t* out_count) {
    void* head = NULL;
    size_t n = 0;
    keel_lightlock_lock(&pool->spill_gate);
    if (pool->spill_head && max_count > 0u) {
        head = pool->spill_head;
        void* tail = head;
        n = 1;
        while (n < max_count && sl_task_platform_of((sl_task_view_t*)tail)->slab_next) {
            tail = sl_task_platform_of((sl_task_view_t*)tail)->slab_next;
            ++n;
        }
        pool->spill_head = sl_task_platform_of((sl_task_view_t*)tail)->slab_next;
        sl_task_platform_of((sl_task_view_t*)tail)->slab_next = NULL;
        size_t used = atomic_load_explicit(&pool->spill_count, memory_order_relaxed);
        atomic_store_explicit(&pool->spill_count, used - n, memory_order_relaxed);
    }
    keel_lightlock_unlock(&pool->spill_gate);
    if (n) atomic_fetch_add_explicit(&g_slab_spill_pops, n, memory_order_relaxed);
    *out_count = n;
    return head;
}

static bool sl_remote_slice_done(size_t count, uint64_t start) {
    return count >= 32 || keel_monotonic_now_ns() - start >= 10000;
}

static void sl_bucket_drain_remote(sl_task_slab_pool_t* pool, sl_task_slab_bucket_t* b) {
    if (!b->remote_cursor) {
        b->remote_cursor = atomic_exchange_explicit(&b->remote_head, NULL, memory_order_acq_rel);
        b->remote_cursor_count = 0;
    }
    if (!b->remote_cursor) return;
    uint64_t start = keel_monotonic_now_ns();
    size_t remote_n = 0;
    void* excess_head = NULL;
    void* excess_tail = NULL;
    size_t excess_n = 0;
    void* cur = b->remote_cursor;
    while (cur) {
        sl_task_platform_t* p = sl_task_platform_of((sl_task_view_t*)cur);
        void* next = p->slab_next;
        ++remote_n;
        if (b->local_count < KEEL_TASK_SLAB_CACHE_CAP) {
            p->slab_next = b->local_head;
            b->local_head = cur;
            ++b->local_count;
        } else {
            p->slab_next = excess_head;
            if (!excess_tail) excess_tail = cur;
            excess_head = cur;
            ++excess_n;
        }
        cur = next;
        if (sl_remote_slice_done(remote_n, start)) break;
    }
    b->remote_cursor = cur;
    b->remote_cursor_count += remote_n;
    atomic_fetch_sub_explicit(&b->remote_count, remote_n, memory_order_relaxed);
    if (excess_head) {
        sl_spill_push_chain(pool, excess_head, excess_tail, excess_n);
    }
}

// Owner only. A park with excess storage arms a bounded follow-up, so
// even a single long sleep can shed a burst. New demand restarts the grace
// period. A >=75% hit rate protects hot reuse across short idle gaps.
uint64_t kova_sl_slab_idle(void* sched, uint64_t now) {
    enum { LOW = 32, BATCH = 32, STEP_NS = 10000000 };
    sl_task_slab_pool_t* pool = sl_sched_platform_from_view(sched)->slab_pool;
    int64_t index = sl_pool_local_bucket(pool);
    if (index < 0) return 0;
    sl_task_slab_bucket_t* b = &pool->buckets[index];
    uint64_t hits = b->hits - b->last_hits, misses = b->misses - b->last_misses;
    b->last_hits = b->hits;
    b->last_misses = b->misses;
    if (b->local_count <= LOW && !atomic_load_explicit(&b->remote_count, memory_order_relaxed) &&
        !atomic_load_explicit(&pool->spill_count, memory_order_relaxed)) {
        b->trim_after = 0;
        return 0;
    }
    if (hits || misses || !b->trim_after)
        b->trim_after = now + (hits && hits / 3 >= misses ? 10 : 2) * STEP_NS;
    if (now < b->trim_after) return b->trim_after;

    if (b->remote_cursor || atomic_load_explicit(&b->remote_head, memory_order_acquire))
        sl_bucket_drain_remote(pool, b);
    size_t freed = 0;
    while (b->local_count > LOW && freed < BATCH) {
        sl_task_view_t* view = b->local_head;
        sl_task_platform_t* p = sl_task_platform_of(view);
        b->local_head = p->slab_next;
        --b->local_count;
        p->slab_next = NULL;
        freed += sl_free_task_chain(view);
    }
    if (freed < BATCH && atomic_load_explicit(&pool->spill_count, memory_order_relaxed)) {
        size_t n;
        freed += sl_free_task_chain(sl_spill_pop_batch(pool, BATCH - freed, &n));
    }
    if (freed) atomic_fetch_add_explicit(&g_slab_drain_frees, freed, memory_order_relaxed);
    b->trim_after = now + STEP_NS;
    return b->trim_after;
}

static sl_task_view_t* sl_task_slab_alloc_raw(sl_task_slab_pool_t* pool, int32_t* out_owner_idx) {
    *out_owner_idx = -1;
    if (!pool) return NULL;
    int64_t bidx = sl_pool_local_bucket(pool);
    *out_owner_idx = (int32_t)bidx;
    if (bidx >= 0) {
        sl_task_slab_bucket_t* b = &pool->buckets[bidx];
        if (!b->local_head && (b->remote_cursor || atomic_load_explicit(&b->remote_head, memory_order_acquire))) {
            sl_bucket_drain_remote(pool, b);
        }
        if (!b->local_head) {
            size_t got = 0;
            void* batch = sl_spill_pop_batch(pool, 32u, &got);
            if (batch) {
                b->local_head = batch;
                b->local_count = got;
            }
        }
        if (b->local_head) {
            sl_task_view_t* view = (sl_task_view_t*)b->local_head;
            sl_task_platform_t* p = sl_task_platform_of(view);
            b->local_head = p->slab_next;
            --b->local_count;
            p->slab_next = NULL;
            if (p->slab_in_cache != 1u) keel_rt_fatal_trap("corrupt task slab cache state");
            p->slab_in_cache = 0u;
            ++b->hits;
            return view;
        }
        ++b->misses;
        return NULL;
    }
    if (pool->ext_mags && pool->num_ext_mags > 0u) {
        sl_task_slab_ext_mag_t* m = &pool->ext_mags[sl_ext_mag_index(pool)];
        keel_lightlock_lock(&m->gate);
        if (m->head) {
            sl_task_view_t* view = (sl_task_view_t*)m->head;
            sl_task_platform_t* p = sl_task_platform_of(view);
            m->head = p->slab_next;
            --m->count;
            ++m->hits;
            keel_lightlock_unlock(&m->gate);
            p->slab_next = NULL;
            if (p->slab_in_cache != 1u) keel_rt_fatal_trap("corrupt task slab ext mag state");
            p->slab_in_cache = 0u;
            return view;
        }
        keel_lightlock_unlock(&m->gate);
        /* Refill in a batch without nesting m->gate and pool->spill_gate. */
        size_t got = 0;
        void* batch = sl_spill_pop_batch(pool, KEEL_TASK_SLAB_EXT_REFILL, &got);
        if (batch) {
            sl_task_view_t* view = (sl_task_view_t*)batch;
            sl_task_platform_t* p = sl_task_platform_of(view);
            void* rest = p->slab_next;
            size_t rest_n = got - 1u;
            p->slab_next = NULL;
            if (rest && rest_n > 0u) {
                void* overflow = NULL;
                void* overflow_tail = NULL;
                size_t overflow_n = 0u;
                keel_lightlock_lock(&m->gate);
                size_t room = (m->count < KEEL_TASK_SLAB_EXT_MAG_CAP)
                    ? (KEEL_TASK_SLAB_EXT_MAG_CAP - m->count)
                    : 0u;
                if (room == 0u) {
                    overflow = rest;
                    overflow_n = rest_n;
                } else if (rest_n <= room) {
                    void* rest_tail = rest;
                    for (size_t i = 1u; i < rest_n; ++i) {
                        rest_tail = sl_task_platform_of((sl_task_view_t*)rest_tail)->slab_next;
                    }
                    sl_task_platform_of((sl_task_view_t*)rest_tail)->slab_next = m->head;
                    m->head = rest;
                    m->count += rest_n;
                    ++m->refills;
                } else {
                    void* keep_tail = rest;
                    for (size_t i = 1u; i < room; ++i) {
                        keep_tail = sl_task_platform_of((sl_task_view_t*)keep_tail)->slab_next;
                    }
                    overflow = sl_task_platform_of((sl_task_view_t*)keep_tail)->slab_next;
                    overflow_n = rest_n - room;
                    sl_task_platform_of((sl_task_view_t*)keep_tail)->slab_next = m->head;
                    m->head = rest;
                    m->count += room;
                    ++m->refills;
                }
                ++m->hits;
                keel_lightlock_unlock(&m->gate);
                if (overflow) {
                    overflow_tail = overflow;
                    for (size_t i = 1u; i < overflow_n; ++i) {
                        overflow_tail = sl_task_platform_of((sl_task_view_t*)overflow_tail)->slab_next;
                    }
                    sl_task_platform_of((sl_task_view_t*)overflow_tail)->slab_next = NULL;
                    sl_spill_push_chain(pool, overflow, overflow_tail, overflow_n);
                }
            } else {
                atomic_fetch_add_explicit(&g_slab_hits, 1u, memory_order_relaxed);
            }
            if (p->slab_in_cache != 1u) keel_rt_fatal_trap("corrupt task slab spill state");
            p->slab_in_cache = 0u;
            return view;
        }
        atomic_fetch_add_explicit(&g_slab_misses, 1u, memory_order_relaxed);
        return NULL;
    }
    size_t got = 0;
    void* single = sl_spill_pop_batch(pool, 1u, &got);
    if (single) {
        sl_task_view_t* view = (sl_task_view_t*)single;
        sl_task_platform_t* p = sl_task_platform_of(view);
        p->slab_next = NULL;
        if (p->slab_in_cache != 1u) keel_rt_fatal_trap("corrupt task slab spill state");
        p->slab_in_cache = 0u;
        atomic_fetch_add_explicit(&g_slab_hits, 1u, memory_order_relaxed);
        return view;
    }
    atomic_fetch_add_explicit(&g_slab_misses, 1u, memory_order_relaxed);
    return NULL;
}

static bool sl_task_slab_free_raw(sl_task_slab_pool_t* pool, sl_task_view_t* view) {
    sl_task_platform_t* p = sl_task_platform_of(view);
    if (p->slab_in_cache != 0u) keel_rt_fatal_trap("double free of cached task slab");
    p->slab_in_cache = 1u;
    int64_t bidx = sl_pool_local_bucket(pool);
    if (bidx >= 0) {
        sl_task_slab_bucket_t* b = &pool->buckets[bidx];
        if (b->local_count < KEEL_TASK_SLAB_CACHE_CAP) {
            p->slab_next = b->local_head;
            b->local_head = view;
            ++b->local_count;
            ++b->local_frees;
            return true;
        }
        /* Flush a batch of 64 entries from local cache to global spill so
         * sustained producer/consumer workloads amortize spill_gate locking. */
        void* flush_head = b->local_head;
        void* flush_tail = flush_head;
        size_t flush_n = 1;
        while (flush_n < 64u && sl_task_platform_of((sl_task_view_t*)flush_tail)->slab_next) {
            flush_tail = sl_task_platform_of((sl_task_view_t*)flush_tail)->slab_next;
            ++flush_n;
        }
        b->local_head = sl_task_platform_of((sl_task_view_t*)flush_tail)->slab_next;
        sl_task_platform_of((sl_task_view_t*)flush_tail)->slab_next = NULL;
        b->local_count -= flush_n;
        p->slab_next = b->local_head;
        b->local_head = view;
        ++b->local_count;
        ++b->local_frees;
        sl_spill_push_chain(pool, flush_head, flush_tail, flush_n);
        return true;
    }
    /* Remote free: return to owning worker's bounded MPSC stack when room exists. */
    int32_t owner_idx = p->slab_owner_idx;
    if (owner_idx >= 0 && (size_t)owner_idx < pool->num_buckets) {
        sl_task_slab_bucket_t* b = &pool->buckets[owner_idx];
        size_t cur = atomic_load_explicit(&b->remote_count, memory_order_relaxed);
        while (cur < KEEL_TASK_SLAB_CACHE_CAP) {
            if (atomic_compare_exchange_weak_explicit(&b->remote_count, &cur, cur + 1u,
                                                      memory_order_acq_rel,
                                                      memory_order_relaxed)) {
                void* old_head = atomic_load_explicit(&b->remote_head, memory_order_acquire);
                do {
                    p->slab_next = old_head;
                } while (!atomic_compare_exchange_weak_explicit(&b->remote_head, &old_head, view,
                                                                memory_order_release,
                                                                memory_order_acquire));
                atomic_fetch_add_explicit(&b->remote_frees, 1u, memory_order_relaxed);
                return true;
            }
        }
    }
    if (owner_idx < 0 && pool->ext_mags && pool->num_ext_mags > 0u) {
        sl_task_slab_ext_mag_t* m = &pool->ext_mags[sl_ext_mag_index(pool)];
        void* flush_head = NULL;
        void* flush_tail = NULL;
        size_t flush_n = 0u;
        keel_lightlock_lock(&m->gate);
        if (m->count >= KEEL_TASK_SLAB_EXT_MAG_CAP && m->head) {
            flush_head = m->head;
            flush_tail = flush_head;
            flush_n = 1u;
            while (flush_n < KEEL_TASK_SLAB_EXT_FLUSH &&
                   sl_task_platform_of((sl_task_view_t*)flush_tail)->slab_next) {
                flush_tail = sl_task_platform_of((sl_task_view_t*)flush_tail)->slab_next;
                ++flush_n;
            }
            m->head = sl_task_platform_of((sl_task_view_t*)flush_tail)->slab_next;
            sl_task_platform_of((sl_task_view_t*)flush_tail)->slab_next = NULL;
            m->count -= flush_n;
            ++m->flushes;
        }
        p->slab_next = m->head;
        m->head = view;
        ++m->count;
        ++m->frees;
        keel_lightlock_unlock(&m->gate);
        if (flush_head) {
            sl_spill_push_chain(pool, flush_head, flush_tail, flush_n);
        }
        return true;
    }
    p->slab_next = NULL;
    sl_spill_push_chain(pool, view, view, 1u);
    return true;
}

static uint64_t sl_inline_hits_sum(void) {
    uint64_t total = 0u;
    for (size_t i = 0; i < SL_DIAG_SHARDS; ++i) {
        total += atomic_load_explicit(&g_inline_diag_shards[i].inline_hits, memory_order_relaxed);
    }
    return total;
}

static uint64_t sl_inline_misses_sum(void) {
    uint64_t total = 0u;
    for (size_t i = 0; i < SL_DIAG_SHARDS; ++i) {
        total += atomic_load_explicit(&g_inline_diag_shards[i].inline_misses, memory_order_relaxed);
    }
    return total;
}

static uint64_t sl_inline_frees_sum(void) {
    uint64_t total = 0u;
    for (size_t i = 0; i < SL_DIAG_SHARDS; ++i) {
        total += atomic_load_explicit(&g_inline_diag_shards[i].inline_frees, memory_order_relaxed);
    }
    return total;
}

uint64_t kova_sl_inline_frame_hits(void) {
    return sl_inline_hits_sum();
}

void kova_sl_slab_stats_reset(void) {
    atomic_store_explicit(&g_slab_hits, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_slab_misses, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_slab_local_frees, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_slab_remote_frees, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_slab_spill_pushes, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_slab_spill_pops, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_slab_overflow_frees, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_slab_drain_frees, 0u, memory_order_relaxed);
    for (size_t i = 0; i < SL_DIAG_SHARDS; ++i) {
        atomic_store_explicit(&g_inline_diag_shards[i].inline_hits, 0u, memory_order_relaxed);
        atomic_store_explicit(&g_inline_diag_shards[i].inline_misses, 0u, memory_order_relaxed);
        atomic_store_explicit(&g_inline_diag_shards[i].inline_frees, 0u, memory_order_relaxed);
    }
    atomic_store_explicit(&g_cold_allocs, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_cold_frees, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_wait_frame_allocs, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_wait_frame_frees, 0u, memory_order_relaxed);
}

void kova_sl_slab_stats_read(kova_sl_slab_stats_t* out) {
    if (!out) return;
    *out = (kova_sl_slab_stats_t){
        .task_slab_hits = atomic_load_explicit(&g_slab_hits, memory_order_relaxed),
        .task_slab_misses = atomic_load_explicit(&g_slab_misses, memory_order_relaxed),
        .task_slab_local_frees = atomic_load_explicit(&g_slab_local_frees, memory_order_relaxed),
        .task_slab_remote_frees = atomic_load_explicit(&g_slab_remote_frees, memory_order_relaxed),
        .task_slab_spill_pushes = atomic_load_explicit(&g_slab_spill_pushes, memory_order_relaxed),
        .task_slab_spill_pops = atomic_load_explicit(&g_slab_spill_pops, memory_order_relaxed),
        .task_slab_overflow_frees = atomic_load_explicit(&g_slab_overflow_frees, memory_order_relaxed),
        .task_slab_drain_frees = atomic_load_explicit(&g_slab_drain_frees, memory_order_relaxed),
        .inline_frame_hits = sl_inline_hits_sum(),
        .inline_frame_misses = sl_inline_misses_sum(),
        .inline_frame_frees = sl_inline_frees_sum(),
        .cold_allocs = atomic_load_explicit(&g_cold_allocs, memory_order_relaxed),
        .cold_frees = atomic_load_explicit(&g_cold_frees, memory_order_relaxed),
        .wait_frame_allocs = atomic_load_explicit(&g_wait_frame_allocs, memory_order_relaxed),
        .wait_frame_frees = atomic_load_explicit(&g_wait_frame_frees, memory_order_relaxed),
        .sizeof_task_ctx = sizeof(keel_task_ctx_t),
        .sizeof_task_cold = sizeof(keel_task_cold_t),
        .sizeof_wait_frame = sizeof(sl_waitop_frame_t),
        .sizeof_task_platform = sizeof(sl_task_platform_t),
        .task_alloc_bytes = KEEL_TASK_ALLOCATION(KOVA_T_BYTES),
    };
}

static bool sl_live_shards_init(sl_sched_platform_t* sp, size_t workers) {
    size_t count = 4u * sl_next_pow2(workers ? workers : 1u);
    size_t bytes = count * sizeof(sl_live_task_shard_t);
    void* mem = NULL;
#if defined(_WIN32)
    mem = _aligned_malloc(bytes, _Alignof(sl_live_task_shard_t));
#else
    if (posix_memalign(&mem, _Alignof(sl_live_task_shard_t), bytes) != 0) mem = NULL;
#endif
    if (!mem) return false;
    memset(mem, 0, bytes);
    sl_live_task_shard_t* shards = (sl_live_task_shard_t*)mem;
    for (size_t i = 0; i < count; ++i) {
        if (!keel_lightlock_init(&shards[i].lock)) {
            for (size_t j = 0; j < i; ++j) keel_lightlock_destroy(&shards[j].lock);
#if defined(_WIN32)
            _aligned_free(mem);
#else
            free(mem);
#endif
            return false;
        }
        atomic_init(&shards[i].enum_active, 0u);
    }
    sp->live_shards = shards;
    sp->live_shard_count = count;
    return true;
}

static void sl_live_shards_destroy(sl_sched_platform_t* sp) {
    if (!sp->live_shards) return;
    for (size_t i = 0; i < sp->live_shard_count; ++i) {
        sl_live_chunk_t* ch = sp->live_shards[i].head;
        while (ch) {
            sl_live_chunk_t* next = ch->next;
            free(ch);
            ch = next;
        }
        sp->live_shards[i].head = NULL;
        sp->live_shards[i].tail = NULL;
        sp->live_shards[i].tail_used = 0u;
        sp->live_shards[i].scan_chunk = NULL;
        sp->live_shards[i].scan_idx = 0u;
        keel_lightlock_destroy(&sp->live_shards[i].lock);
    }
#if defined(_WIN32)
    _aligned_free(sp->live_shards);
#else
    free(sp->live_shards);
#endif
    sp->live_shards = NULL;
    sp->live_shard_count = 0u;
}

static bool sl_pressure_init(sl_sched_platform_t* sp) {
    sl_pressure_t* pressure = keel_task_aligned_alloc(sizeof(*pressure));
    if (!pressure) return false;
    memset(pressure, 0, sizeof(*pressure));
    for (unsigned i = 0; i < 64; ++i) {
        if (!keel_lightlock_init(&pressure->stripes[i].gate)) {
            while (i) keel_lightlock_destroy(&pressure->stripes[--i].gate);
            keel_task_aligned_free(pressure);
            return false;
        }
    }
    sp->pressure = pressure;
    return true;
}

static inline kova_latency_sample_t* sl_sample(sl_task_platform_t* p) {
    return p->sched_slot ? p->sched_slot->meta.sample : NULL;
}

kova_latency_sample_t* kova_sl_sample_begin(void* task, unsigned source, uint64_t generation) {
    sl_task_platform_t* p = ((sl_task_view_t*)task)->platform;
    if (!p->sched_slot || sl_sample(p)) return NULL;
    kova_worker_diag_t* d = kova_worker_latency(kova_sched_active_worker());
    kova_latency_sample_t* s = kova_latency_begin(d, source, p->sched_slot->meta.slot_index, generation);
    p->sched_slot->meta.sample = s;
    return s;
}

void kova_sl_sample_end(void* task, bool consumed) {
    sl_task_platform_t* p = ((sl_task_view_t*)task)->platform;
    kova_latency_sample_t* s = sl_sample(p);
    if (!s) return;
    p->sched_slot->meta.sample = NULL;
    if (consumed) kova_latency_resumed(s, p->ctx.active_frame);
    kova_latency_finish(s, consumed);
}

static kova_park_stripe_t* sl_stripe(sl_task_platform_t* p) {
    kova_task_slot_t* slot = p->sched_slot;
    return slot && slot->pressure ? &slot->pressure->stripes[slot->meta.slot_index & 63u] : NULL;
}

extern void kova_sl_io_cancel(void*);

bool kova_sl_io_bind(void* task, kova_io_completion_t* record) {
    if (!task || kova_running_spare) return false;
    keel_sl_sched_layout_t* s = (void*)(uintptr_t)((keel_sl_task_layout_t*)task)->sched;
    if (!s || s->local || !s->pool) return false;
    kova_task_slot_t* slot = ((sl_task_view_t*)task)->platform->sched_slot;
    record->wait_generation = kova_tc_gen(kova_sl_tc_load(task));
    if (!slot || !kova_sl_delivery_retain(task, record->wait_generation)) return false;
    record->scheduler = (uintptr_t)s;
    record->slot_generation = slot->hot.slot_generation;
    record->task_slot = slot->meta.slot_index;
    record->home_worker = slot->hot.home_worker;
    atomic_store_explicit(&record->task, (uintptr_t)task, memory_order_release);
    return true;
}

void kova_sl_registration(void* task, bool enter) {
    kova_park_stripe_t* stripe = sl_stripe(((sl_task_view_t*)task)->platform);
    if (!stripe) return;
    keel_lightlock_lock(&stripe->gate);
    if (enter) ++stripe->registered;
    else if (stripe->registered) --stripe->registered;
    else keel_rt_fatal_trap("registration underflow");
    keel_lightlock_unlock(&stripe->gate);
}

/* Legacy transitions are serialized by S_GATE. */
void kova_sl_legacy_idle(void* task, bool enter) {
    kova_park_stripe_t* stripe = sl_stripe(((sl_task_view_t*)task)->platform);
    if (!stripe) return;
    keel_lightlock_lock(&stripe->gate);
    if (enter) ++stripe->parked;
    else if (stripe->parked) --stripe->parked;
    else keel_rt_fatal_trap("legacy park underflow");
    keel_lightlock_unlock(&stripe->gate);
}

uint64_t kova_sl_pressure_depth(void* sched, uint64_t* held, uint64_t* registered) {
    sl_pressure_t* pressure = sl_sched_platform_from_view(sched)->pressure;
    uint64_t parked = 0, h = 0, r = 0;
    for (unsigned i = 0; i < 64; ++i) keel_lightlock_lock(&pressure->stripes[i].gate);
    for (unsigned i = 0; i < 64; ++i) {
        parked += pressure->stripes[i].parked;
        h += pressure->stripes[i].ready_held;
        r += pressure->stripes[i].registered;
    }
    for (unsigned i = 64; i; --i) keel_lightlock_unlock(&pressure->stripes[i-1].gate);
    if (held) *held = h;
    if (registered) *registered = r;
    return parked;
}

uint64_t kova_sl_pressure_frames(void* sched) {
    sl_pressure_t* pressure = sl_sched_platform_from_view(sched)->pressure;
    return atomic_load_explicit(&pressure->frames.frame_live, memory_order_acquire);
}

/* The poll owner alone can inspect the linked frames. Publish logical
 * occupancy at handoff, never traverse a running task from the reader. */
static void sl_frame_snapshot(sl_task_platform_t* p, bool retire) {
    kova_task_slot_t* slot = p->sched_slot;
    if (!slot || !slot->pressure) return;
    uint64_t bytes = 0;
    if (!retire && p->ctx.is_m23_frame) {
        for (keel_async_frame_hdr_t* h = p->ctx.frame_head; h; h = h->parent) {
            void* base = (char*)h - offsetof(keel_coro_frame_hdr_t, async_hdr);
            if (base != (void*)&p->ctx.wait_op)
                bytes += ((uint64_t)h->frame_size + 15u) & ~UINT64_C(15);
        }
    }
    if (bytes == slot->frame_bytes) return;
    kova_frame_counters_t* frames = &slot->pressure->frames;
    uint64_t delta = bytes - slot->frame_bytes;
    slot->frame_bytes = bytes;
    uint64_t live = atomic_fetch_add_explicit(&frames->frame_live, delta, memory_order_release) + delta;
    uint64_t peak = atomic_load_explicit(&frames->frame_peak, memory_order_relaxed);
    while (live > peak && !atomic_compare_exchange_weak_explicit(
        &frames->frame_peak, &peak, live, memory_order_relaxed, memory_order_relaxed)) {}
}

void* kova_sl_sched_alloc(size_t bytes, size_t workers) {
    const size_t offset = (bytes + _Alignof(sl_sched_platform_t) - 1) &
                          ~(size_t)(_Alignof(sl_sched_platform_t) - 1);
    sl_sched_view_t* view = calloc(1, offset + sizeof(sl_sched_platform_t));
    if (!view) return NULL;
    sl_sched_platform_t* platform = (void*)((char*)view + offset);
    if (!keel_os_mutex_init(&platform->gate)) {
        free(view);
        return NULL;
    }
    platform->slab_pool = sl_task_slab_pool_create(workers, KEEL_TASK_ALLOCATION(KOVA_T_BYTES));
    if (!platform->slab_pool) {
        keel_os_mutex_destroy(&platform->gate);
        free(view);
        return NULL;
    }
    platform->tw_pool_count = workers ? workers : 1u;
    platform->tw_pools = sl_tw_pools_create(platform->tw_pool_count);
    if (!platform->tw_pools) {
        sl_task_slab_pool_destroy(platform->slab_pool);
        platform->slab_pool = NULL;
        keel_os_mutex_destroy(&platform->gate);
        free(view);
        return NULL;
    }
    if (!sl_live_shards_init(platform, workers)) {
        sl_tw_pools_destroy(platform->tw_pools, platform->tw_pool_count);
        platform->tw_pools = NULL;
        platform->tw_pool_count = 0u;
        sl_task_slab_pool_destroy(platform->slab_pool);
        platform->slab_pool = NULL;
        keel_os_mutex_destroy(&platform->gate);
        free(view);
        return NULL;
    }
    bool slots_ready = keel_lightlock_init(&platform->slot_gate);
    if (!slots_ready || !sl_pressure_init(platform)) {
        if (slots_ready) keel_lightlock_destroy(&platform->slot_gate);
        sl_live_shards_destroy(platform);
        sl_tw_pools_destroy(platform->tw_pools, platform->tw_pool_count);
        sl_task_slab_pool_destroy(platform->slab_pool);
        keel_os_mutex_destroy(&platform->gate);
        free(view);
        return NULL;
    }
    atomic_init(&platform->park.epoch, 0);
    atomic_init(&platform->park.sleepers, 0);
    atomic_init(&platform->handle, 0u);
    *view = (sl_sched_view_t){&platform->gate, &platform->park, &platform->timers, NULL};
    return view;
}

void kova_sl_sched_bind_pool(void* sched, void* pool) {
    if (!sched) return;
    sl_sched_platform_t* platform = sl_sched_platform_from_view(sched);
    if (platform->slab_pool) platform->slab_pool->ws_pool = pool;
}

static void sl_recycle_final(sl_task_view_t* view);

static void sl_reclaim_slots(sl_sched_platform_t* sp, size_t limit) {
    while (limit--) {
        keel_lightlock_lock(&sp->slot_gate);
        kova_task_slot_t* slot = sp->reclaim;
        if (slot) sp->reclaim = slot->next;
        keel_lightlock_unlock(&sp->slot_gate);
        if (!slot) break;
        sl_recycle_final(slot->task);
    }
}

static kova_task_slot_t* sl_slot_take(sl_sched_platform_t* sp) {
    sl_reclaim_slots(sp, 2);
    keel_lightlock_lock(&sp->slot_gate);
    if (!sp->free_slots && sp->page_count < (1u << 22)) {
        sl_slot_page_t* page = calloc(1, sizeof(*page));
        if (page) {
            page->next = sp->pages;
            sp->pages = page;
            uint32_t base = sp->page_count++ << 10;
            for (unsigned i = 0; i < 1024; ++i) {
                kova_task_slot_t* slot = &page->slots[i];
                slot->meta.slot_index = base + i;
                slot->next = sp->free_slots;
                sp->free_slots = slot;
            }
        }
    }
    kova_task_slot_t* slot = sp->free_slots;
    if (slot) sp->free_slots = slot->next;
    keel_lightlock_unlock(&sp->slot_gate);
    if (slot) {
        uint64_t gen = slot->hot.slot_generation + 1;
        slot->pressure = sp->pressure;
        slot->frame_bytes = 0;
        slot->hot = (kova_task_sched_sidecar_t){.slot_generation = gen,
            .home_worker = KOVA_WORKER_INVALID, .last_worker = KOVA_WORKER_INVALID};
        atomic_init(&slot->meta.incarnation, gen);
        atomic_init(&slot->meta.refs, 1); /* poll owner */
        atomic_init(&slot->meta.delivery_refs, 0);
        atomic_init(&slot->meta.flags, 0);
        slot->meta.meter = slot->meta.completion = NULL;
        slot->meta.resource_ticket = slot->meta.sample = NULL;
    }
    return slot;
}

static void sl_slot_put(sl_sched_platform_t* sp, kova_task_slot_t* slot) {
    slot->task = NULL;
    if (slot->hot.slot_generation == UINT64_MAX) return;
    keel_lightlock_lock(&sp->slot_gate);
    slot->next = sp->free_slots;
    sp->free_slots = slot;
    keel_lightlock_unlock(&sp->slot_gate);
}

void kova_sl_sched_free(void* sched) {
    if (!sched) return;
    sl_sched_platform_t* platform = sl_sched_platform_from_view(sched);
    sl_reclaim_slots(platform, SIZE_MAX);
    for (unsigned i = 0; i < 64; ++i) keel_lightlock_destroy(&platform->pressure->stripes[i].gate);
    keel_task_aligned_free(platform->pressure);
    while (platform->pages) {
        sl_slot_page_t* page = platform->pages;
        platform->pages = page->next;
        free(page);
    }
    keel_lightlock_destroy(&platform->slot_gate);
    sl_task_slab_pool_destroy(platform->slab_pool);
    platform->slab_pool = NULL;
    sl_live_shards_destroy(platform);
    sl_tw_pools_destroy(platform->tw_pools, platform->tw_pool_count);
    platform->tw_pools = NULL;
    platform->tw_pool_count = 0u;
    keel_os_mutex_destroy(&platform->gate);
    free(sched);
}

static void sl_task_reset_linked_reuse(void* sched, sl_task_view_t* view,
                                       sl_task_platform_t* platform, size_t offset) {
    /* R-S3: If a recycled slab slot is still visible in the live task registry,
     * never plain-memset over live atomic fields (ctrl, wait_mode, force_destroy,
     * run.destroying, etc.) that retire_all / live_reg_count may scan atomically.
     * Unlink first if a shard enumeration is active, waiting for enum_refs -> 0. */
    atomic_store_explicit(&platform->wait_mode, KOVA_WAIT_MODE_LEGACY, memory_order_release);
    if (sched && platform->ever_atomic != 0u) {
        sl_sched_platform_t* sp = sl_sched_platform_from_view(sched);
        if (sp->live_shards && platform->live_shard < sp->live_shard_count) {
            atomic_thread_fence(memory_order_seq_cst);
            sl_live_task_shard_t* shard = &sp->live_shards[platform->live_shard];
            if (KEEL_UNLIKELY(atomic_load_explicit(&shard->enum_active, memory_order_acquire) != 0u)) {
                kova_sl_live_reg_remove(sched, view);
            }
        }
    }
    keel_sl_task_layout_t* t = (keel_sl_task_layout_t*)view;
    memset(view, 0, offsetof(keel_sl_task_layout_t, status));
    view->platform = platform;
    atomic_store_explicit(&t->status, 0, memory_order_relaxed);
    t->wait_channel = 0u;
    t->run.next_ready = 0u;
    t->run.prev_wait = 0u;
    t->run.next_wait = 0u;
    atomic_store_explicit(&t->run.state, 0u, memory_order_relaxed);
    t->run.budget = 0u;
    t->run.timer_armed = 0u;
    atomic_store_explicit(&t->run.wait_armed, 0u, memory_order_relaxed);
    atomic_store_explicit(&t->run.destroying, 0u, memory_order_release);
    atomic_store_explicit(&t->run.wait_linked, 0u, memory_order_relaxed);
    t->run.facts = 0u;
    t->run.delivery = 0;
    atomic_store_explicit(&t->run.obs_wait_gen, 0u, memory_order_relaxed);
    t->run.pin = 0u;
    t->reactor_timer = 0u;
    t->reactor_timer_slot = 0u;
    t->reactor_timer_extra = 0u;
    t->sched_deadline_ns = 0u;
    t->sched_priority = 0u;
    t->sched_flags = 0u;
    t->sched_reserved[0] = 0u;
    t->sched_reserved[1] = 0u;
    t->cancel_inflight = 0u;
    atomic_store_explicit(&t->mail_next, 0u, memory_order_relaxed);
    if (offset > offsetof(keel_sl_task_layout_t, bytes)) {
        memset((char*)view + offsetof(keel_sl_task_layout_t, bytes), 0,
               offset - offsetof(keel_sl_task_layout_t, bytes));
    }
    memset(&platform->ctx, 0, KEEL_TASK_CTX_PAYLOAD_BYTES);
    platform->inherited_cancel = NULL;
    platform->saved_cancel = NULL;
    platform->saved_envelope = NULL;
    platform->bound_carrier = NULL;
    atomic_store_explicit(&platform->wake_target.claimed, 0u, memory_order_relaxed);
    atomic_store_explicit(&platform->wake_target.gen, 0u, memory_order_relaxed);
    atomic_store_explicit(&platform->wake_target.wait_reg_gen, 0u, memory_order_relaxed);
    atomic_store_explicit(&platform->tw_sleep_entry, NULL, memory_order_relaxed);
    platform->slab_next = NULL;
    platform->ever_atomic = 0u;
    atomic_store_explicit(&platform->force_destroy, 0u, memory_order_release);
    platform->started = false;
    platform->slab_owner_idx = 0;
    platform->slab_in_cache = 0u;
}

void* kova_sl_task_alloc_for_sched(void* sched, size_t bytes) {
    const size_t offset = KEEL_TASK_PLATFORM_OFFSET(bytes);
    const size_t allocation = KEEL_TASK_ALLOCATION(bytes);
    sl_task_slab_pool_t* pool = NULL;
    if (sched && bytes <= KOVA_T_BYTES) {
        pool = sl_sched_platform_from_view(sched)->slab_pool;
    }
    sl_sched_platform_t* sp = sched ? sl_sched_platform_from_view(sched) : NULL;
    kova_task_slot_t* slot = sp ? sl_slot_take(sp) : NULL;
    if (sp && !slot) return NULL;
    int32_t owner_idx = -1;
    sl_task_view_t* view = NULL;
    if (pool) {
        view = sl_task_slab_alloc_raw(pool, &owner_idx);
    }
    bool from_slab = (view != NULL);
    // Reuse may change the issuing group. Release the prior physical charge
    // before admitting the next task.
    if (from_slab && view->cache_token) kova_task_block_evict(&view->cache_token);
    if (!view) {
        view = keel_task_aligned_alloc(allocation);
        if (!view) {
            if (slot) sl_slot_put(sp, slot);
            return NULL;
        }
    }
    sl_task_platform_t* platform = (void*)((char*)view + offset);
    bool linked_reuse = from_slab && (platform->live_linked != 0u);
    if (linked_reuse) {
        sl_task_reset_linked_reuse(sched, view, platform, offset);
    } else {
        /* Zero every observable field while skipping the 192B inline_frame payload
         * and preserving slab-persistent live_reg membership across recycles. */
        memset(view, 0, offset + offsetof(sl_task_platform_t, inline_frame));
        view->platform = platform; /* Keep platform pointer valid for concurrent retire_all scans. */
        memset((char*)platform + offsetof(sl_task_platform_t, inherited_cancel), 0,
               offsetof(sl_task_platform_t, live_linked) - offsetof(sl_task_platform_t, inherited_cancel));
        atomic_init(&((keel_sl_task_layout_t*)view)->mail_next, 0);
    }
    ((keel_sl_task_layout_t*)view)->sched = (uint64_t)(uintptr_t)sched;
    platform->sched_slot = slot;
    if (slot) slot->task = view;
    platform->slab_owner_idx = (int16_t)owner_idx;
    platform->slab_in_cache = 0u;
    if (!from_slab) {
        atomic_init(&platform->enum_refs, 0u);
        platform->live_linked = 0u;
        platform->live_shard = 0u;
        platform->live_pad = 0u;
        platform->live_slot_ptr = NULL;
    }
    keel_task_ctx_t* ctx = &platform->ctx;
    ctx->sched_task_view = view;
    ctx->inline_frame_enabled = 1u;
    ctx->inline_frame_in_use = 0u;
    const keel_context_frame_t* parent = keel_current_frame();
    if (parent) ctx->ctx_frame = *parent;
    /* A spawned task may outlive the spawning frame's scoped arena or ledger. */
    ctx->ctx_frame.mem_mgr = NULL;
    ctx->ctx_frame.mem_ledger = 0;
    ctx->ctx_frame.shared_write_lock_depth = 0;
    ctx->ctx_frame_ptr = &ctx->ctx_frame;
    if (linked_reuse) {
        atomic_store_explicit(&ctx->cold, NULL, memory_order_relaxed);
        atomic_store_explicit(&ctx->wait_status, 0, memory_order_relaxed);
        atomic_store_explicit(&ctx->wait_result, 0, memory_order_relaxed);
        atomic_store_explicit(&ctx->wait_phase, KEEL_SL_WAIT_IDLE, memory_order_relaxed);
        atomic_store_explicit(&ctx->canceled, 0, memory_order_relaxed);
    } else {
        atomic_init(&ctx->cold, NULL);
        atomic_init(&ctx->wait_status, 0);
        atomic_init(&ctx->wait_result, 0);
        atomic_init(&ctx->wait_phase, KEEL_SL_WAIT_IDLE);
        atomic_init(&ctx->canceled, 0);
    }
    ctx->envelope = keel_task_envelope_inherit(keel_obs_task_envelope_current());
    ctx->task_local = keel_task_local_retain(*keel_task_local_current());
    /* Only heap-owned lineage may outlive the spawning frame. */
    ctx->ctx_frame.deadline_ns = 0;
    platform->inherited_cancel = kova_task_inherit_cancel(keel_task_ambient_cancel());
    ctx->ctx_frame.cancel_state = (struct keel_cancel_state*)platform->inherited_cancel;
    if (!linked_reuse) {
        atomic_init(&platform->wake_target.claimed, 0);
        atomic_init(&platform->wake_target.gen, 0);
        atomic_init(&platform->wake_target.wait_reg_gen, 0);
        atomic_init(&platform->tw_sleep_entry, NULL);
    }
    keel_async_slab_init(&ctx->arena, KEEL_ASYNC_FRAME_LIMIT);
    view->platform = platform;
    view->slab = &ctx->arena;
    view->envelope = &ctx->envelope;
    view->causal = NULL;
    view->task_local = &ctx->task_local;
    view->wait = &ctx->wait_op;
    view->node = &ctx->wait_node;
    atomic_store_explicit(&platform->ctrl, kova_tc_pack(KOVA_TC_SCHEDULED, false, 0u, 1ULL),
                          memory_order_release);
    atomic_store_explicit(&platform->wait_mode, KOVA_WAIT_MODE_LEGACY, memory_order_release);
    return view;
}

void* kova_sl_task_alloc(size_t bytes) {
    return kova_sl_task_alloc_for_sched(NULL, bytes);
}

void kova_sl_task_release(sl_task_view_t* view) {
    kova_sched_edf_retire((keel_sl_task_layout_t*)view);
    /* Defensive drain for standalone callers that bypass scheduler completion.
     * Production paths call kova_sl_task_tw_take_locked under S_GATE and
     * kova_sl_task_tw_finish_detach outside S_GATE before reaching here. */
    uintptr_t pending = kova_sl_task_tw_take_locked(view);
    if (pending) kova_sl_task_tw_finish_detach(pending);
    sl_task_platform_t* platform = view->platform;
    keel_task_ctx_t* ctx = &platform->ctx;
    if (ctx->draining_frames || ctx->cleanup_depth)
        keel_rt_fatal_trap("task retired with active deferred cleanup");
    sl_task_unwind_cleanup(ctx, KEEL_CLEANUP_CANCEL);
    if (keel_task_ctx_has_park_cancel(ctx)) {
        void (*cancel_fn)(void*) = ctx->park_cancel_fn;
        void* cancel_arg = ctx->park_cancel_arg;
        ctx->park_cancel_fn = NULL;
        ctx->park_cancel_arg = NULL;
        cancel_fn(cancel_arg);
    }
    ctx->inline_frame_in_use = 0u;
    // Production completion paths may already have retired the arena and
    // stashed the physical cache token in view->cache_token.
    void* token = (view->slab == &ctx->arena) ? NULL : view->cache_token;
    if (platform->sched_slot && (((keel_sl_task_layout_t*)view)->sched_flags & KOVA_SCHED_SIDECAR))
        kova_task_block_cache(ctx, &token);
    keel_async_slab_destroy(&ctx->arena);
    view->cache_token = token;
    free(ctx->scopes);
    ctx->scopes = NULL;
    keel_task_envelope_release(&ctx->envelope);
    keel_task_local_release(ctx->task_local);
    ctx->task_local = NULL;
    keel_cancel_owner_release(platform->inherited_cancel);
    platform->inherited_cancel = NULL;
    keel_task_ctx_single_wait_free(ctx);
    keel_task_ctx_release_cold(ctx, false);
}

static void sl_recycle_final(sl_task_view_t* view) {
    RT053_HOOK(RT053_H_PRE_RECYCLE, view, kova_tc_gen(kova_sl_tc_load(view)));
    sl_task_platform_t* platform = view->platform;
    void* sched = (void*)(uintptr_t)((keel_sl_task_layout_t*)view)->sched;
    sl_sched_platform_t* sp = sched ? sl_sched_platform_from_view(sched) : NULL;
    sl_task_slab_pool_t* pool = sp ? sp->slab_pool : NULL;
    if (sp && platform->live_linked) {
        if (!pool) {
            kova_sl_live_reg_remove(sched, view);
        } else if (KEEL_UNLIKELY(platform->ever_atomic != 0u)) {
            /* Pair with retire_all's seq_cst enum_active++ -> load(ctrl).
             * A resumed atomic task may already have switched back to legacy. */
            atomic_thread_fence(memory_order_seq_cst);
            sl_live_task_shard_t* shard = &sp->live_shards[platform->live_shard];
            if (KEEL_UNLIKELY(atomic_load_explicit(&shard->enum_active, memory_order_acquire)))
                kova_sl_live_reg_remove(sched, view);
        }
    }
    /* Publish slot retirement only after the last slab write. The final
     * sl_reclaim_slots at scheduler teardown acquires this same gate even
     * when an attached worker pool stays alive. Never touch view after push. */
    kova_task_slot_t* slot = platform->sched_slot;
    platform->sched_slot = NULL;
    if (!pool || !sl_task_slab_free_raw(pool, view)) {
        if (view->cache_token) kova_task_block_evict(&view->cache_token);
        keel_task_aligned_free(view);
    }
    if (slot) sl_slot_put(sp, slot);
}

void kova_sl_task_recycle(sl_task_view_t* view) {
    if (!view) return;
    kova_sl_sample_end(view, false);
    sl_frame_snapshot(view->platform, true);
    kova_task_slot_t* slot = view->platform->sched_slot;
    if (!slot || atomic_fetch_sub_explicit(&slot->meta.refs, 1, memory_order_acq_rel) == 1)
        sl_recycle_final(view);
}

void kova_sl_task_free(sl_task_view_t* view) {
    if (!view) return;
    if (((keel_sl_task_layout_t*)view)->run.facts) {
        kova_execution_free(view);
        return;
    }
    kova_sl_task_release(view);
    kova_sl_task_recycle(view);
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
    if (!ctx || op != &ctx->wait_op || node != &ctx->wait_node) return NULL;
    sl_waitop_frame_t* existing = keel_task_ctx_single_wait_peek(ctx);
    if (existing && existing->owner) return NULL;
    if (bytes > sizeof(((sl_waitop_frame_t*)0)->state)) return NULL;
    sl_waitop_frame_t* sw = keel_task_ctx_single_wait_ensure(ctx);
    return sw ? sw->state : NULL;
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

static KEEL_THREAD_LOCAL uint8_t* g_sl_inline_budget_ptr;
static KEEL_THREAD_LOCAL bool* g_sl_inline_handoff_ptr;

void kova_sl_set_inline_budget(uint8_t* budget_ptr, bool* handoff_ptr) {
    g_sl_inline_budget_ptr = budget_ptr;
    g_sl_inline_handoff_ptr = handoff_ptr;
}

void kova_sl_bind_ctx(sl_task_view_t* view) {
    uint8_t* bp = g_sl_inline_budget_ptr;
    bool* hp = g_sl_inline_handoff_ptr;
    if (bp && hp && *hp) {
        ((keel_sl_task_layout_t*)view)->run.budget = *bp;
    } else {
        ((keel_sl_task_layout_t*)view)->run.budget = (uint8_t)KOVA_COOP_BUDGET_INIT;
        if (bp) *bp = (uint8_t)KOVA_COOP_BUDGET_INIT;
    }
    sl_task_platform_t* platform = view->platform;
    keel_task_ctx_t* ctx = &platform->ctx;
    /* P0 #4: Retire/reset any completed atomic timer state at the common
     * dispatch boundary before ANY coroutine body runs (including direct
     * keel_sl_park_commit(..., KEEL_SL_PARK_TIMER, ...) callers). */
    kova_latency_sample_t* sample = sl_sample(platform);
    if (sample) kova_latency_now(sample, KOVA_T6_DISPATCH);
    kova_sl_task_tw_resume_atomic(ctx);
    if (sample && (sample->flags & 1))
        kova_sl_sample_end(view, (sample->valid_mask & (1u << KOVA_T1_OBSERVED)) != 0);
    if (keel_task_ctx_has_park_cancel(ctx) && ctx->park_cancel_fn == kova_sl_io_cancel) {
        keel_sl_park_clear(ctx);
        kova_sl_task_set_wait_mode(view, KOVA_WAIT_MODE_LEGACY, 0);
    }
    platform->bound_carrier = keel_task_current_exec();
    ctx->saved_ctx = keel_sl_swap_ctx(ctx);
    if (kova_sl_channel_pending(ctx) && !kova_sl_channel_finish_atomic(view, NULL))
        keel_rt_fatal_trap("channel resumed without result");
    platform->saved_envelope = keel_task_envelope_swap(&ctx->envelope);
    if (ctx->cleanup_depth) mask_cleanup_ctx(ctx);
}

void kova_sl_unbind_ctx(sl_task_view_t* view) {
    sl_frame_snapshot(view->platform, false);
    uint8_t* bp = g_sl_inline_budget_ptr;
    if (bp) *bp = ((keel_sl_task_layout_t*)view)->run.budget;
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

/* The optional recorder must stay out of off-mode links. Read both ABIs
 * before calling user code: even a pending cleanup can release this frame. */
#if defined(__APPLE__)
#include <mach-o/dyld.h>
#include <mach-o/getsect.h>
#elif defined(_WIN32)
#include <windows.h>
#endif
static uint32_t sl_dispatch_rva(uintptr_t pc) {
    if (!pc) return 0;
#if defined(__APPLE__)
    // The runtime can itself be a dylib. Dispatch RVAs belong to the main image.
    const struct mach_header_64* image = (const void*)_dyld_get_image_header(0);
    if (!image) return 0;
    const uintptr_t base = (uintptr_t)image;
    unsigned long length = 0;
    if (!getsegmentdata(image, "__TEXT", &length) ||
        pc < base || pc - base >= length) return 0;
#elif defined(_WIN32)
    const uintptr_t base = (uintptr_t)GetModuleHandleW(NULL);
    if (!base) return 0;
    const IMAGE_NT_HEADERS* nt = (const IMAGE_NT_HEADERS*)(base + ((IMAGE_DOS_HEADER*)base)->e_lfanew);
    if (pc < base || pc - base >= nt->OptionalHeader.SizeOfImage) return 0;
#elif defined(__ELF__)
    extern char __executable_start[] __attribute__((weak));
    extern char etext[] __attribute__((weak));
    const uintptr_t base = (uintptr_t)__executable_start;
    if (!base || pc < base || pc >= (uintptr_t)etext) return 0;
#else
    const uintptr_t base = 0;
    return 0;
#endif
    return pc - base < 0x80000000u ? 0x80000000u | (uint32_t)(pc - base) : 0;
}

uint32_t kova_sl_poll_location(sl_task_view_t* view, void* handle, bool destroying) {
    if (!view || !view->platform) return 0;
    keel_task_ctx_t* ctx = &view->platform->ctx;
    uintptr_t pc = 0;
    if (ctx->is_m23_frame) {
        const keel_coro_frame_hdr_t* frame = ctx->active_frame;
        if (frame) pc = destroying ? (uintptr_t)frame->destroy_fn : (uintptr_t)frame->resume_fn;
    } else if (handle) {
        memcpy(&pc, (unsigned char*)handle + (destroying ? sizeof(pc) : 0), sizeof(pc));
    }
    return sl_dispatch_rva(pc);
}

bool kova_sl_task_is_m23(sl_task_view_t* view) {
    return view && view->platform->ctx.is_m23_frame != 0;
}

int32_t kova_sl_task_step_m23(sl_task_view_t* view) {
    keel_task_ctx_t* ctx = &view->platform->ctx;
    if (!ctx->m23_started) {
        keel_sl_init_fn_t init_fn = ctx->init_fn;
        void* init_arg = ctx->init_arg;
        void* init_out = ctx->init_out;
        ctx->park_cancel_fn = NULL;
        ctx->park_cancel_arg = NULL;
        ctx->park_deadline_ns = 0ULL;
        ctx->m23_started = 1;
        if (init_fn) {
            keel_coro_frame_hdr_t* root = init_fn(ctx, init_arg, init_out);
            if (root) {
                ctx->active_frame = root;
                ctx->frame_head = &root->async_hdr;
            }
        }
    }
    return keel_sl_trampoline_run(ctx);
}

extern bool kova_sl_scope_child_abort_unstarted(keel_sl_init_fn_t init_fn, void* raw_desc);

bool kova_sl_task_in_cleanup(sl_task_view_t* view) {
    if (!view) return false;
    const keel_task_ctx_t* ctx = &view->platform->ctx;
    return ctx->draining_frames != 0u || ctx->cleanup_depth != 0u;
}

void kova_sl_task_unwind_cleanup(sl_task_view_t* view) {
    if (!view) return;
    sl_task_unwind_cleanup(&view->platform->ctx, KEEL_CLEANUP_CANCEL);
}

int32_t kova_sl_task_cancel_m23(sl_task_view_t* view) {
    if (!view) return KEEL_POLL_READY;
    keel_task_ctx_t* ctx = &view->platform->ctx;
    const bool in_cleanup = (ctx->draining_frames != 0u || ctx->cleanup_depth != 0u);
    /* M5-BUG-1: Do NOT unwind ctx->cleanup_top before keel_sl_trampoline_cancel!
     * Active task-local/context bindings must remain live while compiler-generated
     * frame destructors execute deferred pops and dependent defers; any remaining
     * orphaned native cleanups are unwound after frame destruction returns READY. */
    if (!in_cleanup && keel_task_ctx_has_park_cancel(ctx)) {
        void (*cancel_fn)(void*) = ctx->park_cancel_fn;
        void* cancel_arg = ctx->park_cancel_arg;
        ctx->park_cancel_fn = NULL;
        ctx->park_cancel_arg = NULL;
        cancel_fn(cancel_arg);
    }
    if (!ctx->is_m23_frame) return KEEL_POLL_READY;
    if (!ctx->m23_started) {
        keel_sl_init_fn_t init_fn = ctx->init_fn;
        void* init_arg = ctx->init_arg;
        ctx->park_cancel_fn = NULL;
        ctx->park_cancel_arg = NULL;
        ctx->park_deadline_ns = 0ULL;
        ctx->m23_started = 1;
        (void)kova_sl_scope_child_abort_unstarted(init_fn, init_arg);
    }
    const int32_t status = keel_sl_trampoline_cancel(ctx);
    if (status == KEEL_POLL_PENDING) {
        if (ctx->park_kind == KEEL_SL_PARK_NONE) {
            ctx->park_kind = KEEL_SL_PARK_YIELD;
        }
        return status;
    }
    sl_task_unwind_cleanup(ctx, KEEL_CLEANUP_CANCEL);
    return status;
}

int32_t kova_sl_task_cancel_resume_m23(sl_task_view_t* view) {
    if (!view) return KEEL_POLL_READY;
    keel_task_ctx_t* ctx = &view->platform->ctx;
    const int32_t status = keel_sl_trampoline_cancel(ctx);
    if (status == KEEL_POLL_PENDING) {
        if (ctx->park_kind == KEEL_SL_PARK_NONE) {
            ctx->park_kind = KEEL_SL_PARK_YIELD;
        }
        return status;
    }
    sl_task_unwind_cleanup(ctx, KEEL_CLEANUP_CANCEL);
    return status;
}

uint32_t kova_sl_task_park_kind(sl_task_view_t* view) {
    return view ? view->platform->ctx.park_kind : KEEL_SL_PARK_NONE;
}

uint64_t kova_sl_task_park_deadline(sl_task_view_t* view) {
    if (!view) return 0;
    keel_task_ctx_t* ctx = &view->platform->ctx;
    return (!ctx->is_m23_frame || ctx->m23_started) ? ctx->park_deadline_ns : 0;
}

void kova_sl_task_clear_park(sl_task_view_t* view) {
    if (!view) return;
    keel_task_ctx_t* ctx = &view->platform->ctx;
    ctx->park_kind = KEEL_SL_PARK_NONE;
    if (!ctx->is_m23_frame || ctx->m23_started) ctx->park_deadline_ns = 0;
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
extern void kova_sl_timer_wheel_wake(void* sched, void* task, uint32_t expected_gen);

/* ============================================================
 * VT-Perf Lane C1 (R1 P1 #1): Indirect UAF-free bridge between
 * production stackless timed parks and worker timer wheels.
 *
 * Ownership:
 *   refs starts at 2: one ref for the wheel (dropped in on_reclaim)
 *   and one ref for the task (dropped on detach or wait_reclaim).
 *
 * Detach state protocol:
 *   ACTIVE -> FIRING   (wheel owner on_fire, outside S_GATE)
 *   FIRING -> DONE     (wheel owner after kova_sl_timer_wheel_wake)
 *   ACTIVE -> DETACHED (task side cancel, nonblocking under S_GATE)
 *
 * Under S_GATE, sl_detach_parked_locked ONLY attempts nonblocking
 * ACTIVE -> DETACHED so it can never ABBA-deadlock with on_fire
 * acquiring S_GATE. Outside S_GATE (complete/destroy/release),
 * kova_sl_task_tw_wait_reclaim waits for any in-flight FIRING -> DONE
 * before the task slab can ever be recycled.
 * ============================================================ */
enum {
    SL_TW_DETACH_ACTIVE   = 0u,
    SL_TW_DETACH_FIRING   = 1u,
    SL_TW_DETACH_DETACHED = 2u,
    SL_TW_DETACH_DONE     = 3u,
};

#define SL_TW_SLAB_CAP 256u
#define SL_TW_GEN_ATOMIC_BIT (1ULL << 63)

typedef struct sl_tw_sleep_entry sl_tw_sleep_entry_t;

struct sl_tw_sleep_entry {
    kova_tw_entry_t tw;
    ws_worker_t* precise_owner;
    kova_precise_ticket_t ticket;
    uintptr_t sched_handle;
    void* task_view;
    sl_tw_sleep_pool_t* pool;
    sl_tw_sleep_entry_t* free_next;
    uint64_t wake_gen; /* Legacy 32-bit gen, or (ctrl_gen | SL_TW_GEN_ATOMIC_BIT) */
    _Atomic uint32_t detach_state;
    _Atomic uint32_t refs;
};


typedef struct sl_tw_sleep_slab {
    struct sl_tw_sleep_slab* next;
    size_t count;
    sl_tw_sleep_entry_t entries[SL_TW_SLAB_CAP];
} sl_tw_sleep_slab_t;

struct sl_tw_sleep_pool {
    _Alignas(64) sl_tw_sleep_entry_t* local_free;
    sl_tw_sleep_slab_t* slabs;
    sl_tw_sleep_entry_t* remote_cursor;
    _Atomic uint64_t owner_tid;
    size_t slab_count;
    size_t total_entries;
    uint64_t alloc_hits;
    uint64_t slab_allocs;
    _Alignas(64) _Atomic(sl_tw_sleep_entry_t*) remote_free;
    _Atomic size_t outstanding;
    _Atomic uint64_t remote_frees;
    _Atomic size_t refs; /* 1 for scheduler lifetime + 1 per outstanding entry (P0 #2) */
    _Atomic bool destroyed;
};

static _Atomic uint64_t g_sl_tw_armed;
static _Atomic uint64_t g_sl_tw_fired;
static _Atomic uint64_t g_sl_tw_canceled;
static _Atomic uint64_t g_sl_tw_pool_hits;
static _Atomic uint64_t g_sl_tw_pool_slab_allocs;
static _Atomic uint64_t g_sl_tw_pool_remote_frees;
static _Atomic size_t g_sl_tw_pool_retained_bytes;
static _Atomic size_t g_sl_tw_pool_live_pools;

static void sl_tw_pool_free_final(sl_tw_sleep_pool_t* p, bool was_deferred) {
    uint64_t hits = p->alloc_hits;
    uint64_t slab_allocs = p->slab_allocs;
    uint64_t remote_frees = atomic_load_explicit(&p->remote_frees, memory_order_relaxed);
    size_t slab_bytes = p->slab_count * sizeof(sl_tw_sleep_slab_t);
    sl_tw_sleep_slab_t* slab = p->slabs;
    while (slab) {
        sl_tw_sleep_slab_t* next = slab->next;
        free(slab);
        slab = next;
    }
    /* Both free lists and the retained suffix belong to the slabs. */
    p->slabs = NULL;
    p->remote_cursor = NULL;
    p->local_free = NULL;
    atomic_store_explicit(&p->remote_free, NULL, memory_order_relaxed);
    p->slab_count = 0u;
    p->total_entries = 0u;
    if (hits) atomic_fetch_add_explicit(&g_sl_tw_pool_hits, hits, memory_order_relaxed);
    if (slab_allocs) atomic_fetch_add_explicit(&g_sl_tw_pool_slab_allocs, slab_allocs, memory_order_relaxed);
    if (remote_frees) atomic_fetch_add_explicit(&g_sl_tw_pool_remote_frees, remote_frees, memory_order_relaxed);
    if (was_deferred && slab_bytes) {
        atomic_fetch_sub_explicit(&g_sl_tw_pool_retained_bytes, slab_bytes, memory_order_relaxed);
    }
    atomic_fetch_sub_explicit(&g_sl_tw_pool_live_pools, 1u, memory_order_release);
#if defined(_WIN32)
    _aligned_free(p);
#else
    free(p);
#endif
}

static sl_tw_sleep_pool_t** sl_tw_pools_create(size_t count) {
    size_t n = count ? count : 1u;
    sl_tw_sleep_pool_t** pools = calloc(n, sizeof(*pools));
    if (!pools) return NULL;
    for (size_t i = 0; i < n; ++i) {
        void* mem = NULL;
#if defined(_WIN32)
        mem = _aligned_malloc(sizeof(sl_tw_sleep_pool_t), _Alignof(sl_tw_sleep_pool_t));
#else
        if (posix_memalign(&mem, _Alignof(sl_tw_sleep_pool_t), sizeof(sl_tw_sleep_pool_t)) != 0) mem = NULL;
#endif
        if (!mem) {
            for (size_t j = 0; j < i; ++j) sl_tw_pool_free_final(pools[j], false);
            free(pools);
            return NULL;
        }
        memset(mem, 0, sizeof(sl_tw_sleep_pool_t));
        sl_tw_sleep_pool_t* p = (sl_tw_sleep_pool_t*)mem;
        atomic_init(&p->owner_tid, 0u);
        atomic_init(&p->remote_free, NULL);
        atomic_init(&p->outstanding, 0u);
        atomic_init(&p->remote_frees, 0u);
        atomic_init(&p->refs, 1u);
        atomic_init(&p->destroyed, false);
        atomic_fetch_add_explicit(&g_sl_tw_pool_live_pools, 1u, memory_order_relaxed);
        pools[i] = p;
    }
    return pools;
}

static void sl_tw_pools_destroy(sl_tw_sleep_pool_t** pools, size_t count) {
    if (!pools) return;
    for (size_t i = 0; i < count; ++i) {
        sl_tw_sleep_pool_t* p = pools[i];
        if (!p) continue;
        size_t slab_bytes = p->slab_count * sizeof(sl_tw_sleep_slab_t);
        if (slab_bytes) {
            atomic_fetch_add_explicit(&g_sl_tw_pool_retained_bytes, slab_bytes, memory_order_relaxed);
        }
        atomic_store_explicit(&p->destroyed, true, memory_order_release);
        if (atomic_fetch_sub_explicit(&p->refs, 1u, memory_order_acq_rel) == 1u) {
            sl_tw_pool_free_final(p, true);
        }
    }
    free(pools);
}

static void sl_tw_pool_drain_remote(sl_tw_sleep_pool_t* pool) {
    if (!pool->remote_cursor)
        pool->remote_cursor = atomic_exchange_explicit(&pool->remote_free, NULL, memory_order_acq_rel);
    if (!pool->remote_cursor) return;
    uint64_t start = keel_monotonic_now_ns();
    size_t count = 0;
    do {
        sl_tw_sleep_entry_t* entry = pool->remote_cursor;
        pool->remote_cursor = entry->free_next;
        entry->free_next = pool->local_free;
        pool->local_free = entry;
    } while (pool->remote_cursor && !sl_remote_slice_done(++count, start));
}

static sl_tw_sleep_entry_t* sl_tw_sleep_alloc(sl_tw_sleep_pool_t* pool) {
    if (!pool) return NULL;
    uint64_t self_tid = kova_core_os_thread_id();
    if (atomic_load_explicit(&pool->owner_tid, memory_order_relaxed) == 0u) {
        atomic_store_explicit(&pool->owner_tid, self_tid, memory_order_release);
    }
    if (!pool->local_free) {
        sl_tw_pool_drain_remote(pool);
    }
    if (!pool->local_free) {
        sl_tw_sleep_slab_t* slab = calloc(1, sizeof(*slab));
        if (!slab) return NULL;
        slab->count = SL_TW_SLAB_CAP;
        slab->next = pool->slabs;
        pool->slabs = slab;
        ++pool->slab_count;
        pool->total_entries += SL_TW_SLAB_CAP;
        ++pool->slab_allocs;
        for (size_t i = 0; i < SL_TW_SLAB_CAP; ++i) {
            sl_tw_sleep_entry_t* slot = &slab->entries[i];
            slot->pool = pool;
            slot->free_next = pool->local_free;
            pool->local_free = slot;
        }
    } else {
        ++pool->alloc_hits;
    }
    sl_tw_sleep_entry_t* e = pool->local_free;
    pool->local_free = e->free_next;
    e->free_next = NULL;
    e->pool = pool;
    atomic_fetch_add_explicit(&pool->refs, 1u, memory_order_relaxed);
    atomic_fetch_add_explicit(&pool->outstanding, 1u, memory_order_relaxed);
    return e;
}

static void sl_tw_sleep_drop(sl_tw_sleep_entry_t* e) {
    if (!e) return;
    uint32_t prev = atomic_fetch_sub_explicit(&e->refs, 1u, memory_order_acq_rel);
    if (prev == 0u) {
        keel_rt_fatal_trap("sl_tw_sleep_entry refcount underflow");
    }
    if (prev != 1u) return;
    sl_tw_sleep_pool_t* pool = e->pool;
    if (!pool) {
        free(e);
        return;
    }
    uint64_t owner = atomic_load_explicit(&pool->owner_tid, memory_order_acquire);
    if (owner != 0u && kova_core_os_thread_id() == owner &&
        !atomic_load_explicit(&pool->destroyed, memory_order_acquire)) {
        e->free_next = pool->local_free;
        pool->local_free = e;
    } else {
        /* Push-only MPSC remote free stack: producers never dereference old_head. */
        sl_tw_sleep_entry_t* old_head = atomic_load_explicit(&pool->remote_free,
                                                             memory_order_relaxed);
        do {
            e->free_next = old_head;
        } while (!atomic_compare_exchange_weak_explicit(&pool->remote_free, &old_head, e,
                                                        memory_order_release,
                                                        memory_order_relaxed));
        atomic_fetch_add_explicit(&pool->remote_frees, 1u, memory_order_relaxed);
    }
    atomic_fetch_sub_explicit(&pool->outstanding, 1u, memory_order_release);
    /* P0 #2: Free slabs and pool metadata strictly after scheduler destroy AND
     * every outstanding entry drop have completed. */
    if (atomic_fetch_sub_explicit(&pool->refs, 1u, memory_order_acq_rel) == 1u) {
        sl_tw_pool_free_final(pool, true);
    }
}

/* Caller owns DETACH_FIRING and a scheduler registration. Stamp before
 * handing ownership to the wake path, including for wheel batches. */
static bool sl_tw_fire_atomic(sl_tw_sleep_entry_t* e) {
    uint64_t ctrl_gen = e->wake_gen & ~SL_TW_GEN_ATOMIC_BIT;
    void* task = e->task_view;
    sl_task_platform_t* p = ((sl_task_view_t*)task)->platform;
    kova_latency_sample_t* sample = sl_sample(p);
    // A direct sleep has no separate result record. Do not
    // invent settlement/publication timestamps for it.
    if (sample) kova_latency_now(sample, KOVA_T1_OBSERVED);
    int32_t wres = kova_sl_tc_wake_gen(task, ctrl_gen);
    void* cur = e;
    if (p && atomic_compare_exchange_strong_explicit(&p->tw_sleep_entry, &cur, NULL,
                                                     memory_order_acq_rel,
                                                     memory_order_acquire)) {
        sl_tw_sleep_drop(e);
    }
    atomic_store_explicit(&e->detach_state, SL_TW_DETACH_DONE, memory_order_release);
    return wres == KOVA_TC_WAKE_PUBLISH;
}

static void sl_tw_sleep_fire(kova_tw_entry_t* tw, void* raw) {
    (void)tw;
    sl_tw_sleep_entry_t* e = (sl_tw_sleep_entry_t*)raw;
    uint32_t expected = SL_TW_DETACH_ACTIVE;
    if (!atomic_compare_exchange_strong_explicit(&e->detach_state, &expected,
                                                 SL_TW_DETACH_FIRING,
                                                 memory_order_acq_rel,
                                                 memory_order_acquire)) {
        return;
    }
    void* sched = NULL;
    void* slot = kova_sl_sched_reg_acquire(e->sched_handle, &sched);
    if (slot && sched) {
        atomic_fetch_add_explicit(&g_sl_tw_fired, 1u, memory_order_relaxed);
        if ((e->wake_gen & SL_TW_GEN_ATOMIC_BIT) != 0ULL) {
            if (sl_tw_fire_atomic(e)) kova_sl_ready_publish_atomic(sched, e->task_view, true);
            kova_sl_sched_reg_release(slot);
            return;
        }
        kova_sl_timer_wheel_wake(sched, e->task_view, (uint32_t)e->wake_gen);
        kova_sl_sched_reg_release(slot);
    }
    atomic_store_explicit(&e->detach_state, SL_TW_DETACH_DONE, memory_order_release);
}

static void sl_tw_sleep_reclaim(kova_tw_entry_t* tw, void* raw) {
    (void)tw;
    sl_tw_sleep_drop((sl_tw_sleep_entry_t*)raw);
}

/* Wave 3: Batched WakeList[32] timer expiration callback.
 * Acquires sched_reg ONCE per same-scheduler batch, wakes atomic tasks with ZERO
 * S_GATE locks, clears tw_sleep_entry + marks DONE before publishing, and issues
 * ONE batched deque submit + at most ONE idle notification per 32-entry batch! */
static void kova_sl_tw_fire_batch(kova_tw_entry_t** entries, size_t count) {
    sl_tw_sleep_entry_t* active[KOVA_TW_WAKE_BATCH_CAP];
    size_t active_n = 0;
    for (size_t i = 0; i < count; ++i) {
        kova_tw_entry_t* tw = entries[i];
        if (tw->on_fire != sl_tw_sleep_fire) {
            if (tw->on_fire) tw->on_fire(tw, tw->arg);
            continue;
        }
        sl_tw_sleep_entry_t* e = (sl_tw_sleep_entry_t*)tw->arg;
        uint32_t expected = SL_TW_DETACH_ACTIVE;
        if (atomic_compare_exchange_strong_explicit(&e->detach_state, &expected,
                                                    SL_TW_DETACH_FIRING,
                                                    memory_order_acq_rel,
                                                    memory_order_acquire)) {
            active[active_n++] = e;
        }
    }
    if (!active_n) return;

    uint64_t total_fired = 0;
    bool handled[KOVA_TW_WAKE_BATCH_CAP];
    memset(handled, 0, active_n * sizeof(bool));

    for (size_t i = 0; i < active_n; ++i) {
        if (handled[i]) continue;
        uintptr_t group_handle = active[i]->sched_handle;
        void* sched = NULL;
        void* slot = kova_sl_sched_reg_acquire(group_handle, &sched);
        if (!slot || !sched) {
            for (size_t j = i; j < active_n; ++j) {
                if (!handled[j] && active[j]->sched_handle == group_handle) {
                    handled[j] = true;
                    atomic_store_explicit(&active[j]->detach_state, SL_TW_DETACH_DONE,
                                          memory_order_release);
                }
            }
            if (slot) kova_sl_sched_reg_release(slot);
            continue;
        }
        void* pub_tasks[KOVA_TW_WAKE_BATCH_CAP];
        size_t pub_n = 0;
        for (size_t j = i; j < active_n; ++j) {
            if (handled[j] || active[j]->sched_handle != group_handle) continue;
            handled[j] = true;
            sl_tw_sleep_entry_t* e = active[j];
            ++total_fired;
            if ((e->wake_gen & SL_TW_GEN_ATOMIC_BIT) != 0ULL) {
                if (sl_tw_fire_atomic(e)) pub_tasks[pub_n++] = e->task_view;
            } else {
                kova_sl_timer_wheel_wake(sched, e->task_view, (uint32_t)e->wake_gen);
                atomic_store_explicit(&e->detach_state, SL_TW_DETACH_DONE, memory_order_release);
            }
        }
        if (pub_n) {
            kova_sl_ready_publish_batch_atomic(sched, pub_tasks, pub_n);
        }
        kova_sl_sched_reg_release(slot);
    }
    if (total_fired) {
        atomic_fetch_add_explicit(&g_sl_tw_fired, total_fired, memory_order_relaxed);
    }
}

static void sl_tw_atomic_cancel_cb(void* raw_task) {
    void* task = raw_task;
    if (!task) return;
    uint64_t gen = kova_sl_task_get_active_gen(task);
    uintptr_t pending = kova_sl_task_tw_take_locked(task);
    if (pending) kova_sl_task_tw_finish_detach(pending);
    if (gen != 0ULL) {
        kova_sl_wait_wake_ctrl(task, gen, 0);
    }
}

void kova_sl_task_tw_resume_atomic(keel_task_ctx_t* ctx) {
    if (!ctx || !ctx->sched_task_view) return;
    void* task = ctx->sched_task_view;
    sl_task_platform_t* p = ((sl_task_view_t*)task)->platform;
    if (!p) return;
    if (atomic_load_explicit(&p->wait_mode, memory_order_acquire) != KOVA_WAIT_MODE_ATOMIC ||
        !keel_task_ctx_has_park_cancel(ctx) ||
        ctx->park_cancel_fn != sl_tw_atomic_cancel_cb) {
        return;
    }
    kova_sl_tc_drain_leases(task);
    if (atomic_load_explicit(&p->tw_sleep_entry, memory_order_acquire) != NULL) {
        uintptr_t pending = kova_sl_task_tw_take_locked(task);
        if (pending) kova_sl_task_tw_finish_detach(pending);
    }
    ctx->park_cancel_fn = NULL;
    ctx->park_cancel_arg = NULL;
    kova_sl_task_set_wait_mode(task, KOVA_WAIT_MODE_LEGACY, 0ULL);
}

static void sl_timer_register(kova_timer_wheel_t* tw, sl_tw_sleep_entry_t* e,
                              uint64_t deadline, uint64_t now) {
    ws_worker_t* w = kova_sched_active_worker();
    e->precise_owner = NULL;
    if (w && w->timer_wheel == tw && w->precise.items &&
        kova_precise_arm(w, &e->tw, deadline, now, false, &e->ticket) == KEEL_IO_OK) {
        e->precise_owner = w;
        return;
    }
    // Ordinary sleep remains available on coarse PALs and at capacity.
    kova_timer_wheel_insert_owner(tw, &e->tw, deadline, now);
}

static bool sl_timer_cancel(sl_tw_sleep_entry_t* e) {
    return e->precise_owner ? kova_precise_cancel(e->precise_owner, e->ticket)
                            : kova_timer_wheel_cancel(&e->tw);
}

bool kova_sl_task_tw_arm(void* sched, void* task, uint64_t deadline_ns) {
    if (!sched || !task || !deadline_ns) return false;
    keel_sl_task_layout_t* t_check = (keel_sl_task_layout_t*)task;
    sl_task_platform_t* p_check = sl_task_platform_of((sl_task_view_t*)task);
    /* R2 P0 #1: Keep active cleanup/shutdown sleeps on S_TIMERS rather than
     * the worker timer wheel so registry close can never drop their wakeup. */
    if ((p_check && (p_check->ctx.draining_frames != 0u ||
                     p_check->ctx.cleanup_depth != 0u ||
                     atomic_load_explicit(&p_check->force_destroy, memory_order_acquire) != 0u)) ||
        atomic_load_explicit(&t_check->run.destroying, memory_order_acquire) != 0u) {
        return false;
    }
    sl_sched_view_t* sv = (sl_sched_view_t*)sched;
    if (!sv->pool || kova_ws_has_sysmon(sv->pool)) return false;
    uintptr_t sched_handle = kova_sl_sched_handle(sched);
    if (!sched_handle) return false;
    int64_t widx = kova_ws_physical_worker_index(sv->pool);
    if (widx < 0) return false;
    kova_timer_wheel_t* tw = kova_ws_worker_timer_wheel(sv->pool, (size_t)widx);
    if (!tw) return false;
    if (!tw->on_fire_batch) tw->on_fire_batch = kova_sl_tw_fire_batch;
    uint64_t now = keel_monotonic_now_ns();
    if (deadline_ns <= now) return false;
    uint64_t delta = deadline_ns - now;
    if (delta > KOVA_TW_HORIZON_NS) return false;
    sl_task_view_t* view = (sl_task_view_t*)task;
    sl_task_platform_t* p = view->platform;
    if (!p || atomic_load_explicit(&p->tw_sleep_entry, memory_order_acquire) != NULL)
        return false;
    uint32_t gen = atomic_load_explicit(&((keel_sl_task_layout_t*)task)->run.obs_wait_gen,
                                        memory_order_acquire);
    if (gen == 0u) return false;
    sl_sched_platform_t* sp = sl_sched_platform_from_view(sched);
    if (!sp->tw_pools || (size_t)widx >= sp->tw_pool_count || !sp->tw_pools[widx]) return false;
    sl_tw_sleep_entry_t* e = sl_tw_sleep_alloc(sp->tw_pools[widx]);
    if (!e) return false;
    e->tw = (kova_tw_entry_t){0};
    e->tw.on_fire = sl_tw_sleep_fire;
    e->tw.on_reclaim = sl_tw_sleep_reclaim;
    e->tw.arg = e;
    e->sched_handle = sched_handle;
    e->task_view = task;
    e->wake_gen = (uint64_t)gen;
    atomic_init(&e->detach_state, SL_TW_DETACH_ACTIVE);
    atomic_init(&e->refs, 2u);
    sl_timer_register(tw, e, deadline_ns, now);
    atomic_store_explicit(&p->tw_sleep_entry, e, memory_order_release);
    ((keel_sl_task_layout_t*)task)->deadline = deadline_ns;
    atomic_fetch_add_explicit(&g_sl_tw_armed, 1u, memory_order_relaxed);
    return true;
}

bool kova_sl_task_tw_has_entry(void* task) {
    if (!task) return false;
    sl_task_platform_t* p = ((sl_task_view_t*)task)->platform;
    return p && atomic_load_explicit(&p->tw_sleep_entry, memory_order_acquire) != NULL;
}

#define SL_TW_CLAIMED_SENTINEL ((void*)(uintptr_t)1)

/* Strictly called under S_GATE (nonblocking)! Uses SL_TW_CLAIMED_SENTINEL to
 * acquire exclusive transient ownership of p->tw_sleep_entry so legacy detach
 * and atomic abort/take can NEVER double-drop the task-side reference.
 * Leaves an in-flight FIRING entry restored for take_locked/finish_detach. */
bool kova_sl_task_tw_detach_locked(void* task) {
    if (!task) return false;
    sl_task_platform_t* p = sl_task_platform_of((sl_task_view_t*)task);
    if (!p) return false;
    for (;;) {
        void* raw = atomic_load_explicit(&p->tw_sleep_entry, memory_order_acquire);
        if (!raw || raw == SL_TW_CLAIMED_SENTINEL) return false;
        if (!atomic_compare_exchange_weak_explicit(&p->tw_sleep_entry, &raw,
                                                   SL_TW_CLAIMED_SENTINEL,
                                                   memory_order_acq_rel,
                                                   memory_order_acquire)) {
            continue;
        }
        sl_tw_sleep_entry_t* e = (sl_tw_sleep_entry_t*)raw;
        uint32_t expected = SL_TW_DETACH_ACTIVE;
        if (atomic_compare_exchange_strong_explicit(&e->detach_state, &expected,
                                                    SL_TW_DETACH_DETACHED,
                                                    memory_order_acq_rel,
                                                    memory_order_acquire)) {
            uint64_t wake_gen = e->wake_gen;
            atomic_store_explicit(&p->tw_sleep_entry, NULL, memory_order_release);
            if (sl_timer_cancel(e)) {
                atomic_fetch_add_explicit(&g_sl_tw_canceled, 1u, memory_order_relaxed);
            }
            sl_tw_sleep_drop(e);
            /* P0 #1: If a legacy S_GATE cancel detached an atomic-mode timer,
             * wake the task through the atomic control protocol so it can never
             * stay stranded in KOVA_TC_PARKED. */
            if ((wake_gen & SL_TW_GEN_ATOMIC_BIT) != 0ULL) {
                kova_sl_wait_wake_ctrl(task, wake_gen & ~SL_TW_GEN_ATOMIC_BIT, 0);
            }
            return true;
        }
        if (expected == SL_TW_DETACH_DONE) {
            atomic_store_explicit(&p->tw_sleep_entry, NULL, memory_order_release);
            sl_tw_sleep_drop(e);
            return true;
        }
        if (expected == SL_TW_DETACH_FIRING) {
            atomic_store_explicit(&p->tw_sleep_entry, e, memory_order_release);
            return false;
        }
        keel_rt_fatal_trap("duplicate timer entry detach in detach_locked");
        return false;
    }
}

/* Atomically claims sole permanent ownership of the task-side ref (spinning
 * briefly if detach_locked transiently holds SL_TW_CLAIMED_SENTINEL):
 * ACTIVE/DONE are dropped immediately and return 0; FIRING returns the handle
 * so the caller waits outside S_GATE via kova_sl_task_tw_finish_detach. */
uintptr_t kova_sl_task_tw_take_locked(void* task) {
    if (!task) return 0u;
    sl_task_platform_t* p = sl_task_platform_of((sl_task_view_t*)task);
    if (!p) return 0u;
    for (;;) {
        void* raw = atomic_load_explicit(&p->tw_sleep_entry, memory_order_acquire);
        if (!raw) return 0u;
        if (raw == SL_TW_CLAIMED_SENTINEL) {
            keel_wait_spin_pause();
            continue;
        }
        if (!atomic_compare_exchange_weak_explicit(&p->tw_sleep_entry, &raw, NULL,
                                                   memory_order_acq_rel,
                                                   memory_order_acquire)) {
            continue;
        }
        sl_tw_sleep_entry_t* e = (sl_tw_sleep_entry_t*)raw;
        uint32_t expected = SL_TW_DETACH_ACTIVE;
        if (atomic_compare_exchange_strong_explicit(&e->detach_state, &expected,
                                                    SL_TW_DETACH_DETACHED,
                                                    memory_order_acq_rel,
                                                    memory_order_acquire)) {
            if (sl_timer_cancel(e)) {
                atomic_fetch_add_explicit(&g_sl_tw_canceled, 1u, memory_order_relaxed);
            }
            sl_tw_sleep_drop(e);
            return 0u;
        }
        if (expected == SL_TW_DETACH_DONE) {
            sl_tw_sleep_drop(e);
            return 0u;
        }
        if (expected == SL_TW_DETACH_FIRING) {
            return (uintptr_t)e;
        }
        keel_rt_fatal_trap("duplicate timer entry detach in take_locked");
        return 0u;
    }
}

/* Strictly called OUTSIDE S_GATE after kova_sl_task_tw_take_locked. */
void kova_sl_task_tw_finish_detach(uintptr_t pending) {
    if (!pending) return;
    sl_tw_sleep_entry_t* e = (sl_tw_sleep_entry_t*)pending;
    while (atomic_load_explicit(&e->detach_state, memory_order_acquire) ==
           SL_TW_DETACH_FIRING) {
        keel_wait_spin_pause();
    }
    sl_tw_sleep_drop(e);
}

/* Test-only helper: arms a real pooled sl_tw_sleep_entry_t (refs=2) onto tw
 * so unit tests can deterministically race detach_locked / take_locked / tick. */
bool kova_sl_task_tw_test_arm(void* sched, void* task, kova_timer_wheel_t* tw,
                              uint64_t deadline_ns, bool atomic_mode) {
    if (!sched || !task || !tw) return false;
    sl_sched_platform_t* sp = sl_sched_platform_from_view(sched);
    if (!sp->tw_pools || !sp->tw_pools[0]) return false;
    uintptr_t sched_handle = kova_sl_sched_handle(sched);
    if (!sched_handle) return false;
    sl_task_platform_t* p = sl_task_platform_of((sl_task_view_t*)task);
    if (!p || atomic_load_explicit(&p->tw_sleep_entry, memory_order_acquire) != NULL) return false;
    if (!tw->on_fire_batch) tw->on_fire_batch = kova_sl_tw_fire_batch;
    sl_tw_sleep_entry_t* e = sl_tw_sleep_alloc(sp->tw_pools[0]);
    if (!e) return false;
    uint64_t now = keel_monotonic_now_ns();
    e->tw = (kova_tw_entry_t){0};
    e->tw.on_fire = sl_tw_sleep_fire;
    e->tw.on_reclaim = sl_tw_sleep_reclaim;
    e->tw.arg = e;
    e->sched_handle = sched_handle;
    e->task_view = task;
    e->wake_gen = atomic_mode ? (1ULL | SL_TW_GEN_ATOMIC_BIT) : 1ULL;
    atomic_init(&e->detach_state, SL_TW_DETACH_ACTIVE);
    atomic_init(&e->refs, 2u);
    sl_timer_register(tw, e, deadline_ns, now);
    atomic_store_explicit(&p->tw_sleep_entry, e, memory_order_release);
    if (atomic_mode) {
        kova_sl_task_set_wait_mode(task, KOVA_WAIT_MODE_ATOMIC, 1ULL);
    }
    return true;
}

void kova_sl_tw_stats_read(uint64_t* armed, uint64_t* fired, uint64_t* canceled) {
    if (armed) *armed = atomic_load_explicit(&g_sl_tw_armed, memory_order_relaxed);
    if (fired) *fired = atomic_load_explicit(&g_sl_tw_fired, memory_order_relaxed);
    if (canceled) *canceled = atomic_load_explicit(&g_sl_tw_canceled, memory_order_relaxed);
}

void kova_sl_tw_stats_reset(void) {
    atomic_store_explicit(&g_sl_tw_armed, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_sl_tw_fired, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_sl_tw_canceled, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_sl_tw_pool_hits, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_sl_tw_pool_slab_allocs, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_sl_tw_pool_remote_frees, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_sl_tw_pool_retained_bytes, 0u, memory_order_relaxed);
}

void kova_sl_tw_pool_stats_read(uint64_t* hits, uint64_t* slab_allocs,
                                uint64_t* remote_frees, size_t* retained_bytes) {
    if (hits) *hits = atomic_load_explicit(&g_sl_tw_pool_hits, memory_order_relaxed);
    if (slab_allocs) *slab_allocs = atomic_load_explicit(&g_sl_tw_pool_slab_allocs, memory_order_relaxed);
    if (remote_frees) *remote_frees = atomic_load_explicit(&g_sl_tw_pool_remote_frees, memory_order_relaxed);
    if (retained_bytes) *retained_bytes = atomic_load_explicit(&g_sl_tw_pool_retained_bytes, memory_order_relaxed);
}

size_t kova_sl_tw_pool_live_count(void) {
    return atomic_load_explicit(&g_sl_tw_pool_live_pools, memory_order_acquire);
}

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
    return sl_next_nonzero_gen(&view->platform->wake_target.wait_reg_gen);
}

uint32_t kova_sl_task_begin_wait_gen_task(sl_task_view_t* view) {
    if (!view || !view->platform) return 0u;
    return sl_next_nonzero_gen(&view->platform->wake_target.wait_reg_gen);
}

void kova_sl_task_invalidate_wait_gen(keel_task_ctx_t* ctx, uint32_t expected_gen) {
    if (!ctx || !ctx->sched_task_view || expected_gen == 0u) return;
    sl_task_view_t* view = (sl_task_view_t*)ctx->sched_task_view;
    uint32_t next = expected_gen + 1u;
    if (next == 0u) next = 1u;
    (void)atomic_compare_exchange_strong_explicit(&view->platform->wake_target.wait_reg_gen,
                                                  &expected_gen, next,
                                                  memory_order_acq_rel,
                                                  memory_order_relaxed);
}

uint32_t kova_sl_task_wait_gen(sl_task_view_t* view) {
    return view && view->platform
        ? atomic_load_explicit(&view->platform->wake_target.wait_reg_gen, memory_order_acquire)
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
    sl_task_platform_t* plat = (sl_task_platform_t*)((char*)wake - offsetof(sl_task_platform_t, wake_target));
    sl_task_view_t* view = (sl_task_view_t*)((char*)plat - KEEL_TASK_PLATFORM_OFFSET(KOVA_T_BYTES));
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
    keel_sl_sync_wait_release((keel_sl_sync_wait_t*)(void*)target);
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
    keel_sl_sync_wait_t* sw = atomic_load_explicit(&ctx->sync_wait, memory_order_acquire);
    if (sw) {
        return (keel_carrier_waker_t){(keel_wake_target_t*)sw, &g_sync_wait_ops};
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

extern void kova_pgo_slow_event(uint32_t field, uint64_t amount);
void kova_sl_perf_suspend(void) {
    keel_perf_count(KEEL_PERF_stackless_suspends, 1);
    kova_pgo_slow_event(3, 1);
}
void kova_sl_perf_fallback(void) {
    keel_perf_count(KEEL_PERF_stackless_fallbacks, 1);
    kova_pgo_slow_event(4, 1);
}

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
    atomic_init(&view->admission, 0);
    atomic_init(&view->cleanup_failure, 0);
    atomic_init(&view->offloads, 0);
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

/* Lock-free generation-protected manager slot table. Hot-path handle lookup,
 * acquire, and release never take a process-wide spinlock or per-manager mutex.
 * Slots are cache-line padded so unrelated managers never false-share. */
#define VT_MGR_SLOT_BITS        16u
#define VT_MGR_MAX_SLOTS        (1u << VT_MGR_SLOT_BITS)
#define VT_MGR_BLOCK_SLOTS      64u
#define VT_MGR_MAX_BLOCKS       (VT_MGR_MAX_SLOTS / VT_MGR_BLOCK_SLOTS)
#define VT_MGR_REF_MASK         0x1FFFFFFFULL
#define VT_MGR_OPEN_BIT         (1ULL << 29)
#define VT_MGR_REG_BIT          (1ULL << 30)
#define VT_MGR_GEN_SHIFT        32u
#define VT_MGR_MAX_GEN          0x7FFFFFFEULL
#define VT_MGR_HANDLE_GEN_SHIFT VT_MGR_SLOT_BITS
#define VT_MGR_HANDLE_IDX_MASK  ((uint64_t)(VT_MGR_MAX_SLOTS - 1u))

typedef struct {
    _Alignas(64) _Atomic uint64_t state;
    _Atomic(void*) manager;
} vt_mgr_reg_slot_t;

_Static_assert(sizeof(vt_mgr_reg_slot_t) == 64, "manager registry slot cacheline stride");

typedef struct {
    vt_mgr_reg_slot_t slots[VT_MGR_BLOCK_SLOTS];
} vt_mgr_reg_block_t;

static _Atomic uint32_t g_vt_mgr_reg_gate;
static _Atomic uint32_t g_vt_mgr_reg_count;
static _Atomic(vt_mgr_reg_block_t*) g_vt_mgr_reg_blocks[VT_MGR_MAX_BLOCKS];

static void vt_mgr_reg_lock(void) {
    while (atomic_exchange_explicit(&g_vt_mgr_reg_gate, 1u, memory_order_acq_rel) != 0u) {
        while (atomic_load_explicit(&g_vt_mgr_reg_gate, memory_order_relaxed) != 0u) {
            keel_wait_spin_yield();
        }
    }
}

static void vt_mgr_reg_unlock(void) {
    atomic_store_explicit(&g_vt_mgr_reg_gate, 0u, memory_order_release);
}

static vt_mgr_reg_slot_t* vt_mgr_reg_lookup_handle(int64_t handle, uint64_t* out_gen) {
    if (handle <= 0) return NULL;
    uint64_t raw = (uint64_t)handle;
    uint64_t enc_idx = raw & VT_MGR_HANDLE_IDX_MASK;
    uint64_t gen = raw >> VT_MGR_HANDLE_GEN_SHIFT;
    if (enc_idx == 0ULL || gen == 0ULL || gen > VT_MGR_MAX_GEN) return NULL;
    uint32_t idx = (uint32_t)(enc_idx - 1ULL);
    if (idx >= atomic_load_explicit(&g_vt_mgr_reg_count, memory_order_acquire)) return NULL;
    vt_mgr_reg_block_t* block = atomic_load_explicit(
        &g_vt_mgr_reg_blocks[idx / VT_MGR_BLOCK_SLOTS], memory_order_acquire);
    if (!block) return NULL;
    if (out_gen) *out_gen = gen;
    return &block->slots[idx % VT_MGR_BLOCK_SLOTS];
}

int64_t kova_vt_mgr_reg_insert(void* manager) {
    if (!manager) return 0;
    vt_mgr_reg_lock();
    uint32_t count = atomic_load_explicit(&g_vt_mgr_reg_count, memory_order_relaxed);
    for (uint32_t idx = 0u; idx < VT_MGR_MAX_SLOTS - 1u; ++idx) {
        uint32_t blk_idx = idx / VT_MGR_BLOCK_SLOTS;
        uint32_t slot_idx = idx % VT_MGR_BLOCK_SLOTS;
        vt_mgr_reg_block_t* block = atomic_load_explicit(
            &g_vt_mgr_reg_blocks[blk_idx], memory_order_relaxed);
        if (!block) {
            block = (vt_mgr_reg_block_t*)sl_aligned_alloc_zero(
                _Alignof(vt_mgr_reg_slot_t), sizeof(vt_mgr_reg_block_t));
            if (!block) {
                vt_mgr_reg_unlock();
                return 0;
            }
            atomic_store_explicit(&g_vt_mgr_reg_blocks[blk_idx], block, memory_order_release);
        }
        vt_mgr_reg_slot_t* slot = &block->slots[slot_idx];
        uint64_t cur = atomic_load_explicit(&slot->state, memory_order_acquire);
        uint64_t cur_gen = cur >> VT_MGR_GEN_SHIFT;
        if (atomic_load_explicit(&slot->manager, memory_order_relaxed) == NULL &&
            (cur & (VT_MGR_REG_BIT | VT_MGR_OPEN_BIT | VT_MGR_REF_MASK)) == 0ULL &&
            cur_gen < VT_MGR_MAX_GEN) {
            uint64_t next_gen = cur_gen + 1ULL;
            int64_t handle = (int64_t)((next_gen << VT_MGR_HANDLE_GEN_SHIFT) |
                                       (uint64_t)(idx + 1u));
            ((sl_manager_view_t*)manager)->id = handle;
            atomic_store_explicit(&slot->manager, manager, memory_order_release);
            atomic_store_explicit(&slot->state,
                                  (next_gen << VT_MGR_GEN_SHIFT) | VT_MGR_REG_BIT | VT_MGR_OPEN_BIT,
                                  memory_order_release);
            if (idx + 1u > count) {
                atomic_store_explicit(&g_vt_mgr_reg_count, idx + 1u, memory_order_release);
            }
            vt_mgr_reg_unlock();
            return handle;
        }
    }
    vt_mgr_reg_unlock();
    return 0;
}

static void* vt_mgr_reg_acquire_with_mask(int64_t handle, uint64_t required_bits) {
    uint64_t gen = 0;
    vt_mgr_reg_slot_t* slot = vt_mgr_reg_lookup_handle(handle, &gen);
    if (!slot) return NULL;
    uint64_t cur = atomic_load_explicit(&slot->state, memory_order_acquire);
    for (;;) {
        if ((cur >> VT_MGR_GEN_SHIFT) != gen) return NULL;
        if ((cur & required_bits) != required_bits) return NULL;
        if ((cur & VT_MGR_REF_MASK) >= VT_MGR_REF_MASK) return NULL;
        if (atomic_compare_exchange_weak_explicit(&slot->state, &cur, cur + 1ULL,
                                                  memory_order_acq_rel,
                                                  memory_order_acquire)) {
            void* manager = atomic_load_explicit(&slot->manager, memory_order_acquire);
            if (!manager) {
                atomic_fetch_sub_explicit(&slot->state, 1ULL, memory_order_release);
                return NULL;
            }
            return manager;
        }
    }
}

void* kova_vt_mgr_reg_acquire(int64_t handle) {
    return vt_mgr_reg_acquire_with_mask(handle, VT_MGR_REG_BIT | VT_MGR_OPEN_BIT);
}

void* kova_vt_mgr_reg_acquire_registered(int64_t handle) {
    return vt_mgr_reg_acquire_with_mask(handle, VT_MGR_REG_BIT);
}

void kova_vt_mgr_reg_release(int64_t handle) {
    uint64_t gen = 0;
    vt_mgr_reg_slot_t* slot = vt_mgr_reg_lookup_handle(handle, &gen);
    if (!slot) return;
    atomic_fetch_sub_explicit(&slot->state, 1ULL, memory_order_release);
}

bool kova_vt_mgr_reg_begin_retire(int64_t handle) {
    uint64_t gen = 0;
    vt_mgr_reg_slot_t* slot = vt_mgr_reg_lookup_handle(handle, &gen);
    if (!slot) return false;
    uint64_t cur = atomic_load_explicit(&slot->state, memory_order_acquire);
    for (;;) {
        if ((cur >> VT_MGR_GEN_SHIFT) != gen) return false;
        if ((cur & (VT_MGR_REG_BIT | VT_MGR_OPEN_BIT)) != (VT_MGR_REG_BIT | VT_MGR_OPEN_BIT)) {
            return false;
        }
        if (atomic_compare_exchange_weak_explicit(&slot->state, &cur, cur & ~VT_MGR_OPEN_BIT,
                                                  memory_order_acq_rel,
                                                  memory_order_acquire)) {
            return true;
        }
    }
}

bool kova_vt_mgr_reg_is_quiet(int64_t handle) {
    uint64_t gen = 0;
    vt_mgr_reg_slot_t* slot = vt_mgr_reg_lookup_handle(handle, &gen);
    if (!slot) return true;
    uint64_t cur = atomic_load_explicit(&slot->state, memory_order_acquire);
    if ((cur >> VT_MGR_GEN_SHIFT) != gen) return true;
    return (cur & VT_MGR_REF_MASK) == 0ULL;
}

bool kova_vt_mgr_reg_is_registered(int64_t handle) {
    uint64_t gen = 0;
    vt_mgr_reg_slot_t* slot = vt_mgr_reg_lookup_handle(handle, &gen);
    if (!slot) return false;
    uint64_t cur = atomic_load_explicit(&slot->state, memory_order_acquire);
    return (cur >> VT_MGR_GEN_SHIFT) == gen && (cur & VT_MGR_REG_BIT) != 0ULL;
}

bool kova_vt_mgr_reg_is_retired(int64_t handle) {
    uint64_t gen = 0;
    vt_mgr_reg_slot_t* slot = vt_mgr_reg_lookup_handle(handle, &gen);
    if (!slot) return false;
    uint64_t cur = atomic_load_explicit(&slot->state, memory_order_acquire);
    uint64_t cur_gen = cur >> VT_MGR_GEN_SHIFT;
    if (cur_gen < gen) return false;
    return cur_gen > gen || (cur & VT_MGR_REG_BIT) == 0ULL;
}

void kova_vt_mgr_reg_unlink(int64_t handle) {
    uint64_t gen = 0;
    vt_mgr_reg_slot_t* slot = vt_mgr_reg_lookup_handle(handle, &gen);
    if (!slot) return;
    atomic_fetch_and_explicit(&slot->state, ~VT_MGR_REG_BIT, memory_order_acq_rel);
    while ((atomic_load_explicit(&slot->state, memory_order_acquire) & VT_MGR_REF_MASK) != 0ULL) {
        keel_wait_spin_yield();
    }
    vt_mgr_reg_lock();
    atomic_store_explicit(&slot->manager, NULL, memory_order_release);
    atomic_store_explicit(&slot->state, gen << VT_MGR_GEN_SHIFT, memory_order_release);
    vt_mgr_reg_unlock();
}

void kova_vthread_stackful_stats(void* sched, bool isolated, keel_task_stats_t* out) {
    *out = isolated ? keel_ws_sched_stats(sched) : keel_local_sched_stats(sched);
}

bool kova_vthread_stackful_quiescent(void* sched, bool isolated) {
    if (!sched) return true;
    keel_quiescence_t q = isolated
        ? keel_ws_sched_why_not_quiescent(sched, NULL, 0)
        : keel_local_sched_why_not_quiescent(sched, NULL, 0);
    return q.active_tasks == 0 && q.in_flight_wakes == 0;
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

/* ============================================================
 * Wave 2: 64-bit Atomic Task Control Word, Sharded Live-Task
 * Registry, and S_GATE-Free Park/Wake/Cancel Bridge
 * ============================================================ */

static _Atomic bool g_w2_stats_enabled;
static _Atomic uint64_t g_w2_gate_park;
static _Atomic uint64_t g_w2_gate_wake;
static _Atomic uint64_t g_w2_gate_resume_drain;
static _Atomic uint64_t g_w2_tc_park_atomic;
static _Atomic uint64_t g_w2_tc_wake_atomic;
static _Atomic uint64_t g_w2_tc_early_notified;
static _Atomic uint64_t g_w2_tc_ready_held;
static _Atomic uint64_t g_w2_tc_cancel_leases;
static _Atomic uint64_t g_w2_tc_cancel_overflows;
static _Atomic uint64_t g_w2_tc_stale_wakes;
static _Atomic uint64_t g_w2_tc_gen_exhaustions;
static _Atomic uint64_t g_w2_live_reg_inserts;
static _Atomic uint64_t g_w2_live_reg_removes;
static _Atomic uint64_t g_w2_chan1_fast_hits;
static _Atomic uint64_t g_w2_chan1_compact_parks;
static _Atomic uint64_t g_w2_chan1_direct_handoffs;
static _Atomic uint64_t g_w2_chan1_generic_waits;
static _Atomic uint64_t g_w2_lifo_inline_dispatches;
static _Atomic uint64_t g_w2_lifo_evictions;

#define W2_INC(counter)                                                                  \
    do {                                                                                 \
        if (KEEL_UNLIKELY(atomic_load_explicit(&g_w2_stats_enabled,                      \
                                               memory_order_relaxed))) {                 \
            atomic_fetch_add_explicit(&(counter), 1u, memory_order_relaxed);             \
        }                                                                                \
    } while (0)

void kova_sl_wave2_stats_enable(bool enabled) {
    atomic_store_explicit(&g_w2_stats_enabled, enabled, memory_order_release);
}

void kova_sl_wave2_stats_reset(void) {
    atomic_store_explicit(&g_w2_stats_enabled, true, memory_order_release);
    atomic_store_explicit(&g_w2_gate_park, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_w2_gate_wake, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_w2_gate_resume_drain, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_w2_tc_park_atomic, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_w2_tc_wake_atomic, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_w2_tc_early_notified, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_w2_tc_ready_held, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_w2_tc_cancel_leases, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_w2_tc_cancel_overflows, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_w2_tc_stale_wakes, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_w2_tc_gen_exhaustions, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_w2_live_reg_inserts, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_w2_live_reg_removes, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_w2_chan1_fast_hits, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_w2_chan1_compact_parks, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_w2_chan1_direct_handoffs, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_w2_chan1_generic_waits, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_w2_lifo_inline_dispatches, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_w2_lifo_evictions, 0u, memory_order_relaxed);
}

void kova_sl_wave2_stats_read(kova_sl_wave2_stats_t* out) {
    if (!out) return;
    *out = (kova_sl_wave2_stats_t){
        .sched_gate_park = atomic_load_explicit(&g_w2_gate_park, memory_order_relaxed),
        .sched_gate_wake = atomic_load_explicit(&g_w2_gate_wake, memory_order_relaxed),
        .sched_gate_resume_drain = atomic_load_explicit(&g_w2_gate_resume_drain, memory_order_relaxed),
        .tc_park_atomic = atomic_load_explicit(&g_w2_tc_park_atomic, memory_order_relaxed),
        .tc_wake_atomic = atomic_load_explicit(&g_w2_tc_wake_atomic, memory_order_relaxed),
        .tc_early_notified = atomic_load_explicit(&g_w2_tc_early_notified, memory_order_relaxed),
        .tc_ready_held = atomic_load_explicit(&g_w2_tc_ready_held, memory_order_relaxed),
        .tc_cancel_leases = atomic_load_explicit(&g_w2_tc_cancel_leases, memory_order_relaxed),
        .tc_cancel_overflows = atomic_load_explicit(&g_w2_tc_cancel_overflows, memory_order_relaxed),
        .tc_stale_wakes = atomic_load_explicit(&g_w2_tc_stale_wakes, memory_order_relaxed),
        .tc_gen_exhaustions = atomic_load_explicit(&g_w2_tc_gen_exhaustions, memory_order_relaxed),
        .live_reg_inserts = atomic_load_explicit(&g_w2_live_reg_inserts, memory_order_relaxed),
        .live_reg_removes = atomic_load_explicit(&g_w2_live_reg_removes, memory_order_relaxed),
        .chan1_fast_hits = atomic_load_explicit(&g_w2_chan1_fast_hits, memory_order_relaxed),
        .chan1_compact_parks = atomic_load_explicit(&g_w2_chan1_compact_parks, memory_order_relaxed),
        .chan1_direct_handoffs = atomic_load_explicit(&g_w2_chan1_direct_handoffs, memory_order_relaxed),
        .chan1_generic_waits = atomic_load_explicit(&g_w2_chan1_generic_waits, memory_order_relaxed),
        .lifo_inline_dispatches = atomic_load_explicit(&g_w2_lifo_inline_dispatches, memory_order_relaxed),
        .lifo_evictions = atomic_load_explicit(&g_w2_lifo_evictions, memory_order_relaxed),
    };
}

void kova_sl_wave2_stat_inc_gate_park(void) { W2_INC(g_w2_gate_park); }
void kova_sl_wave2_stat_inc_gate_wake(void) { W2_INC(g_w2_gate_wake); }
void kova_sl_wave2_stat_inc_gate_resume_drain(void) { W2_INC(g_w2_gate_resume_drain); }
void kova_sl_wave2_stat_inc_lifo_inline(void) { W2_INC(g_w2_lifo_inline_dispatches); }
void kova_sl_wave2_stat_inc_lifo_evict(void) { W2_INC(g_w2_lifo_evictions); }
void kova_sl_wave2_stat_inc_chan1_fast(void) { W2_INC(g_w2_chan1_fast_hits); }
void kova_sl_wave2_stat_inc_chan1_compact_park(void) { W2_INC(g_w2_chan1_compact_parks); }
void kova_sl_wave2_stat_inc_chan1_handoff(void) { W2_INC(g_w2_chan1_direct_handoffs); }
void kova_sl_wave2_stat_inc_chan1_generic(void) { W2_INC(g_w2_chan1_generic_waits); }

static inline sl_task_platform_t* sl_plat(void* task) {
    return task ? sl_task_platform_of((sl_task_view_t*)task) : NULL;
}

void kova_sl_tc_init(void* task, bool scheduled) {
    sl_task_platform_t* p = sl_plat(task);
    if (!p) return;
    uint32_t phase = scheduled ? KOVA_TC_SCHEDULED : KOVA_TC_RUNNING;
    atomic_store_explicit(&p->ctrl, kova_tc_pack(phase, false, 0u, 1ULL), memory_order_release);
}

uint64_t kova_sl_tc_load(void* task) {
    sl_task_platform_t* p = sl_plat(task);
    return p ? atomic_load_explicit(&p->ctrl, memory_order_acquire) : 0ULL;
}

bool kova_sl_tc_claim_scheduled(void* task) {
    sl_task_platform_t* p = sl_plat(task);
    if (!p) return false;
    uint64_t cur = atomic_load_explicit(&p->ctrl, memory_order_acquire);
    for (;;) {
        if (kova_tc_phase(cur) != KOVA_TC_SCHEDULED) return false;
        if (kova_tc_inflight(cur) != 0u) return false;
        uint64_t desired = kova_tc_pack(KOVA_TC_RUNNING, kova_tc_cancel_req(cur),
                                        0u, kova_tc_gen(cur));
        if (atomic_compare_exchange_weak_explicit(&p->ctrl, &cur, desired,
                                                  memory_order_acquire,
                                                  memory_order_acquire)) {
            kova_latency_sample_t* sample = sl_sample(p);
            if (sample) kova_latency_now(sample, KOVA_T5_TAKEN);
            /* The ready publisher installs dispatch metadata and starts
             * metering after winning ctrl. Acquire its release as well. */
            (void)atomic_load_explicit(&((keel_sl_task_layout_t*)task)->run.state,
                                       memory_order_acquire);
            return true;
        }
    }
}

uint64_t kova_sl_tc_begin_arm(void* task, bool* out_cancel_req) {
    sl_task_platform_t* p = sl_plat(task);
    if (out_cancel_req) *out_cancel_req = false;
    if (!p) return 0ULL;
    uint64_t cur = atomic_load_explicit(&p->ctrl, memory_order_acquire);
    for (;;) {
        uint32_t ph = kova_tc_phase(cur);
        /* P0-7(a): Allow re-arming from EARLY_NOTIFIED (e.g. stale wake before next wait). */
        if (ph != KOVA_TC_RUNNING && ph != KOVA_TC_EARLY_NOTIFIED) return 0ULL;
        if (kova_tc_inflight(cur)) return 0ULL;
        uint64_t gen = kova_tc_gen(cur);
        /* P1-4: Fail closed one step early so abort_arm always has room to bump gen. */
        if (gen >= KOVA_TC_GEN_MAX - 1ULL) {
            W2_INC(g_w2_tc_gen_exhaustions);
            return 0ULL;
        }
        uint64_t next_gen = gen + 1ULL;
        bool creq = kova_tc_cancel_req(cur);
        uint64_t desired = kova_tc_pack(KOVA_TC_ARMING, creq, 0u, next_gen);
        if (tc_cas(&p->ctrl, &cur, desired)) {
            RT053_HOOK(RT053_H_ARM_CAS, task, next_gen);
            if (out_cancel_req) *out_cancel_req = creq;
            return next_gen;
        }
    }
}

int32_t kova_sl_tc_abort_arm(void* task, uint64_t expected_gen) {
    sl_task_platform_t* p = sl_plat(task);
    if (!p) return KOVA_TC_ABORT_STALE;
    uint64_t cur = atomic_load_explicit(&p->ctrl, memory_order_acquire);
    for (;;) {
        if (kova_tc_gen(cur) != expected_gen) return KOVA_TC_ABORT_STALE;
        uint32_t phase = kova_tc_phase(cur);
        if (phase != KOVA_TC_ARMING && phase != KOVA_TC_EARLY_NOTIFIED) {
            return KOVA_TC_ABORT_STALE;
        }
        if (kova_tc_inflight(cur) != 0u) return KOVA_TC_ABORT_HELD;
        if (expected_gen >= KOVA_TC_GEN_MAX) {
            W2_INC(g_w2_tc_gen_exhaustions);
            return KOVA_TC_ABORT_EXHAUSTED;
        }
        uint64_t desired = kova_tc_pack(KOVA_TC_RUNNING, kova_tc_cancel_req(cur),
                                        0u, expected_gen + 1ULL);
        if (tc_cas(&p->ctrl, &cur, desired)) {
            return KOVA_TC_ABORT_OK;
        }
    }
}

/* Save the stripe before relinquishing ownership. No task access may
 * follow a successful CAS that lets a producer publish the task. */
static bool sl_depth_cas(sl_task_platform_t* p, uint64_t* cur, uint64_t next) {
    uint32_t from = kova_tc_phase(*cur), to = kova_tc_phase(next);
    bool commit = from == KOVA_TC_ARMING && to == KOVA_TC_PARKED;
    if (from == to || (from != KOVA_TC_PARKED && from != KOVA_TC_READY_HELD &&
                       to != KOVA_TC_PARKED && to != KOVA_TC_READY_HELD))
        return tc_cas(&p->ctrl, cur, next);
    kova_park_stripe_t* stripe = sl_stripe(p);
    if (stripe) keel_lightlock_lock(&stripe->gate);
    bool won = commit
        ? atomic_compare_exchange_weak_explicit(&p->ctrl, cur, next,
                                                memory_order_seq_cst, memory_order_acquire)
        : tc_cas(&p->ctrl, cur, next);
    if (stripe) {
        if (won) {
            if (from == KOVA_TC_PARKED) --stripe->parked;
            if (from == KOVA_TC_READY_HELD) --stripe->ready_held;
            if (to == KOVA_TC_PARKED) ++stripe->parked;
            if (to == KOVA_TC_READY_HELD) ++stripe->ready_held;
        }
        keel_lightlock_unlock(&stripe->gate);
    }
    return won;
}

/* Only the poll owner (before commit) and the ready publisher (before
 * submission) may update the meter. PARKED and READY_HELD transfer ownership. */
static void sl_atomic_phase(keel_sl_task_layout_t* t, KovaExecutionPhase phase) {
    if (t->run.facts) {
        keel_task_envelope_64b_t* e = (void*)(uintptr_t)t->envelope;
        kova_execution_phase_v2((uintptr_t)t, e->task_id_gen, phase);
    }
}

int32_t kova_sl_tc_commit_park(void* task, uint64_t expected_gen) {
    sl_task_platform_t* p = sl_plat(task);
    if (!p) return KOVA_TC_PARK_FALLBACK;
    uint64_t cur = atomic_load_explicit(&p->ctrl, memory_order_acquire);
    for (;;) {
        if (expected_gen != 0ULL && kova_tc_gen(cur) != expected_gen) {
            return KOVA_TC_PARK_FALLBACK;
        }
        uint32_t phase = kova_tc_phase(cur);
        uint32_t inflight = kova_tc_inflight(cur);
        bool creq = kova_tc_cancel_req(cur);
        uint64_t gen = kova_tc_gen(cur);
        if (phase == KOVA_TC_ARMING) {
            uint64_t desired = kova_tc_pack(KOVA_TC_PARKED, creq, inflight, gen);
            if (sl_depth_cas(p, &cur, desired)) {
                W2_INC(g_w2_tc_park_atomic);
                return KOVA_TC_PARK_PARKED;
            }
            continue;
        }
        if (phase == KOVA_TC_EARLY_NOTIFIED) {
            uint32_t next_phase = (inflight == 0u) ? KOVA_TC_SCHEDULED : KOVA_TC_READY_HELD;
            uint64_t desired = kova_tc_pack(next_phase, creq, inflight, gen);
            if (sl_depth_cas(p, &cur, desired)) {
                W2_INC(g_w2_tc_park_atomic);
                if (next_phase == KOVA_TC_READY_HELD) {
                    W2_INC(g_w2_tc_ready_held);
                    return KOVA_TC_PARK_HELD;
                }
                return KOVA_TC_PARK_RESCHEDULE;
            }
            continue;
        }
        return KOVA_TC_PARK_FALLBACK;
    }
}

int32_t kova_sl_tc_yield_to_scheduled(void* task) {
    sl_task_platform_t* p = sl_plat(task);
    if (!p) return KOVA_TC_PARK_FALLBACK;
    uint64_t cur = atomic_load_explicit(&p->ctrl, memory_order_acquire);
    for (;;) {
        uint32_t phase = kova_tc_phase(cur);
        uint32_t inflight = kova_tc_inflight(cur);
        if (phase != KOVA_TC_RUNNING && phase != KOVA_TC_EARLY_NOTIFIED) {
            return KOVA_TC_PARK_FALLBACK;
        }
        uint32_t next_phase = (inflight == 0u) ? KOVA_TC_SCHEDULED : KOVA_TC_READY_HELD;
        uint64_t desired = kova_tc_pack(next_phase, kova_tc_cancel_req(cur),
                                        inflight, kova_tc_gen(cur));
        if (sl_depth_cas(p, &cur, desired)) {
            if (next_phase == KOVA_TC_READY_HELD) {
                W2_INC(g_w2_tc_ready_held);
                return KOVA_TC_PARK_HELD;
            }
            return KOVA_TC_PARK_RESCHEDULE;
        }
    }
}

int32_t kova_sl_tc_wake_gen(void* task, uint64_t gen) {
    sl_task_platform_t* p = sl_plat(task);
    if (!p) return KOVA_TC_WAKE_STALE;
    uint64_t cur = atomic_load_explicit(&p->ctrl, memory_order_acquire);
    for (;;) {
        if (gen != 0ULL && kova_tc_gen(cur) != gen) {
            W2_INC(g_w2_tc_stale_wakes);
            return KOVA_TC_WAKE_STALE;
        }
        uint32_t phase = kova_tc_phase(cur);
        uint32_t inflight = kova_tc_inflight(cur);
        bool creq = kova_tc_cancel_req(cur);
        uint64_t cur_gen = kova_tc_gen(cur);
        if (phase == KOVA_TC_ARMING) {
            uint64_t desired = kova_tc_pack(KOVA_TC_EARLY_NOTIFIED, creq, inflight, cur_gen);
            if (sl_depth_cas(p, &cur, desired)) {
                W2_INC(g_w2_tc_wake_atomic);
                W2_INC(g_w2_tc_early_notified);
                return KOVA_TC_WAKE_EARLY;
            }
            continue;
        }
        if (phase == KOVA_TC_PARKED) {
            uint32_t next_phase = (inflight == 0u) ? KOVA_TC_SCHEDULED : KOVA_TC_READY_HELD;
            uint64_t desired = kova_tc_pack(next_phase, creq, inflight, cur_gen);
            if (sl_depth_cas(p, &cur, desired)) {
                W2_INC(g_w2_tc_wake_atomic);
                if (next_phase == KOVA_TC_READY_HELD) {
                    W2_INC(g_w2_tc_ready_held);
                    return KOVA_TC_WAKE_HELD;
                }
                ((keel_sl_task_layout_t*)task)->sched_reserved[0] = 1;
                return KOVA_TC_WAKE_PUBLISH;
            }
            continue;
        }
        return KOVA_TC_WAKE_NOOP;
    }
}

int32_t kova_sl_tc_cancel_request(void* task, bool* out_got_lease, uint64_t* out_gen) {
    sl_task_platform_t* p = sl_plat(task);
    if (out_got_lease) *out_got_lease = false;
    if (out_gen) *out_gen = 0ULL;
    if (!p) return KOVA_TC_CANCEL_ALREADY;
    uint64_t cur = atomic_load_explicit(&p->ctrl, memory_order_acquire);
    for (;;) {
        uint32_t phase = kova_tc_phase(cur);
        uint32_t inflight = kova_tc_inflight(cur);
        bool creq = kova_tc_cancel_req(cur);
        uint64_t gen = kova_tc_gen(cur);
        if (phase == KOVA_TC_ARMING || phase == KOVA_TC_PARKED) {
            if (inflight >= KOVA_TC_INFLIGHT_MAX) {
                if (!creq) {
                    uint64_t desired = cur | KOVA_TC_CANCEL_REQ;
                    if (!sl_depth_cas(p, &cur, desired)) {
                        continue;
                    }
                }
                W2_INC(g_w2_tc_cancel_overflows);
                if (out_gen) *out_gen = gen;
                return KOVA_TC_CANCEL_OVERFLOW;
            }
            uint64_t desired = kova_tc_pack(phase, true, inflight + 1u, gen);
            if (sl_depth_cas(p, &cur, desired)) {
                RT053_HOOK(RT053_H_CANCEL_LEASE, task, gen);
                W2_INC(g_w2_tc_cancel_leases);
                if (out_got_lease) *out_got_lease = true;
                if (out_gen) *out_gen = gen;
                return KOVA_TC_CANCEL_LEASED;
            }
            continue;
        }
        if (creq) {
            if (out_gen) *out_gen = gen;
            return KOVA_TC_CANCEL_ALREADY;
        }
        uint64_t desired = cur | KOVA_TC_CANCEL_REQ;
        if (sl_depth_cas(p, &cur, desired)) {
            if (out_gen) *out_gen = gen;
            return KOVA_TC_CANCEL_FLAGGED;
        }
    }
}

bool kova_sl_tc_cancel_lease_release(void* task, uint64_t expected_gen) {
    sl_task_platform_t* p = sl_plat(task);
    if (!p) return false;
    RT053_HOOK(RT053_H_LEASE_RELEASE, task, expected_gen);
    uint64_t cur = atomic_load_explicit(&p->ctrl, memory_order_acquire);
    for (;;) {
        uint32_t inflight = kova_tc_inflight(cur);
        if (kova_tc_gen(cur) != expected_gen)
            keel_rt_fatal_trap("cancel lease generation mismatch");
        if (inflight == 0u) keel_rt_fatal_trap("task cancel lease underflow");
        uint32_t next_inflight = inflight - 1u;
        uint32_t phase = kova_tc_phase(cur);
        bool publish = (next_inflight == 0u && phase == KOVA_TC_READY_HELD);
        uint32_t next_phase = publish ? KOVA_TC_SCHEDULED : phase;
        uint64_t desired = kova_tc_pack(next_phase, kova_tc_cancel_req(cur),
                                        next_inflight, kova_tc_gen(cur));
        if (sl_depth_cas(p, &cur, desired)) {
            return publish;
        }
    }
}

bool kova_sl_tc_begin_complete(void* task) {
    sl_task_platform_t* p = sl_plat(task);
    if (!p) return false;
    uint64_t cur = atomic_load_explicit(&p->ctrl, memory_order_acquire);
    for (;;) {
        uint32_t phase = kova_tc_phase(cur);
        if (phase == KOVA_TC_COMPLETING || phase == KOVA_TC_DONE) return false;
        uint64_t desired = kova_tc_pack(KOVA_TC_COMPLETING, kova_tc_cancel_req(cur),
                                        kova_tc_inflight(cur), kova_tc_gen(cur));
        if (sl_depth_cas(p, &cur, desired)) {
            return true;
        }
    }
}

void kova_sl_tc_finish_complete(void* task) {
    sl_task_platform_t* p = sl_plat(task);
    if (!p) return;
    uint64_t cur = atomic_load_explicit(&p->ctrl, memory_order_acquire);
    for (;;) {
        uint64_t desired = kova_tc_pack(KOVA_TC_DONE, kova_tc_cancel_req(cur),
                                        kova_tc_inflight(cur), kova_tc_gen(cur));
        if (tc_cas(&p->ctrl, &cur, desired)) {
            return;
        }
    }
}

void kova_sl_tc_drain_leases(void* task) {
    sl_task_platform_t* p = sl_plat(task);
    if (!p) return;
    while (kova_tc_inflight(atomic_load_explicit(&p->ctrl, memory_order_acquire)) != 0u) {
        keel_wait_spin_yield();
    }
}

bool kova_sl_tc_is_cancel_requested(void* task) {
    sl_task_platform_t* p = sl_plat(task);
    return p ? kova_tc_cancel_req(atomic_load_explicit(&p->ctrl, memory_order_acquire)) : false;
}

void kova_sl_tc_test_set_gen(void* task, uint64_t gen) {
    sl_task_platform_t* p = sl_plat(task);
    if (!p) return;
    uint64_t cur = atomic_load_explicit(&p->ctrl, memory_order_acquire);
    atomic_store_explicit(&p->ctrl,
                          kova_tc_pack(kova_tc_phase(cur), kova_tc_cancel_req(cur),
                                       kova_tc_inflight(cur), gen),
                          memory_order_release);
}

void kova_sl_tc_test_set_inflight(void* task, uint32_t inflight) {
    sl_task_platform_t* p = sl_plat(task);
    if (!p) return;
    uint64_t cur = atomic_load_explicit(&p->ctrl, memory_order_acquire);
    atomic_store_explicit(&p->ctrl,
                          kova_tc_pack(kova_tc_phase(cur), kova_tc_cancel_req(cur),
                                       inflight, kova_tc_gen(cur)),
                          memory_order_release);
}

void kova_sl_require_legacy_park(void* task) {
    if (kova_sl_task_get_wait_mode(task) == KOVA_WAIT_MODE_ATOMIC) {
        uint32_t phase = kova_tc_phase(kova_sl_tc_load(task));
        if (phase >= KOVA_TC_ARMING && phase <= KOVA_TC_READY_HELD)
            keel_rt_fatal_trap("atomic wait entered gated park");
    }
}

void kova_sl_tc_force_scheduled_locked(void* task) {
    sl_task_platform_t* p = sl_plat(task);
    if (!p) return;
    uint64_t cur = atomic_load_explicit(&p->ctrl, memory_order_acquire);
    for (;;) {
        if (kova_sl_task_get_wait_mode(task) != KOVA_WAIT_MODE_LEGACY)
            keel_rt_fatal_trap("gated transition would overwrite atomic wait");
        /* A stale atomic canceler releases its lease before taking S_GATE. */
        if (kova_tc_inflight(cur)) {
#ifdef KOVA_RT_TEST_HOOKS
            if (kova_sl_test_cancel_interleave) kova_sl_test_cancel_interleave(task, true);
#endif
            keel_wait_spin_yield();
            cur = atomic_load_explicit(&p->ctrl, memory_order_acquire);
            continue;
        }
        uint64_t desired = kova_tc_pack(KOVA_TC_SCHEDULED, kova_tc_cancel_req(cur),
                                        0u, kova_tc_gen(cur));
        if (tc_cas(&p->ctrl, &cur, desired)) {
            return;
        }
    }
}

void kova_sl_tc_force_parked_locked(void* task) {
    sl_task_platform_t* p = sl_plat(task);
    if (!p) return;
    uint64_t cur = atomic_load_explicit(&p->ctrl, memory_order_acquire);
    for (;;) {
        if (kova_sl_task_get_wait_mode(task) != KOVA_WAIT_MODE_LEGACY || kova_tc_inflight(cur))
            keel_rt_fatal_trap("gated transition would overwrite atomic wait");
        uint64_t desired = kova_tc_pack(KOVA_TC_PARKED, kova_tc_cancel_req(cur),
                                        kova_tc_inflight(cur), kova_tc_gen(cur));
        if (tc_cas(&p->ctrl, &cur, desired)) {
            return;
        }
    }
}

void kova_sl_tc_force_notified_locked(void* task) {
    sl_task_platform_t* p = sl_plat(task);
    if (!p) return;
    uint64_t cur = atomic_load_explicit(&p->ctrl, memory_order_acquire);
    for (;;) {
        uint32_t ph = kova_tc_phase(cur);
        /* An arm racing a gated observer owns its own settlement. */
        if (ph != KOVA_TC_RUNNING || kova_sl_task_get_wait_mode(task) != KOVA_WAIT_MODE_LEGACY)
            return;
        uint64_t desired = kova_tc_pack(KOVA_TC_EARLY_NOTIFIED, kova_tc_cancel_req(cur),
                                        kova_tc_inflight(cur), kova_tc_gen(cur));
        if (tc_cas(&p->ctrl, &cur, desired)) {
            return;
        }
    }
}

void kova_sl_task_set_wait_mode(void* task, uint8_t mode, uint64_t active_gen) {
    (void)active_gen;
    sl_task_platform_t* p = sl_plat(task);
    if (!p) return;
    if (mode == KOVA_WAIT_MODE_ATOMIC) p->ever_atomic = 1u;
    atomic_store_explicit(&p->wait_mode, mode, memory_order_release);
    /* Pair with mark_canceled. Whichever RMW is second observes either
     * the published callback or the sticky cancellation request. */
    if (mode == KOVA_WAIT_MODE_ATOMIC)
        atomic_fetch_or_explicit(&p->ctrl, 0, memory_order_acq_rel);
}

uint8_t kova_sl_task_get_wait_mode(void* task) {
    sl_task_platform_t* p = sl_plat(task);
    return p ? atomic_load_explicit(&p->wait_mode, memory_order_acquire) : KOVA_WAIT_MODE_LEGACY;
}

uint64_t kova_sl_task_get_active_gen(void* task) {
    sl_task_platform_t* p = sl_plat(task);
    if (!p || atomic_load_explicit(&p->wait_mode, memory_order_acquire) != KOVA_WAIT_MODE_ATOMIC) {
        return 0ULL;
    }
    return kova_tc_gen(atomic_load_explicit(&p->ctrl, memory_order_acquire));
}

extern void kova_ws_submit(keel_ws_sched_t* pool, keel_sl_task_layout_t* task, bool wake);

extern void kova_execution_phase(uintptr_t task, KovaExecutionPhase next);
extern void kova_execution_submit(keel_ws_sched_t*, keel_sl_task_layout_t*, bool);

void obs_sl_enqueue(void* task, uint64_t admission, uint16_t reason) {
    if (!kova_obs_active()) return;
    keel_sl_task_layout_t* t = task;
    keel_sl_sched_layout_t* sched = (void*)(uintptr_t)t->sched;
    keel_task_envelope_64b_t* env = (void*)(uintptr_t)t->envelope;
    if (!env || !sched || t->run.delivery) return;
    if (!env->task_id_gen) env->task_id_gen = obs_next_incarnation() | (UINT64_C(1) << 63);
    obs_identity_v3_t id = obs_task_identity(env->task_id_gen, env);
    uint16_t lane = !sched->pool ? 0 : t->run.pin ? 1 : t->sched_deadline_ns ? 2 : 3;
    t->run.delivery = obs_enqueue(id, kova_sl_sched_handle(sched), sched->ready_count, lane,
        admission, reason ? atomic_load(&t->run.obs_wait_gen) : 0, reason);
}

void obs_sl_dequeue(void* task) {
    keel_sl_task_layout_t* t = task;
    obs_dequeue(t->run.delivery);
    t->run.delivery = 0;
}

static void sl_prepare_ready(keel_sl_sched_layout_t* s, keel_sl_task_layout_t* t,
                             uint64_t gen) {
    uint64_t word = kova_sl_tc_load(t);
    if (!gen || kova_tc_gen(word) != gen || kova_tc_phase(word) != KOVA_TC_SCHEDULED ||
        kova_tc_inflight(word)) keel_rt_fatal_trap("invalid stackless publication");
    RT053_HOOK(RT053_H_PRE_PUBLISH, t, gen);
    kova_latency_sample_t* sample = sl_sample(sl_plat(t));
    if (sample) kova_latency_now(sample, KOVA_T4_HANDOFF);
    kova_execution_ready_begin(t);
    sl_atomic_phase(t, KOVA_READY);
    obs_sl_enqueue(t, 0, t->sched_reserved[0]);
    t->sched_reserved[0] = 0;
    t->run.next_ready = 0;
    atomic_store_explicit(&t->run.state, 1u, memory_order_release);
    atomic_fetch_add_explicit(&s->ready_count, 1u, memory_order_relaxed);
    if (atomic_load_explicit(&t->run.destroying, memory_order_acquire))
        atomic_fetch_add_explicit(&s->cleanup_count, 1u, memory_order_relaxed);
}

void kova_sl_publish_claimed(void* sched, void* task, uint64_t gen, kova_ready_reason_t reason) {
    keel_sl_sched_layout_t* s = sched;
    keel_ws_sched_t* pool = (void*)(uintptr_t)s->pool;
    sl_prepare_ready(s, task, gen);
    bool wake = reason == KOVA_READY_NOTIFY || reason == KOVA_READY_CLEANUP;
    if (pool->ready.policy) kova_execution_submit(pool, task, wake);
    else kova_ws_submit(pool, task, wake);
}

void kova_sl_ready_publish_atomic(void* sched, void* task, bool wake) {
    if (!sched || !task || !((keel_sl_sched_layout_t*)sched)->pool) return;
    kova_sl_publish_claimed(sched, task, kova_tc_gen(kova_sl_tc_load(task)),
                            wake ? KOVA_READY_NOTIFY : KOVA_READY_YIELD);
}

void kova_sl_ready_publish_batch_atomic(void* sched, void** tasks, size_t count) {
    if (!sched || !tasks || !count) return;
    keel_sl_sched_layout_t* s = sched;
    keel_ws_sched_t* pool = (void*)(uintptr_t)s->pool;
    if (!pool) return;
    for (size_t i = 0; i < count; ++i)
        sl_prepare_ready(s, tasks[i], kova_tc_gen(kova_sl_tc_load(tasks[i])));
    if (pool->ready.policy) {
        for (size_t i = 0; i < count; ++i) kova_execution_submit(pool, tasks[i], true);
    } else {
        kova_ws_submit_batch(pool, (keel_sl_task_layout_t**)tasks, count);
    }
}

/* Called with a live registration protected by its producer lock. A pin
 * covers both the task block and the scheduler until delivery finishes.
 * Generation invalidation may precede release, so only retain checks it. */
bool kova_sl_delivery_retain(void* task, uint64_t gen) {
    sl_task_platform_t* p = sl_plat(task);
    if (!p || !p->sched_slot || !gen || kova_tc_gen(kova_sl_tc_load(task)) != gen)
        return false;
    kova_task_slot_meta_t* m = &p->sched_slot->meta;
    keel_sl_sched_layout_t* s = (void*)(uintptr_t)((keel_sl_task_layout_t*)task)->sched;
    atomic_fetch_add_explicit((_Atomic uint64_t*)&s->drain_wakes, 1, memory_order_acq_rel);
    atomic_fetch_add_explicit(&m->refs, 1, memory_order_relaxed);
    if (atomic_fetch_add_explicit(&m->delivery_refs, 1, memory_order_relaxed) == UINT32_MAX)
        keel_rt_fatal_trap("delivery reference overflow");
    return true;
}

void kova_sl_delivery_release(void* task, uint64_t gen) {
    kova_task_slot_t* slot = sl_plat(task)->sched_slot;
    keel_sl_sched_layout_t* s = (void*)(uintptr_t)((keel_sl_task_layout_t*)task)->sched;
    if (!gen || !atomic_fetch_sub_explicit(&slot->meta.delivery_refs, 1, memory_order_release))
        keel_rt_fatal_trap("invalid delivery release");
    if (atomic_fetch_sub_explicit(&slot->meta.refs, 1, memory_order_acq_rel) == 1) {
        sl_sched_platform_t* sp = sl_sched_platform_from_view(s);
        keel_lightlock_lock(&sp->slot_gate);
        slot->next = sp->reclaim;
        sp->reclaim = slot;
        keel_lightlock_unlock(&sp->slot_gate);
    }
    atomic_fetch_sub_explicit((_Atomic uint64_t*)&s->drain_wakes, 1, memory_order_release);
}

void kova_sl_mark_canceled(void* task) {
    sl_task_platform_t* p = sl_plat(task);
    atomic_store_explicit(&p->ctx.canceled, 1u, memory_order_release);
    /* Interlock with begin_arm even when the first mode load sees legacy. */
    atomic_fetch_or_explicit(&p->ctrl, KOVA_TC_CANCEL_REQ, memory_order_acq_rel);
}

void kova_sl_wait_wake_ctrl(void* task, uint64_t gen, int32_t status) {
    if (!task) return;
    keel_sl_task_layout_t* t = (keel_sl_task_layout_t*)task;
    void* sched = (void*)(uintptr_t)t->sched;
    if (!sched) return;
    (void)status; /* Only the winning waiter publishes its outcome. */
    if (!gen) return;
    RT053_HOOK(RT053_H_PRE_WAKE_CAS, task, gen);
    int32_t res = kova_sl_tc_wake_gen(task, gen);
    RT053_HOOK(RT053_H_POST_WAKE_CAS, task, gen);
    if (res == KOVA_TC_WAKE_PUBLISH) {
        kova_sl_ready_publish_atomic(sched, task, true);
    }
}

bool kova_sl_task_is_force_destroy(void* task) {
    if (!task) return false;
    sl_task_platform_t* p = sl_plat(task);
    keel_sl_task_layout_t* t = (keel_sl_task_layout_t*)task;
    if (p && atomic_load_explicit(&p->force_destroy, memory_order_acquire) != 0u) return true;
    if (atomic_load_explicit(&t->run.destroying, memory_order_acquire) != 0u) return true;
    void* sched = (void*)(uintptr_t)t->sched;
    if (sched) {
        const uint64_t shutdown_bit = (1ULL << 63);
        if ((atomic_load_explicit(&((keel_sl_sched_layout_t*)sched)->active,
                                  memory_order_acquire) & shutdown_bit) != 0u) {
            return true;
        }
    }
    return false;
}

bool kova_sl_task_cancel_atomic(void* task, bool force_destroy) {
    if (!task) return false;
    sl_task_platform_t* p = sl_plat(task);
    if (!p) return false;
    keel_sl_task_layout_t* t = (keel_sl_task_layout_t*)task;
    void* sched = (void*)(uintptr_t)t->sched;
    if (!sched) return false;
    uint32_t ph_check = kova_tc_phase(atomic_load_explicit(&p->ctrl, memory_order_acquire));
    if (ph_check == KOVA_TC_COMPLETING || ph_check == KOVA_TC_DONE) return false;
    /* P0-4: NEVER mutate t->run.destroying here (keeps S_CLEANUP_COUNT exact and
     * preserves cooperative cancel vs forced shutdown destroy semantics). */
    if (force_destroy) {
        atomic_store_explicit(&p->force_destroy, 1u, memory_order_release);
    }
    atomic_store_explicit(&p->ctx.canceled, 1u, memory_order_release);
    bool got_lease = false;
    uint64_t gen = 0ULL;
#ifdef KOVA_RT_TEST_HOOKS
    if (kova_sl_test_cancel_interleave) kova_sl_test_cancel_interleave(task, false);
#endif
    int32_t cr = kova_sl_tc_cancel_request(task, &got_lease, &gen);
    if (cr == KOVA_TC_CANCEL_OVERFLOW) return false;
    if (got_lease) {
        /* The atomic wait may have resumed and parked under S_GATE since
         * dispatch. Drop the lease before retrying under that gate. */
        if (kova_sl_task_get_wait_mode(task) != KOVA_WAIT_MODE_ATOMIC) {
            uint32_t phase = kova_tc_phase(kova_sl_tc_load(task));
            if (kova_sl_tc_cancel_lease_release(task, gen))
                kova_sl_ready_publish_atomic(sched, task, true);
            return phase == KOVA_TC_COMPLETING || phase == KOVA_TC_DONE;
        }
        /* M5-BUG-2: While holding the cancel lease, ctx->draining_frames and
         * ctx->cleanup_depth are immutable. Do not interrupt an in-progress
         * normal-return async defer's wait registration. */
        const bool in_cleanup = (p->ctx.draining_frames != 0u ||
                                 p->ctx.cleanup_depth != 0u ||
                                 atomic_load_explicit(&t->run.destroying, memory_order_acquire) == 2u);
        if (!in_cleanup && keel_task_ctx_has_park_cancel(&p->ctx)) {
            void (*cancel_fn)(void*) = p->ctx.park_cancel_fn;
            void* cancel_arg = p->ctx.park_cancel_arg;
            cancel_fn(cancel_arg);
        }
        if (kova_sl_tc_cancel_lease_release(task, gen)) {
            kova_sl_ready_publish_atomic(sched, task, true);
        }
        return true;
    }
    /* Task is RUNNING, EARLY_NOTIFIED, READY_HELD, SCHEDULED, COMPLETING, or DONE.
     * Sticky CANCEL_REQ is set; active execution will observe canceled/force_destroy. */
    return true;
}

/* P0 #2: Atomically close cancel-lease admission via abort_arm loop BEFORE
 * clearing park_cancel_fn/arg, detaching the timer, or resetting wait_mode.
 * Returns true if the task was rescheduled/handled, false only on fallback. */
static bool sl_tw_abort_arm_safe(void* sched, void* task, uint64_t gen,
                                 keel_task_ctx_t* ctx, bool has_timer,
                                 uint64_t fallback_deadline, bool reschedule_on_ok) {
    for (;;) {
        int32_t ar = kova_sl_tc_abort_arm(task, gen);
        if (ar == KOVA_TC_ABORT_OK) {
            if (has_timer) {
                uintptr_t pending = kova_sl_task_tw_take_locked(task);
                if (pending) kova_sl_task_tw_finish_detach(pending);
                ctx->park_cancel_fn = NULL;
                ctx->park_cancel_arg = NULL;
                kova_sl_task_set_wait_mode(task, KOVA_WAIT_MODE_LEGACY, 0ULL);
            }
            if (reschedule_on_ok) {
                int32_t yr = kova_sl_tc_yield_to_scheduled(task);
                if (yr == KOVA_TC_PARK_RESCHEDULE) {
                    kova_sl_ready_publish_atomic(sched, task, true);
                }
                return true;
            }
            if (fallback_deadline != 0ULL) {
                ctx->park_kind = KEEL_SL_PARK_TIMER;
                ctx->park_deadline_ns = fallback_deadline;
            }
            return false;
        }
        if (ar == KOVA_TC_ABORT_HELD) {
            /* Active cancel lease still holds callback access — keep callback,
             * timer entry, and ATOMIC mode valid until the lease exits! */
            keel_wait_spin_yield();
            continue;
        }
        if (ar == KOVA_TC_ABORT_EXHAUSTED) {
            kova_sl_tc_drain_leases(task);
            if (has_timer) {
                uintptr_t pending = kova_sl_task_tw_take_locked(task);
                if (pending) kova_sl_task_tw_finish_detach(pending);
                ctx->park_cancel_fn = NULL;
                ctx->park_cancel_arg = NULL;
                kova_sl_task_set_wait_mode(task, KOVA_WAIT_MODE_LEGACY, 0ULL);
            }
            if (fallback_deadline != 0ULL) {
                ctx->park_kind = KEEL_SL_PARK_TIMER;
                ctx->park_deadline_ns = fallback_deadline;
            }
            return false;
        }
        return true;
    }
}

static int32_t sl_commit_atomic(void* task, uint64_t gen) {
    RT053_HOOK(RT053_H_PRE_COMMIT, task, gen);
    kova_execution_park_begin(task);
    atomic_store_explicit(&((keel_sl_task_layout_t*)task)->run.state, 0u, memory_order_release);
    int32_t result = kova_sl_tc_commit_park(task, gen);
    /* Even test observers may only use the address as an opaque key here. */
    RT053_HOOK(RT053_H_POST_COMMIT, task, gen);
    if (result == KOVA_TC_PARK_FALLBACK)
        keel_rt_fatal_trap("lost atomic park ownership");
    return result;
}

bool kova_sl_task_try_park_atomic(void* sched, void* task, uint32_t park_kind) {
    if (!sched || !task) return false;
    sl_task_platform_t* p = sl_plat(task);
    if (!p) return false;
    keel_task_ctx_t* ctx = &p->ctx;
    uint8_t mode = atomic_load_explicit(&p->wait_mode, memory_order_acquire);
    uint64_t armed_gen = (mode == KOVA_WAIT_MODE_ATOMIC)
        ? kova_tc_gen(atomic_load_explicit(&p->ctrl, memory_order_acquire))
        : 0ULL;
    uint64_t deadline = (!ctx->is_m23_frame || ctx->m23_started) ? ctx->park_deadline_ns : 0ULL;

    if (!park_kind && mode == KOVA_WAIT_MODE_ATOMIC && kova_sl_channel_pending(ctx))
        park_kind = KEEL_SL_PARK_WAIT_OP;
    if (mode == KOVA_WAIT_MODE_ATOMIC && armed_gen != 0ULL && deadline == 0ULL &&
        (park_kind == KEEL_SL_PARK_WAIT_OP || park_kind == KEEL_SL_PARK_YIELD ||
         park_kind == KEEL_SL_PARK_REACTOR || park_kind == KEEL_SL_PARK_OFFLOAD)) {
        /* Clear owner-only park metadata BEFORE relinquishing execution ownership. */
        ctx->park_kind = KEEL_SL_PARK_NONE;
        ctx->park_deadline_ns = 0ULL;
        /* P0-1: StoreLoad-ordered shutdown check strictly BEFORE commit_park
         * relinquishes ownership of task and sched! */
        atomic_thread_fence(memory_order_seq_cst);
        const uint64_t shutdown_bit = (1ULL << 63);
        keel_sl_task_layout_t* t_layout = (keel_sl_task_layout_t*)task;
        const bool in_cleanup_or_d2 =
            (ctx->draining_frames != 0u || ctx->cleanup_depth != 0u ||
             atomic_load_explicit(&t_layout->run.destroying, memory_order_acquire) == 2u);
        if (!in_cleanup_or_d2 &&
            (atomic_load_explicit(&((keel_sl_sched_layout_t*)sched)->active,
                                  memory_order_acquire) & shutdown_bit) != 0u) {
            (void)kova_sl_task_cancel_atomic(task, true);
        }
        sl_atomic_phase(t_layout, KOVA_PARKED);
        int32_t res = sl_commit_atomic(task, armed_gen);
        if (res == KOVA_TC_PARK_PARKED || res == KOVA_TC_PARK_HELD) {
            /* Ownership relinquished — NEVER touch task or sched after this! */
            return true;
        }
        if (res == KOVA_TC_PARK_RESCHEDULE) {
            kova_sl_ready_publish_atomic(sched, task, true);
            return true;
        }
        return false;
    }
    /* Wave 3: Atomic (zero-S_GATE) timer sleep park on owner worker's 256ms wheel.
     * P1 #5: Never overwrite a caller-provided park_cancel_fn. */
    if (park_kind == KEEL_SL_PARK_TIMER && deadline != 0ULL &&
        mode == KOVA_WAIT_MODE_LEGACY &&
        !keel_task_ctx_has_park_cancel(ctx) &&
        ctx->cancel_shield_depth == 0u && ctx->cleanup_depth == 0u &&
        ctx->draining_frames == 0u &&
        atomic_load_explicit(&ctx->canceled, memory_order_acquire) == 0u &&
        !kova_sl_tc_is_cancel_requested(task) &&
        !kova_sl_task_is_force_destroy(task)) {
        keel_sl_task_layout_t* t = (keel_sl_task_layout_t*)task;
        if (atomic_load_explicit(&t->run.wait_linked, memory_order_acquire) == 0u &&
            atomic_load_explicit(&t->run.wait_armed, memory_order_acquire) == 0u &&
            atomic_load_explicit(&p->tw_sleep_entry, memory_order_acquire) == NULL) {
            sl_sched_view_t* sv = (sl_sched_view_t*)sched;
            uintptr_t sched_handle = (sv->pool && !kova_ws_has_sysmon(sv->pool))
                ? kova_sl_sched_handle(sched) : 0u;
            int64_t widx = (sv->pool && sched_handle) ? kova_ws_physical_worker_index(sv->pool) : -1;
            kova_timer_wheel_t* tw = (widx >= 0) ? kova_ws_worker_timer_wheel(sv->pool, (size_t)widx) : NULL;
            if (tw) {
                uint64_t now = keel_monotonic_now_ns();
                if (deadline <= now || deadline - now <= KOVA_TW_HORIZON_NS) {
                    sl_sched_platform_t* sp = sl_sched_platform_from_view(sched);
                    if (sp->tw_pools && (size_t)widx < sp->tw_pool_count && sp->tw_pools[widx]) {
                        if (!tw->on_fire_batch) tw->on_fire_batch = kova_sl_tw_fire_batch;
                        bool cancel_req = false;
                        uint64_t gen = kova_sl_tc_begin_arm(task, &cancel_req);
                        if (gen != 0ULL && !cancel_req) {
                            sl_tw_sleep_entry_t* e = sl_tw_sleep_alloc(sp->tw_pools[widx]);
                            if (!e) {
                                return sl_tw_abort_arm_safe(sched, task, gen, ctx, false,
                                                            deadline, false);
                            }
                            e->tw = (kova_tw_entry_t){0};
                            e->tw.on_fire = sl_tw_sleep_fire;
                            e->tw.on_reclaim = sl_tw_sleep_reclaim;
                            e->tw.arg = e;
                            e->sched_handle = sched_handle;
                            e->task_view = task;
                            e->wake_gen = gen | SL_TW_GEN_ATOMIC_BIT;
                            atomic_init(&e->detach_state, SL_TW_DETACH_ACTIVE);
                            atomic_init(&e->refs, 2u);
                            ctx->park_kind = KEEL_SL_PARK_NONE;
                            ctx->park_deadline_ns = 0ULL;
                            ctx->park_cancel_fn = sl_tw_atomic_cancel_cb;
                            ctx->park_cancel_arg = task;
                            /* Insert BEFORE publishing tw_sleep_entry and wait_mode == ATOMIC
                             * so neither detach_locked nor cancel_atomic can ever observe
                             * an uninitialized/IDLE wheel entry. */
                            kova_latency_sample_t* sample = kova_sl_sample_begin(task, KOVA_COMPLETION_TIMER, gen);
                            if (sample) {
                                sample->flags = 1; // owned by the atomic sleep, not a provider binding
                                kova_latency_stamp(sample, KOVA_T0_ARRIVAL, deadline);
                            }
                            sl_timer_register(tw, e, deadline, now);
                            atomic_store_explicit(&p->tw_sleep_entry, e, memory_order_release);
                            atomic_fetch_add_explicit(&g_sl_tw_armed, 1u, memory_order_relaxed);
                            kova_sl_task_set_wait_mode(task, KOVA_WAIT_MODE_ATOMIC, gen);
                            atomic_thread_fence(memory_order_seq_cst);
                            const uint64_t shutdown_bit = (1ULL << 63);
                            bool shutdown_now = (atomic_load_explicit(
                                &((keel_sl_sched_layout_t*)sched)->active,
                                memory_order_acquire) & shutdown_bit) != 0u;
                            if (shutdown_now) {
                                atomic_store_explicit(&p->force_destroy, 1u, memory_order_release);
                                atomic_store_explicit(&ctx->canceled, 1u, memory_order_release);
                            }
                            if (shutdown_now ||
                                kova_sl_tc_is_cancel_requested(task) ||
                                atomic_load_explicit(&ctx->canceled, memory_order_acquire) != 0u) {
                                return sl_tw_abort_arm_safe(sched, task, gen, ctx, true,
                                                            deadline, true);
                            }
                            sl_atomic_phase(t, KOVA_PARKED);
                            int32_t res = sl_commit_atomic(task, gen);
                            if (res == KOVA_TC_PARK_PARKED || res == KOVA_TC_PARK_HELD) {
                                return true;
                            }
                            if (res == KOVA_TC_PARK_RESCHEDULE) {
                                /* Phase is now SCHEDULED with inflight == 0; no new lease possible. */
                                uintptr_t pending = kova_sl_task_tw_take_locked(task);
                                if (pending) kova_sl_task_tw_finish_detach(pending);
                                ctx->park_cancel_fn = NULL;
                                ctx->park_cancel_arg = NULL;
                                kova_sl_task_set_wait_mode(task, KOVA_WAIT_MODE_LEGACY, 0ULL);
                                kova_sl_ready_publish_atomic(sched, task, true);
                                return true;
                            }
                            return sl_tw_abort_arm_safe(sched, task, gen, ctx, true,
                                                        deadline, false);
                        }
                        if (gen != 0ULL) {
                            (void)sl_tw_abort_arm_safe(sched, task, gen, ctx, false,
                                                       deadline, false);
                        }
                    }
                }
            }
        }
    }
    if (park_kind == KEEL_SL_PARK_YIELD && mode == KOVA_WAIT_MODE_LEGACY &&
        armed_gen == 0ULL) {
        /* P1-3: Never skip sl_detach_parked_locked when linked/armed/timer-wheel attached. */
        keel_sl_task_layout_t* t = (keel_sl_task_layout_t*)task;
        if (atomic_load_explicit(&t->run.wait_linked, memory_order_acquire) != 0u ||
            atomic_load_explicit(&t->run.wait_armed, memory_order_acquire) != 0u ||
            kova_sl_task_tw_has_entry(task)) {
            return false;
        }
        ctx->park_kind = KEEL_SL_PARK_NONE;
        ctx->park_deadline_ns = 0ULL;
        sl_atomic_phase(t, KOVA_READY);
        int32_t res = kova_sl_tc_yield_to_scheduled(task);
        if (res == KOVA_TC_PARK_RESCHEDULE) {
            kova_sl_ready_publish_atomic(sched, task, false);
            return true;
        }
        if (res == KOVA_TC_PARK_HELD) return true;
        return false;
    }
    return false;
}

bool kova_sl_tc_complete_direct(void* task) {
    sl_task_platform_t* p = sl_plat(task);
    if (!p) return false;
    uint64_t cur = atomic_load_explicit(&p->ctrl, memory_order_relaxed);
    if (kova_tc_phase(cur) == KOVA_TC_RUNNING && kova_tc_inflight(cur) == 0u) {
        uint64_t desired = kova_tc_pack(KOVA_TC_DONE, kova_tc_cancel_req(cur),
                                        0u, kova_tc_gen(cur));
        if (atomic_compare_exchange_strong_explicit(&p->ctrl, &cur, desired,
                                                    memory_order_release,
                                                    memory_order_acquire)) {
            return true;
        }
    }
    return false;
}

static inline uint32_t sl_live_hash(const void* task, size_t shard_count) {
    uint64_t x = (uint64_t)(uintptr_t)task >> 6;
    x ^= x >> 30;
    x *= 0xbf58476d1ce4e5b9ULL;
    x ^= x >> 27;
    x *= 0x94d049bb133111ebULL;
    x ^= x >> 31;
    return (uint32_t)(x & (shard_count - 1u));
}

size_t kova_sl_live_reg_shard_count(void* sched) {
    if (!sched) return 0u;
    return sl_sched_platform_from_view(sched)->live_shard_count;
}

static sl_live_chunk_t* sl_live_chunk_append(sl_live_task_shard_t* shard) {
    sl_live_chunk_t* ch = (sl_live_chunk_t*)calloc(1, sizeof(*ch));
    if (!ch) return NULL;
    if (shard->tail) shard->tail->next = ch;
    else shard->head = ch;
    shard->tail = ch;
    return ch;
}

static KEEL_THREAD_LOCAL uint32_t g_live_rr;

static inline size_t sl_live_slot_perm(size_t logical) {
    /* Spread consecutive inserts across all 128 cache lines of a 1024-slot chunk
     * before reusing a second slot on the same 64B cache line. */
    return ((logical & 127u) << 3) | ((logical >> 7) & 7u);
}

void kova_sl_live_reg_insert(void* sched, void* task) {
    if (!sched || !task) return;
    sl_sched_platform_t* sp = sl_sched_platform_from_view(sched);
    sl_task_platform_t* tp = sl_plat(task);
    if (!sp->live_shards || sp->live_shard_count == 0u || !tp) return;
    /* Slab-recycled tasks stay registered across their scheduler's lifetime. */
    if (KEEL_LIKELY(tp->live_linked != 0u)) return;
    size_t mask = sp->live_shard_count - 1u;
    uint32_t base = (g_live_rr++) & (uint32_t)mask;
    uint32_t idx = base;
    sl_live_task_shard_t* shard = &sp->live_shards[idx];
    bool locked = false;
    for (size_t probe = 0; probe < 4u && probe < sp->live_shard_count; ++probe) {
        idx = (uint32_t)((base + probe) & mask);
        shard = &sp->live_shards[idx];
        if (keel_lightlock_trylock(&shard->lock)) {
            locked = true;
            break;
        }
    }
    if (!locked) {
        idx = base;
        shard = &sp->live_shards[idx];
        keel_lightlock_lock(&shard->lock);
    }
    if (!tp->live_linked) {
        _Atomic(void*)* found = NULL;
        /* Fast path 1: O(1) bump into tail chunk with cache-line-spread slot index. */
        if (shard->tail && shard->tail_used < SL_LIVE_CHUNK_CAP) {
            found = &shard->tail->slots[sl_live_slot_perm(shard->tail_used++)];
        } else {
            /* Fast path 2: reuse a freed slot starting at scan cursor (bounded O(1): 8 lines). */
            sl_live_chunk_t* sc = shard->scan_chunk ? shard->scan_chunk : shard->head;
            size_t pos = shard->scan_idx;
            if (sc) {
                for (size_t checked = 0; checked < 8u; ++checked) {
                    size_t phys = sl_live_slot_perm(pos);
                    if (atomic_load_explicit(&sc->slots[phys], memory_order_acquire) == NULL) {
                        found = &sc->slots[phys];
                        if (++pos == SL_LIVE_CHUNK_CAP) {
                            pos = 0u;
                            sc = sc->next ? sc->next : shard->head;
                        }
                        shard->scan_chunk = sc;
                        shard->scan_idx = pos;
                        break;
                    }
                    if (++pos == SL_LIVE_CHUNK_CAP) {
                        pos = 0u;
                        sc = sc->next ? sc->next : shard->head;
                    }
                }
                if (!found) {
                    shard->scan_chunk = sc;
                    shard->scan_idx = pos;
                }
            }
            if (!found) {
                sl_live_chunk_t* ch = sl_live_chunk_append(shard);
                if (!ch) {
                    keel_lightlock_unlock(&shard->lock);
                    keel_rt_fatal_trap("out of memory growing live task registry shard");
                    return;
                }
                if (!shard->scan_chunk) {
                    shard->scan_chunk = ch;
                    shard->scan_idx = 0u;
                }
                shard->tail_used = 1u;
                found = &ch->slots[sl_live_slot_perm(0u)];
            }
        }
        atomic_store_explicit(found, task, memory_order_release);
        tp->live_shard = idx;
        tp->live_slot_ptr = found;
        tp->live_linked = 1u;
        W2_INC(g_w2_live_reg_inserts);
    }
    keel_lightlock_unlock(&shard->lock);
}

void kova_sl_live_reg_remove(void* sched, void* task) {
    if (!sched || !task) return;
    sl_sched_platform_t* sp = sl_sched_platform_from_view(sched);
    sl_task_platform_t* tp = sl_plat(task);
    if (!sp->live_shards || sp->live_shard_count == 0u || !tp) return;
    _Atomic(void*)* slot_ptr = tp->live_slot_ptr;
    if (!slot_ptr || !tp->live_linked) return;
    uint32_t idx = tp->live_shard;
    if (idx >= sp->live_shard_count) return;
    sl_live_task_shard_t* shard = &sp->live_shards[idx];
    tp->live_slot_ptr = NULL;
    tp->live_linked = 0u;
    /* Lock-free removal: store(NULL) then seq_cst fence before reading enum_active. */
    atomic_store_explicit(slot_ptr, NULL, memory_order_release);
    atomic_thread_fence(memory_order_seq_cst);
    W2_INC(g_w2_live_reg_removes);
    if (KEEL_UNLIKELY(atomic_load_explicit(&shard->enum_active, memory_order_acquire) != 0u)) {
        /* Synchronize with any concurrent retire_all scanning this shard. */
        keel_lightlock_lock(&shard->lock);
        keel_lightlock_unlock(&shard->lock);
        while (atomic_load_explicit(&tp->enum_refs, memory_order_acquire) != 0u) {
            keel_wait_spin_yield();
        }
    }
}

size_t kova_sl_live_reg_count(void* sched) {
    if (!sched) return 0u;
    sl_sched_platform_t* sp = sl_sched_platform_from_view(sched);
    if (!sp->live_shards) return 0u;
    size_t total = 0u;
    for (size_t i = 0; i < sp->live_shard_count; ++i) {
        sl_live_task_shard_t* shard = &sp->live_shards[i];
        atomic_fetch_add_explicit(&shard->enum_active, 1u, memory_order_seq_cst);
        atomic_thread_fence(memory_order_seq_cst);
        keel_lightlock_lock(&shard->lock);
        for (sl_live_chunk_t* ch = shard->head; ch; ch = ch->next) {
            for (size_t k = 0; k < SL_LIVE_CHUNK_CAP; ++k) {
                void* cur = atomic_load_explicit(&ch->slots[k], memory_order_acquire);
                if (cur) {
                    sl_task_platform_t* tp = sl_task_platform_of((sl_task_view_t*)cur);
                    if (kova_tc_phase(atomic_load_explicit(&tp->ctrl, memory_order_acquire)) != KOVA_TC_DONE) {
                        ++total;
                    }
                }
            }
        }
        keel_lightlock_unlock(&shard->lock);
        atomic_fetch_sub_explicit(&shard->enum_active, 1u, memory_order_release);
    }
    return total;
}

void kova_sl_live_reg_retire_all(void* sched) {
    if (!sched) return;
    sl_sched_platform_t* sp = sl_sched_platform_from_view(sched);
    if (!sp->live_shards) return;
    /* R-S3: Quiesce in-flight submissions before the first destructive
     * enumeration so a submitter cannot reinitialize a recycled slab slot
     * concurrently with retire_all scanning it. */
    keel_sl_sched_layout_t* s = (keel_sl_sched_layout_t*)sched;
    while (atomic_load_explicit(&s->in_flight_submits, memory_order_acquire) != 0u) {
        keel_wait_spin_yield();
    }
    enum { BATCH_CAP = 64 };
    for (size_t i = 0; i < sp->live_shard_count; ++i) {
        sl_live_task_shard_t* shard = &sp->live_shards[i];
        atomic_fetch_add_explicit(&shard->enum_active, 1u, memory_order_seq_cst);
        atomic_thread_fence(memory_order_seq_cst);
        sl_live_chunk_t* cur_chunk = NULL;
        size_t cur_idx = 0u;
        bool initialized_cursor = false;
        for (;;) {
            void* batch[BATCH_CAP];
            size_t n = 0u;
            bool more = false;
            keel_lightlock_lock(&shard->lock);
            if (!initialized_cursor) {
                cur_chunk = shard->head;
                cur_idx = 0u;
                initialized_cursor = true;
            }
            while (cur_chunk && !more) {
                while (cur_idx < SL_LIVE_CHUNK_CAP) {
                    void* cur = atomic_load_explicit(&cur_chunk->slots[cur_idx], memory_order_acquire);
                    if (cur) {
                        /* Compute fixed-offset platform directly (never NULL even across slab reuse). */
                        sl_task_platform_t* tp = sl_task_platform_of((sl_task_view_t*)cur);
                        keel_sl_task_layout_t* t = (keel_sl_task_layout_t*)cur;
                        uint64_t ctrl = atomic_load_explicit(&tp->ctrl, memory_order_seq_cst);
                        uint32_t ph = kova_tc_phase(ctrl);
                        uint8_t destr = atomic_load_explicit(&t->run.destroying,
                                                             memory_order_acquire);
                        uint8_t fdestr = atomic_load_explicit(&tp->force_destroy,
                                                              memory_order_acquire);
                        if (!destr && !fdestr && ph != KOVA_TC_COMPLETING && ph != KOVA_TC_DONE &&
                            atomic_load_explicit(&tp->wait_mode, memory_order_acquire) == KOVA_WAIT_MODE_ATOMIC) {
                            if (n < BATCH_CAP) {
                                atomic_fetch_add_explicit(&tp->enum_refs, 1u, memory_order_relaxed);
                                batch[n++] = cur;
                            } else {
                                more = true;
                                break;
                            }
                        }
                    }
                    ++cur_idx;
                }
                if (!more) {
                    cur_chunk = cur_chunk->next;
                    cur_idx = 0u;
                }
            }
            /* Release shard lock BEFORE calling any cancellation callbacks! */
            keel_lightlock_unlock(&shard->lock);
            if (n == 0u) break;
            for (size_t j = 0; j < n; ++j) {
                (void)kova_sl_task_cancel_atomic(batch[j], true);
                atomic_fetch_sub_explicit(&sl_task_platform_of((sl_task_view_t*)batch[j])->enum_refs, 1u, memory_order_release);
            }
            if (!more) break;
        }
        atomic_fetch_sub_explicit(&shard->enum_active, 1u, memory_order_release);
    }
}
