#pragma once

#include "kova/runtime/rt_stackless.h"

#if !defined(__wasm__)
#include "kova/runtime/rt_conc.h"
#include "kova/runtime/task_layout_consts.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_obs_stub.h"
#include "rt_causal_internal.h"
#include "rt053_hooks.h"
#include "rt_task_local_internal.h"
#include "task_envelope.h"

struct keel_vscope;

/* Sync dual-entry condvar wait block attached only during keel_sl_block_on_frame. */
typedef struct keel_sl_sync_wait {
    keel_os_mutex_t gate;
    keel_os_cond_t cond;
    _Atomic size_t refs;
    keel_carrier_waker_t carrier;
    bool notified;
    int64_t status;
    int64_t result;
    struct keel_cancel_state* saved_cancel;
} keel_sl_sync_wait_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    keel_task_ctx_t* owner;
    uint64_t state[55]; /* SlWaitState (432B, 440B headroom), checked before registration */
    uint64_t deadline_ns;
    int32_t* out;
    int64_t* wide_out;
    void* extra_ptr;
    void* sf_flight;
    void** token_out;
    int64_t* value_out;
    bool* shared_out;
    int64_t scope_handle;
    int32_t phase;
    uint32_t kind;
    bool armed;
    bool draining;
    bool uninterruptible;
} sl_waitop_frame_t;

#define KEEL_TASK_SLAB_CACHE_CAP     256u
#define KEEL_TASK_SLAB_SPILL_CAP     1024u

typedef struct keel_frame_cleanup_mark {
    struct keel_frame_cleanup_mark* prev;
    keel_coro_frame_hdr_t* frame;
    keel_cleanup_node_t* base;
} keel_frame_cleanup_mark_t;

typedef struct keel_sl_task_cancel_box {
    keel_cancel_state_t state;
    _Atomic size_t      refs;
    _Atomic uint8_t     notified;
} keel_sl_task_cancel_box_t;
_Static_assert(offsetof(keel_sl_task_cancel_box_t, state) == 0,
               "keel_sl_task_cancel_box_t.state must be at offset 0");

/* Cold task state: lazily allocated on first use of isolation,
 * causal error breadcrumbs, extended cancellation, or frame cleanup marks. */
typedef struct keel_task_cold {
    keel_isolation_state_t      isolation;
    keel_task_causal_slot_t     causal;
    keel_sl_task_cancel_box_t*  task_cancel_box;
    keel_cancel_state_t         shield_cancel;
    keel_frame_cleanup_mark_t*  frame_cleanups;
    keel_cleanup_node_t*        block_on_cleanup_floor;
} keel_task_cold_t;

enum {
    KEEL_SL_WAIT_IDLE    = 0u,
    KEEL_SL_WAIT_ARMED   = 1u,
    KEEL_SL_WAIT_CLAIMED = 2u,
    KEEL_SL_WAIT_READY   = 3u,
};

/* Unified TaskLocalCtx: embedded inside sl_task_platform_t for scheduled tasks,
 * or stack-allocated inside keel_sl_block_on_frame for sync dual-entry callers.
 * Travels with the task across carrier worker migrations via one TLS pointer swap. */
struct keel_task_ctx {
    /* Hot trampoline & frame allocation cacheline (bytes 0..63 on 64-bit). */
    keel_coro_frame_hdr_t*    active_frame;       /* +0   current leaf frame (NULL == done) */
    keel_async_frame_hdr_t*   frame_head;         /* +8   == &active_frame->async_hdr (LLDB/backtrace head) */
    keel_task_frame_arena_t   arena;              /* +16  (32B) callee-allocated bump slab */
    void*                     sched_task_view;    /* +48  sl_task_view_t* (NULL in sync block_on mode) */
    uintptr_t                 pin_worker_tls;     /* +56  non-zero => pinned to specific OS worker */

    /* Unified context stacks — travel WITH task across carrier migrations. */
    keel_context_frame_t      ctx_frame;          /* +64  shared_write_lock_depth, domain, mem_mgr, cancel_state, deadline_ns */
    keel_context_frame_t*     ctx_frame_ptr;      /* +112 always initialized to &ctx_frame */
    _Atomic(keel_task_cold_t*) cold;              /* +120 lazily allocated cold state (seq_cst Dekker publish) */
    keel_task_envelope_64b_t  envelope;           /* +128 64B obs trace/span/owner envelope (64B aligned, 0B pad) */
    keel_scope_stacks_t*      scopes;             /* +192 lazily allocated mem/ctx/err/task evidence stacks */
    keel_cleanup_node_t*      cleanup_top;        /* +200 per-task defer/evidence cleanup chain */
    keel_task_local_t*        task_local;         /* +208 immutable refcounted task-local snapshot */
    struct keel_vscope*       vthread_scope;      /* +216 active structured TaskScope */

    /* M23 entry closure & park state (strictly stage-disjoint: init_* is read and
     * cleared before m23_started transitions 0 -> 1; park_* is written only after). */
    union {
        struct {
            keel_sl_init_fn_t         init_fn;            /* +224 */
            void*                     init_arg;           /* +232 */
            void*                     init_out;           /* +240 */
        };
        struct {
            void                    (*park_cancel_fn)(void*); /* +224 optional cancel hook */
            void*                     park_cancel_arg;    /* +232 argument for park_cancel_fn */
            uint64_t                  park_deadline_ns;   /* +240 deadline for TIMER / WAIT_OP / REACTOR */
        };
    };
    _Atomic(keel_sl_sync_wait_t*) sync_wait;      /* +248 */
    struct keel_task_ctx*     saved_ctx;          /* +256 previous TLS ctx saved on bind */

    /* Hot park & cancellation scalars. */
    _Atomic int64_t           wait_status;        /* +264 latched wait status / outcome */
    _Atomic int64_t           wait_result;        /* +272 latched wait payload / fd / byte count */
    uint64_t                  cancel_shield_deadline; /* +280 */
    _Atomic uint32_t          canceled;           /* +288 */
    uint32_t                  cancel_shield_depth;/* +292 */
    uint8_t                   park_kind;          /* +296 keel_sl_park_kind_t */
    _Atomic uint8_t           wait_phase;         /* +297 KEEL_SL_WAIT_* completion latch */
    uint8_t                   is_m23_frame;       /* +298 1 when task runs M23 2-arg $sl_init/$sl_resume */
    uint8_t                   m23_started;        /* +299 1 after init_fn has been invoked */
    uint32_t                  draining_frames;    /* +300 active managed defer frame count */
    uint32_t                  cleanup_depth;      /* +304 nested cleanup shield depth */
    uint8_t                   cancelled_exit;     /* +308 latched cancellation bit during cleanup */
    uint8_t                   is_sync_block_on;   /* +309 1 when driven by keel_sl_block_on_frame */
    uint8_t                   inline_frame_in_use;/* +310 1 when 192B inline frame slot is occupied */
    uint8_t                   inline_frame_enabled;/* +311 1 when inline_frame immediately follows ctx */
    sl_waitop_frame_t*        single_wait;        /* +312 lazy standalone single-wait frame (owner-only alloc) */

    /* Reusable wait registration primitives (addresses exposed via sl_task_view_t). */
    keel_wait_op_t            wait_op;            /* +320 (104B) */
    keel_carrier_wait_node_t  wait_node;          /* +424 (56B) */
};

static inline void* keel_task_ctx_inline_frame(const keel_task_ctx_t* ctx) {
    return (ctx && ctx->inline_frame_enabled)
        ? (void*)((const uint8_t*)ctx + KEEL_TASK_CTX_PAYLOAD_BYTES)
        : NULL;
}

static inline bool keel_task_ctx_has_park_cancel(const keel_task_ctx_t* ctx) {
    return ctx && (!ctx->is_m23_frame || ctx->m23_started) && ctx->park_cancel_fn != NULL;
}

static inline void keel_sl_wait_phase_begin(keel_task_ctx_t* ctx) {
    if (!ctx) return;
    atomic_store_explicit(&ctx->wait_status, 0, memory_order_relaxed);
    atomic_store_explicit(&ctx->wait_result, 0, memory_order_relaxed);
    atomic_store_explicit(&ctx->wait_phase, KEEL_SL_WAIT_ARMED, memory_order_release);
}

static inline void keel_sl_wait_phase_ensure_armed(keel_task_ctx_t* ctx) {
    if (!ctx) return;
    uint8_t expected = KEEL_SL_WAIT_IDLE;
    (void)atomic_compare_exchange_strong_explicit(&ctx->wait_phase, &expected,
                                                  KEEL_SL_WAIT_ARMED,
                                                  memory_order_release,
                                                  memory_order_relaxed);
}

static inline bool keel_sl_wait_try_publish(keel_task_ctx_t* ctx, int64_t status, int64_t result) {
    if (!ctx) return false;
    uint8_t expected = KEEL_SL_WAIT_ARMED;
    if (!atomic_compare_exchange_strong_explicit(&ctx->wait_phase, &expected,
                                                 KEEL_SL_WAIT_CLAIMED,
                                                 memory_order_acq_rel,
                                                 memory_order_acquire)) {
        return false;
    }
    atomic_store_explicit(&ctx->wait_status, status, memory_order_relaxed);
    atomic_store_explicit(&ctx->wait_result, result, memory_order_relaxed);
    atomic_store_explicit(&ctx->wait_phase, KEEL_SL_WAIT_READY, memory_order_release);
    return true;
}

static inline bool keel_sl_wait_consume(keel_task_ctx_t* ctx, int64_t* out_status, int64_t* out_result) {
    if (!ctx) return false;
    if (atomic_load_explicit(&ctx->wait_phase, memory_order_acquire) != KEEL_SL_WAIT_READY) {
        return false;
    }
    if (out_status) *out_status = atomic_load_explicit(&ctx->wait_status, memory_order_relaxed);
    if (out_result) *out_result = atomic_load_explicit(&ctx->wait_result, memory_order_relaxed);
    atomic_store_explicit(&ctx->wait_phase, KEEL_SL_WAIT_IDLE, memory_order_release);
    return true;
}

static inline void keel_sl_wait_phase_reset(keel_task_ctx_t* ctx) {
    if (!ctx) return;
    atomic_store_explicit(&ctx->wait_phase, KEEL_SL_WAIT_IDLE, memory_order_release);
}

keel_task_cold_t* keel_task_ctx_cold(keel_task_ctx_t* ctx);
void keel_task_ctx_notify_canceled(keel_task_ctx_t* ctx);
static inline keel_task_cold_t* keel_task_ctx_cold_ro(const keel_task_ctx_t* ctx) {
    return ctx ? atomic_load_explicit(&ctx->cold, memory_order_acquire) : NULL;
}
static inline keel_isolation_state_t* keel_task_ctx_isolation_ro(const keel_task_ctx_t* ctx) {
    keel_task_cold_t* cold = keel_task_ctx_cold_ro(ctx);
    return cold ? &cold->isolation : NULL;
}
static inline keel_isolation_state_t* keel_task_ctx_isolation(keel_task_ctx_t* ctx) {
    keel_task_cold_t* cold = keel_task_ctx_cold(ctx);
    return cold ? &cold->isolation : NULL;
}
static inline keel_task_causal_slot_t* keel_task_ctx_causal_peek(const keel_task_ctx_t* ctx) {
    keel_task_cold_t* cold = keel_task_ctx_cold_ro(ctx);
    return cold ? &cold->causal : NULL;
}
static inline keel_task_causal_slot_t* keel_task_ctx_causal_ensure(keel_task_ctx_t* ctx) {
    keel_task_cold_t* cold = keel_task_ctx_cold(ctx);
    return cold ? &cold->causal : NULL;
}
static inline keel_task_causal_slot_t* keel_task_ctx_causal(keel_task_ctx_t* ctx) {
    return keel_task_ctx_causal_ensure(ctx);
}
static inline keel_cancel_state_t* keel_task_ctx_task_cancel(keel_task_ctx_t* ctx) {
    keel_task_cold_t* cold = keel_task_ctx_cold(ctx);
    return (cold && cold->task_cancel_box) ? &cold->task_cancel_box->state : NULL;
}
keel_cancel_state_t* keel_task_ctx_task_cancel_retain(keel_task_ctx_t* ctx);
void keel_task_ctx_task_cancel_release(keel_cancel_state_t* state);
static inline keel_cancel_state_t* keel_task_ctx_shield_cancel(keel_task_ctx_t* ctx) {
    keel_task_cold_t* cold = keel_task_ctx_cold(ctx);
    return cold ? &cold->shield_cancel : NULL;
}
sl_waitop_frame_t* keel_task_ctx_single_wait_ensure(keel_task_ctx_t* ctx);
void keel_task_ctx_single_wait_free(keel_task_ctx_t* ctx);
static inline sl_waitop_frame_t* keel_task_ctx_single_wait_peek(const keel_task_ctx_t* ctx) {
    return ctx ? ctx->single_wait : NULL;
}
static inline sl_waitop_frame_t* keel_task_ctx_single_wait(keel_task_ctx_t* ctx) {
    return keel_task_ctx_single_wait_ensure(ctx);
}

void kova_sl_inline_frame_record(bool hit, bool is_free);
uint64_t kova_sl_inline_frame_hits(void);

/* Poll-safe trap isolation helper implemented in keel_rt.c (KOV-2183A). */
bool keel_rt_isolate_poll_step(keel_isolated_fn fn, void* arg,
                               keel_trap_decide_fn decide, void* decide_ctx,
                               int64_t* result_out, keel_trap_info_t* trap_out,
                               keel_cleanup_node_t* cleanup_floor);

typedef struct kova_sl_slab_stats {
    uint64_t task_slab_hits;
    uint64_t task_slab_misses;
    uint64_t task_slab_local_frees;
    uint64_t task_slab_remote_frees;
    uint64_t task_slab_spill_pushes;
    uint64_t task_slab_spill_pops;
    uint64_t task_slab_overflow_frees;
    uint64_t task_slab_drain_frees;
    uint64_t inline_frame_hits;
    uint64_t inline_frame_misses;
    uint64_t inline_frame_frees;
    uint64_t cold_allocs;
    uint64_t cold_frees;
    uint64_t wait_frame_allocs;
    uint64_t wait_frame_frees;
    size_t   sizeof_task_ctx;
    size_t   sizeof_task_cold;
    size_t   sizeof_wait_frame;
    size_t   sizeof_task_platform;
    size_t   task_alloc_bytes;
} kova_sl_slab_stats_t;

void kova_sl_slab_stats_reset(void);
void kova_sl_slab_stats_read(kova_sl_slab_stats_t* out);

/* Sharded per-worker diagnostic counters (A6). */
void kova_sl_stat_add(size_t index, int64_t delta);
int64_t kova_sl_stat_sum(size_t index);
void kova_sl_stat_read_all(int64_t out[5]);
void kova_sl_stat_reset_all(void);

/* Timeout trap registry probe diagnostics (A4). */
uint64_t kova_sl_timeout_trap_probe_count(void);
void kova_sl_timeout_trap_probe_reset(void);
uint32_t kova_sl_timeout_trap_count(void);

#if defined(__LP64__) || defined(_WIN64) || defined(__aarch64__) || defined(__x86_64__)
_Static_assert(sizeof(void*) == 8, "stackless ABI requires 64-bit pointers");
_Static_assert(sizeof(keel_coro_frame_hdr_t) == 48, "KeelCoroFrameHeader must be 48 bytes");
_Static_assert(offsetof(keel_coro_frame_hdr_t, resume_fn) == 0, "KeelCoroFrameHeader.resume_fn @ +0");
_Static_assert(offsetof(keel_coro_frame_hdr_t, destroy_fn) == 8, "KeelCoroFrameHeader.destroy_fn @ +8");
_Static_assert(offsetof(keel_coro_frame_hdr_t, async_hdr) == 16, "KeelCoroFrameHeader.async_hdr @ +16");
_Static_assert(offsetof(keel_coro_frame_hdr_t, state) == 40, "KeelCoroFrameHeader.state @ +40");
_Static_assert(offsetof(keel_coro_frame_hdr_t, flags) == 44, "KeelCoroFrameHeader.flags @ +44");
_Static_assert(sizeof(keel_async_slab_chunk_t) == 32, "TaskFrameArena chunk header must be 32 bytes");
_Static_assert(offsetof(keel_task_ctx_t, active_frame) == 0, "TaskLocalCtx.active_frame @ +0");
_Static_assert(offsetof(keel_task_ctx_t, frame_head) == 8, "TaskLocalCtx.frame_head @ +8");
_Static_assert(offsetof(keel_task_ctx_t, arena) == 16, "TaskLocalCtx.arena @ +16");
_Static_assert(offsetof(keel_task_ctx_t, sched_task_view) == 48, "TaskLocalCtx.sched_task_view @ +48");
_Static_assert(offsetof(keel_task_ctx_t, pin_worker_tls) == 56, "TaskLocalCtx.pin_worker_tls @ +56");
_Static_assert(offsetof(keel_task_ctx_t, ctx_frame) == 64, "TaskLocalCtx.ctx_frame @ +64");
_Static_assert(offsetof(keel_task_ctx_t, ctx_frame_ptr) == 112, "TaskLocalCtx.ctx_frame_ptr @ +112");
_Static_assert(offsetof(keel_task_ctx_t, cold) == 120, "TaskLocalCtx.cold @ +120");
_Static_assert(offsetof(keel_task_ctx_t, envelope) == 128, "TaskLocalCtx.envelope @ +128");
_Static_assert(offsetof(keel_task_ctx_t, wait_status) == 264, "TaskLocalCtx.wait_status @ +264");
_Static_assert(offsetof(keel_task_ctx_t, wait_result) == 272, "TaskLocalCtx.wait_result @ +272");
_Static_assert(offsetof(keel_task_ctx_t, cancel_shield_deadline) == 280, "TaskLocalCtx.cancel_shield_deadline @ +280");
_Static_assert(offsetof(keel_task_ctx_t, canceled) == 288, "TaskLocalCtx.canceled @ +288");
_Static_assert(offsetof(keel_task_ctx_t, cancel_shield_depth) == 292, "TaskLocalCtx.cancel_shield_depth @ +292");
_Static_assert(offsetof(keel_task_ctx_t, park_kind) == 296, "TaskLocalCtx.park_kind @ +296");
_Static_assert(offsetof(keel_task_ctx_t, wait_phase) == 297, "TaskLocalCtx.wait_phase @ +297");
_Static_assert(offsetof(keel_task_ctx_t, is_m23_frame) == 298, "TaskLocalCtx.is_m23_frame @ +298");
_Static_assert(offsetof(keel_task_ctx_t, m23_started) == 299, "TaskLocalCtx.m23_started @ +299");
_Static_assert(offsetof(keel_task_ctx_t, draining_frames) == 300, "TaskLocalCtx.draining_frames @ +300");
_Static_assert(offsetof(keel_task_ctx_t, cleanup_depth) == 304, "TaskLocalCtx.cleanup_depth @ +304");
_Static_assert(offsetof(keel_task_ctx_t, cancelled_exit) == 308, "TaskLocalCtx.cancelled_exit @ +308");
_Static_assert(offsetof(keel_task_ctx_t, is_sync_block_on) == 309, "TaskLocalCtx.is_sync_block_on @ +309");
_Static_assert(offsetof(keel_task_ctx_t, inline_frame_in_use) == 310, "TaskLocalCtx.inline_frame_in_use @ +310");
_Static_assert(offsetof(keel_task_ctx_t, inline_frame_enabled) == 311, "TaskLocalCtx.inline_frame_enabled @ +311");
_Static_assert(offsetof(keel_task_ctx_t, single_wait) == 312, "TaskLocalCtx.single_wait @ +312");
_Static_assert(offsetof(keel_task_ctx_t, wait_op) == 320, "TaskLocalCtx.wait_op @ +320");
_Static_assert(offsetof(keel_task_ctx_t, wait_node) == 424, "TaskLocalCtx.wait_node @ +424");
_Static_assert(sizeof(_Atomic int64_t) == 8 && _Alignof(_Atomic int64_t) == 8, "atomic wait payload layout");
_Static_assert(sizeof(_Atomic uint8_t) == 1 && _Alignof(_Atomic uint8_t) == 1, "atomic wait_phase layout");
_Static_assert(KEEL_SL_PARK_NONE >= 0 && KEEL_SL_PARK_NONE <= UINT8_MAX, "park_kind NONE fits u8");
_Static_assert(KEEL_SL_PARK_YIELD >= 0 && KEEL_SL_PARK_YIELD <= UINT8_MAX, "park_kind YIELD fits u8");
_Static_assert(KEEL_SL_PARK_TIMER >= 0 && KEEL_SL_PARK_TIMER <= UINT8_MAX, "park_kind TIMER fits u8");
_Static_assert(KEEL_SL_PARK_WAIT_OP >= 0 && KEEL_SL_PARK_WAIT_OP <= UINT8_MAX, "park_kind WAIT_OP fits u8");
_Static_assert(KEEL_SL_PARK_REACTOR >= 0 && KEEL_SL_PARK_REACTOR <= UINT8_MAX, "park_kind REACTOR fits u8");
_Static_assert(KEEL_SL_PARK_OFFLOAD >= 0 && KEEL_SL_PARK_OFFLOAD <= UINT8_MAX, "park_kind OFFLOAD fits u8");
_Static_assert(offsetof(keel_task_ctx_t, wait_node) + sizeof(keel_carrier_wait_node_t) == KEEL_TASK_CTX_PAYLOAD_BYTES,
               "TaskLocalCtx trailing alignment padding overlaps inline_frame");
_Static_assert(sizeof(keel_task_ctx_t) == 512, "TaskLocalCtx padded to 64B envelope alignment");

/* The stackless Kova implementation addresses these records by byte offset.
 * Keep a C mirror beside the constants in runtime/coro/stackless.kova so a
 * change to either side fails during compilation. */
#if !defined(KEEL_LIKELY)
#if defined(__GNUC__) || defined(__clang__)
#define KEEL_LIKELY(x)   __builtin_expect(!!(x), 1)
#define KEEL_UNLIKELY(x) __builtin_expect(!!(x), 0)
#else
#define KEEL_LIKELY(x)   (x)
#define KEEL_UNLIKELY(x) (x)
#endif
#endif

typedef struct keel_sl_sched_layout {
    uint64_t gate;
    uint64_t park;
    uint64_t timers;
    uint64_t pool;
    uint64_t ready_head;
    uint64_t ready_tail;
    uint64_t wait_head;
    uint64_t wait_tail;
    _Atomic uint64_t active;
    uint64_t spawned;
    uint64_t completed;
    uint64_t limit;
    uint64_t owns_pool;
    uint8_t local;
    uint8_t shutdown;
    uint8_t draining;
    uint8_t reserved[5];
    uint64_t owner;
    _Atomic uint64_t ready_count;
    uint64_t rejected_cap, admission;
    _Atomic uint64_t cleanup_count;
    uint64_t parked_count;
    _Atomic uint64_t in_flight_submits;
    uint64_t drain_wakes;
} keel_sl_sched_layout_t;

/* The same intrusive header travels between local, injected, pinned and
 * stolen work. Only the owner mutates budget. The poll state is atomic. */
typedef struct keel_run_header {
    uint64_t next_ready;
    uint64_t prev_wait;
    uint64_t next_wait;
    _Atomic uint32_t state;
    uint8_t budget;
    uint8_t timer_armed;
    _Atomic uint8_t wait_armed;
    _Atomic uint8_t destroying;
    _Atomic uint8_t wait_linked;
    uint8_t facts;
    uint16_t delivery;
    _Atomic uint32_t obs_wait_gen;
    uint64_t pin;
} keel_run_header_t;
_Static_assert(sizeof(keel_run_header_t) <= 64, "runnable header fits one cache line");

struct sl_task_view;
void* kova_sl_task_alloc(size_t bytes);
void* kova_sl_task_alloc_for_sched(void* sched, size_t bytes);
void kova_sl_task_free(struct sl_task_view* view);
void kova_sl_task_recycle(struct sl_task_view* view);
void kova_sl_sched_free(void* sched);
void kova_sl_sched_bind_pool(void* sched, void* pool);
struct ws_worker;
void kova_sl_publish_trim_handle(keel_ws_sched_t* pool, uintptr_t handle);
uint64_t kova_sl_worker_idle(struct ws_worker* worker, uint64_t deadline);
uint64_t kova_sl_slab_idle(void* sched, uint64_t now);
bool kova_task_block_cache(keel_task_ctx_t* ctx, void** token);
void kova_task_block_evict(void** token);

typedef struct keel_sl_task_layout {
    uint64_t reserved_prefix[5];
    uint64_t slab;
    uint64_t envelope;
    uint64_t causal;
    uint64_t local_slot;
    uint64_t wait_op;
    uint64_t wait_node;
    uint64_t sched;
    uint64_t entry;
    uint64_t arg;
    uint64_t handle;
    uint64_t frame_head;
    uint64_t carrier;
    uint64_t deadline;
    _Atomic int64_t status;
    uint64_t wait_channel;
    keel_run_header_t run;
    uint64_t reactor_timer;
    uint64_t reactor_timer_slot;
    uint64_t reactor_timer_extra;
    uint64_t sched_deadline_ns;
    uint8_t sched_priority;
    uint8_t sched_flags;
    uint8_t sched_reserved[2];
    uint32_t cancel_inflight;
    _Atomic uintptr_t mail_next;
    uint64_t bytes; /* Offset marker only. Platform storage starts here. */
} keel_sl_task_layout_t;

typedef struct keel_sl_reactor_node_layout {
    uint64_t handle;
    uint64_t slot;
    uint64_t next;
} keel_sl_reactor_node_layout_t;

_Static_assert(offsetof(keel_sl_sched_layout_t, gate) == 0, "StacklessSched.gate @ +0");
_Static_assert(offsetof(keel_sl_sched_layout_t, park) == 8, "StacklessSched.park @ +8");
_Static_assert(offsetof(keel_sl_sched_layout_t, timers) == 16, "StacklessSched.timers @ +16");
_Static_assert(offsetof(keel_sl_sched_layout_t, pool) == 24, "StacklessSched.pool @ +24");
_Static_assert(offsetof(keel_sl_sched_layout_t, ready_head) == 32, "StacklessSched.ready_head @ +32");
_Static_assert(offsetof(keel_sl_sched_layout_t, ready_tail) == 40, "StacklessSched.ready_tail @ +40");
_Static_assert(offsetof(keel_sl_sched_layout_t, wait_head) == 48, "StacklessSched.wait_head @ +48");
_Static_assert(offsetof(keel_sl_sched_layout_t, wait_tail) == 56, "StacklessSched.wait_tail @ +56");
_Static_assert(offsetof(keel_sl_sched_layout_t, active) == 64, "StacklessSched.active @ +64");
_Static_assert(offsetof(keel_sl_sched_layout_t, spawned) == 72, "StacklessSched.spawned @ +72");
_Static_assert(offsetof(keel_sl_sched_layout_t, completed) == 80, "StacklessSched.completed @ +80");
_Static_assert(offsetof(keel_sl_sched_layout_t, limit) == 88, "StacklessSched.limit @ +88");
_Static_assert(offsetof(keel_sl_sched_layout_t, owns_pool) == 96, "StacklessSched.owns_pool @ +96");
_Static_assert(offsetof(keel_sl_sched_layout_t, local) == 104, "StacklessSched.local @ +104");
_Static_assert(offsetof(keel_sl_sched_layout_t, shutdown) == 105, "StacklessSched.shutdown @ +105");
_Static_assert(offsetof(keel_sl_sched_layout_t, draining) == 106, "StacklessSched.draining @ +106");
_Static_assert(offsetof(keel_sl_sched_layout_t, owner) == 112, "StacklessSched.owner @ +112");
_Static_assert(offsetof(keel_sl_sched_layout_t, parked_count) == 152, "StacklessSched.parked_count");
_Static_assert(offsetof(keel_sl_sched_layout_t, in_flight_submits) == 160,
               "StacklessSched.in_flight_submits @ +160");
_Static_assert(offsetof(keel_sl_sched_layout_t, drain_wakes) == 168, "StacklessSched.drain_wakes @ +168");
_Static_assert(sizeof(keel_sl_sched_layout_t) == 176, "StacklessSched size");

_Static_assert(offsetof(keel_sl_task_layout_t, slab) == 40, "StacklessTask.slab @ +40");
_Static_assert(offsetof(keel_sl_task_layout_t, envelope) == 48, "StacklessTask.envelope @ +48");
_Static_assert(offsetof(keel_sl_task_layout_t, causal) == 56, "StacklessTask.causal @ +56");
_Static_assert(offsetof(keel_sl_task_layout_t, local_slot) == 64, "StacklessTask.local_slot @ +64");
_Static_assert(offsetof(keel_sl_task_layout_t, wait_op) == 72, "StacklessTask.wait_op @ +72");
_Static_assert(offsetof(keel_sl_task_layout_t, wait_node) == 80, "StacklessTask.wait_node @ +80");
_Static_assert(offsetof(keel_sl_task_layout_t, sched) == 88, "StacklessTask.sched @ +88");
_Static_assert(offsetof(keel_sl_task_layout_t, entry) == 96, "StacklessTask.entry @ +96");
_Static_assert(offsetof(keel_sl_task_layout_t, arg) == 104, "StacklessTask.arg @ +104");
_Static_assert(offsetof(keel_sl_task_layout_t, handle) == 112, "StacklessTask.handle @ +112");
_Static_assert(offsetof(keel_sl_task_layout_t, frame_head) == 120, "StacklessTask.frame_head @ +120");
_Static_assert(offsetof(keel_sl_task_layout_t, carrier) == 128, "StacklessTask.carrier @ +128");
_Static_assert(offsetof(keel_sl_task_layout_t, deadline) == 136, "StacklessTask.deadline @ +136");
_Static_assert(offsetof(keel_sl_task_layout_t, status) == 144, "StacklessTask.status @ +144");
_Static_assert(offsetof(keel_sl_task_layout_t, wait_channel) == 152, "StacklessTask.wait_channel @ +152");
_Static_assert(offsetof(keel_sl_task_layout_t, run.next_ready) == 160, "StacklessTask.next_ready @ +160");
_Static_assert(offsetof(keel_sl_task_layout_t, run.prev_wait) == 168, "StacklessTask.prev_wait @ +168");
_Static_assert(offsetof(keel_sl_task_layout_t, run.next_wait) == 176, "StacklessTask.next_wait @ +176");
_Static_assert(offsetof(keel_sl_task_layout_t, run.state) == 184, "StacklessTask.state @ +184");
_Static_assert(offsetof(keel_sl_task_layout_t, run.budget) == 188, "StacklessTask.budget @ +188");
_Static_assert(offsetof(keel_sl_task_layout_t, run.timer_armed) == 189, "StacklessTask.timer_armed @ +189");
_Static_assert(offsetof(keel_sl_task_layout_t, run.wait_armed) == 190, "StacklessTask.wait_armed @ +190");
_Static_assert(offsetof(keel_sl_task_layout_t, run.destroying) == 191, "StacklessTask.destroying @ +191");
_Static_assert(offsetof(keel_sl_task_layout_t, run.wait_linked) == 192, "StacklessTask.wait_linked @ +192");
_Static_assert(offsetof(keel_sl_task_layout_t, run.facts) == 193, "facts byte");
_Static_assert(offsetof(keel_sl_task_layout_t, run.delivery) == 194, "queue lease");
_Static_assert(offsetof(keel_sl_task_layout_t, run.obs_wait_gen) == 196, "StacklessTask.obs_wait_gen @ +196");
_Static_assert(offsetof(keel_sl_task_layout_t, run.pin) == 200, "StacklessTask.pin @ +200");
_Static_assert(offsetof(keel_sl_task_layout_t, reactor_timer) == 208, "StacklessTask.reactor_timer @ +208");
_Static_assert(offsetof(keel_sl_task_layout_t, reactor_timer_slot) == 216, "StacklessTask.reactor_timer_slot @ +216");
_Static_assert(offsetof(keel_sl_task_layout_t, reactor_timer_extra) == 224, "StacklessTask.reactor_timer_extra @ +224");
_Static_assert(offsetof(keel_sl_task_layout_t, sched_deadline_ns) == 232, "StacklessTask.sched_deadline_ns @ +232");
_Static_assert(offsetof(keel_sl_task_layout_t, sched_priority) == 240, "StacklessTask.sched_priority @ +240");
_Static_assert(offsetof(keel_sl_task_layout_t, sched_flags) == 241, "StacklessTask.sched_flags @ +241");
_Static_assert(offsetof(keel_sl_task_layout_t, sched_reserved) == 242, "StacklessTask.sched_reserved @ +242");
_Static_assert(offsetof(keel_sl_task_layout_t, cancel_inflight) == 244, "StacklessTask.cancel_inflight @ +244");
_Static_assert(offsetof(keel_sl_task_layout_t, mail_next) == 248, "StacklessTask.mail_next @ +248");
_Static_assert(offsetof(keel_sl_task_layout_t, bytes) == KEEL_TASK_VIEW_BYTES, "task prefix size");

/* Publication transfers ownership. A delayed wake owns a delivery reference. */
typedef enum {
    KOVA_READY_SPAWN,
    KOVA_READY_YIELD,
    KOVA_READY_NOTIFY,
    KOVA_READY_CLEANUP
} kova_ready_reason_t;

void kova_sl_publish_claimed(
    void *sched,
    void *task,
    uint64_t generation,
    kova_ready_reason_t reason);

void kova_execution_park_begin(void *task);
void kova_execution_ready_begin(void *task);

bool kova_sl_delivery_retain(void *task, uint64_t gen);
void kova_sl_delivery_release(void *task, uint64_t gen);

void kova_sl_registration(void *task, bool enter);
bool kova_sl_channel_pending(keel_task_ctx_t *ctx);
int32_t kova_sl_channel_arm_atomic(
    void *task,
    int64_t channel,
    int64_t argument,
    bool send,
    int32_t *immediate_status);

/* Hooks borrow opaque for this drive only. A null table selects the
 * unmetered path. Drop callbacks bracket each destroy invocation. */
typedef enum {
    KOVA_M23_RUN = 0,
    KOVA_M23_CANCEL = 1
} kova_m23_mode_t;

typedef struct {
    void *opaque;
    bool (*before_resume)(void *opaque, bool can_yield);
    void (*drop_enter)(void *opaque);
    void (*drop_leave)(void *opaque);
} kova_m23_hooks_t;
KOVA_RT_LAYOUT(kova_m23_hooks_t, 32, 8);
KOVA_RT_OFFSET(kova_m23_hooks_t, opaque, 0);
KOVA_RT_OFFSET(kova_m23_hooks_t, before_resume, 8);
KOVA_RT_OFFSET(kova_m23_hooks_t, drop_enter, 16);
KOVA_RT_OFFSET(kova_m23_hooks_t, drop_leave, 24);

int32_t kova_sl_task_step_m23(struct sl_task_view *task);
int32_t kova_execution_step(struct sl_task_view *task);

int32_t kova_sl_m23_drive(
    keel_task_ctx_t *ctx,
    kova_m23_mode_t mode,
    const kova_m23_hooks_t *hooks);

_Static_assert(sizeof(((sl_waitop_frame_t *)0)->state) == 440, "wait scratch ABI");
_Static_assert(_Alignof(keel_sl_task_layout_t) == 8, "task prefix alignment");
_Static_assert(offsetof(keel_sl_task_layout_t, reserved_prefix) == 0, "task prefix");
_Static_assert(offsetof(keel_sl_task_layout_t, bytes) + KEEL_TASK_PLATFORM_BYTES ==
               KEEL_TASK_ALLOC_BYTES, "task allocation");

uint32_t kova_sl_task_begin_wait_gen(keel_task_ctx_t* ctx);
void kova_sl_task_invalidate_wait_gen(keel_task_ctx_t* ctx, uint32_t expected_gen);
uint32_t kova_sl_task_wait_gen(struct sl_task_view* view);

static inline uint32_t kova_sl_task_wake_gen(const keel_task_ctx_t* ctx) {
    return ctx && ctx->sched_task_view
        ? kova_sl_task_wait_gen((struct sl_task_view*)ctx->sched_task_view)
        : 0u;
}

_Static_assert(offsetof(keel_sl_reactor_node_layout_t, handle) == 0, "ReactorNode.handle @ +0");
_Static_assert(offsetof(keel_sl_reactor_node_layout_t, slot) == 8, "ReactorNode.slot @ +8");
_Static_assert(offsetof(keel_sl_reactor_node_layout_t, next) == 16, "ReactorNode.next @ +16");

/* ============================================================
 * Wave 2: 64-bit Generation-Protected Atomic Task Control Word
 *
 * Layout:
 *   bits  0..3  (4 bits) : phase (KOVA_TC_*)
 *   bit   4     (1 bit)  : cancel_requested (sticky)
 *   bits  5..15 (11 bits): cancel_inflight (active cancel leases, max 2047)
 *   bits 16..63 (48 bits): wait_generation (monotonic, fail-closed at MAX)
 * ============================================================ */
#define KOVA_TC_PHASE_MASK      0xFULL
#define KOVA_TC_CANCEL_REQ      (1ULL << 4)
#define KOVA_TC_INFLIGHT_SHIFT  5u
#define KOVA_TC_INFLIGHT_ONE    (1ULL << 5)
#define KOVA_TC_INFLIGHT_MASK   (0x7FFULL << 5)
#define KOVA_TC_INFLIGHT_MAX    2047u
#define KOVA_TC_GEN_SHIFT       16u
#define KOVA_TC_GEN_ONE         (1ULL << 16)
#define KOVA_TC_GEN_MASK        0xFFFFFFFFFFFFULL
#define KOVA_TC_GEN_MAX         0xFFFFFFFFFFFFULL

enum {
    KOVA_TC_RUNNING        = 0u,
    KOVA_TC_ARMING         = 1u,
    KOVA_TC_EARLY_NOTIFIED = 2u,
    KOVA_TC_PARKED         = 3u,
    KOVA_TC_READY_HELD     = 4u,
    KOVA_TC_SCHEDULED      = 5u,
    KOVA_TC_COMPLETING     = 6u,
    KOVA_TC_DONE           = 7u,
};

enum {
    KOVA_TC_PARK_PARKED     = 0,
    KOVA_TC_PARK_RESCHEDULE = 1,
    KOVA_TC_PARK_HELD       = 2,
    KOVA_TC_PARK_FALLBACK   = 3,
};

enum {
    KOVA_TC_WAKE_STALE   = 0,
    KOVA_TC_WAKE_NOOP    = 1,
    KOVA_TC_WAKE_EARLY   = 2,
    KOVA_TC_WAKE_HELD    = 3,
    KOVA_TC_WAKE_PUBLISH = 4,
};

enum {
    KOVA_TC_ABORT_OK        = 0,
    KOVA_TC_ABORT_HELD      = 1,
    KOVA_TC_ABORT_STALE     = 2,
    KOVA_TC_ABORT_EXHAUSTED = 3,
};

enum {
    KOVA_TC_CANCEL_FLAGGED  = 0,
    KOVA_TC_CANCEL_ALREADY  = 1,
    KOVA_TC_CANCEL_LEASED   = 2,
    KOVA_TC_CANCEL_OVERFLOW = 3,
};

enum {
    KOVA_WAIT_MODE_LEGACY = 0u,
    KOVA_WAIT_MODE_ATOMIC = 1u,
};

_Static_assert(sizeof(_Atomic uint64_t) == 8, "control word width");
_Static_assert((KOVA_TC_PHASE_MASK | KOVA_TC_CANCEL_REQ | KOVA_TC_INFLIGHT_MASK |
                (KOVA_TC_GEN_MASK << KOVA_TC_GEN_SHIFT)) == UINT64_MAX, "control word bits");

static inline bool
tc_cas(_Atomic uint64_t *word,
       uint64_t *old,
       uint64_t next)
{
    return atomic_compare_exchange_weak_explicit(
        word, old, next,
        memory_order_acq_rel,
        memory_order_acquire);
}

static inline uint32_t kova_tc_phase(uint64_t w) { return (uint32_t)(w & KOVA_TC_PHASE_MASK); }
static inline bool kova_tc_cancel_req(uint64_t w) { return (w & KOVA_TC_CANCEL_REQ) != 0ULL; }
static inline uint32_t kova_tc_inflight(uint64_t w) {
    return (uint32_t)((w & KOVA_TC_INFLIGHT_MASK) >> KOVA_TC_INFLIGHT_SHIFT);
}
static inline uint64_t kova_tc_gen(uint64_t w) { return (w >> KOVA_TC_GEN_SHIFT) & KOVA_TC_GEN_MASK; }
static inline uint64_t kova_tc_pack(uint32_t phase, bool cancel_req, uint32_t inflight, uint64_t gen) {
    return ((uint64_t)(phase & KOVA_TC_PHASE_MASK)) |
           (cancel_req ? KOVA_TC_CANCEL_REQ : 0ULL) |
           (((uint64_t)(inflight & KOVA_TC_INFLIGHT_MAX)) << KOVA_TC_INFLIGHT_SHIFT) |
           ((gen & KOVA_TC_GEN_MASK) << KOVA_TC_GEN_SHIFT);
}

typedef struct kova_sl_wave2_stats {
    uint64_t sched_gate_park;
    uint64_t sched_gate_wake;
    uint64_t sched_gate_resume_drain;
    uint64_t tc_park_atomic;
    uint64_t tc_wake_atomic;
    uint64_t tc_early_notified;
    uint64_t tc_ready_held;
    uint64_t tc_cancel_leases;
    uint64_t tc_cancel_overflows;
    uint64_t tc_stale_wakes;
    uint64_t tc_gen_exhaustions;
    uint64_t live_reg_inserts;
    uint64_t live_reg_removes;
    uint64_t chan1_fast_hits;
    uint64_t chan1_compact_parks;
    uint64_t chan1_direct_handoffs;
    uint64_t chan1_generic_waits;
    uint64_t lifo_inline_dispatches;
    uint64_t lifo_evictions;
} kova_sl_wave2_stats_t;

void kova_sl_wave2_stats_reset(void);
void kova_sl_wave2_stats_enable(bool enabled);
void kova_sl_wave2_stats_read(kova_sl_wave2_stats_t* out);
void kova_sl_wave2_stat_inc_gate_park(void);
void kova_sl_wave2_stat_inc_gate_wake(void);
void kova_sl_wave2_stat_inc_gate_resume_drain(void);
void kova_sl_wave2_stat_inc_lifo_inline(void);
void kova_sl_wave2_stat_inc_lifo_evict(void);
void kova_sl_wave2_stat_inc_chan1_fast(void);
void kova_sl_wave2_stat_inc_chan1_compact_park(void);
void kova_sl_wave2_stat_inc_chan1_handoff(void);
void kova_sl_wave2_stat_inc_chan1_generic(void);

/* 64-bit task control word operations (implemented in rt_stackless_pal.c). */
void kova_sl_tc_init(void* task, bool scheduled);
uint64_t kova_sl_tc_load(void* task);
bool kova_sl_tc_claim_scheduled(void* task);
uint64_t kova_sl_tc_begin_arm(void* task, bool* out_cancel_req);
int32_t kova_sl_tc_abort_arm(void* task, uint64_t expected_gen);
int32_t kova_sl_tc_commit_park(void* task, uint64_t expected_gen);
int32_t kova_sl_tc_wake_gen(void* task, uint64_t gen);
int32_t kova_sl_tc_cancel_request(void* task, bool* out_got_lease, uint64_t* out_gen);
bool kova_sl_tc_cancel_lease_release(void* task, uint64_t expected_gen);
bool kova_sl_tc_begin_complete(void* task);
void kova_sl_tc_finish_complete(void* task);
bool kova_sl_tc_complete_direct(void* task);
void kova_sl_tc_drain_leases(void* task);
bool kova_sl_tc_is_cancel_requested(void* task);
int32_t kova_sl_tc_yield_to_scheduled(void* task);
void kova_sl_tc_test_set_gen(void* task, uint64_t gen);
void kova_sl_tc_test_set_inflight(void* task, uint32_t inflight);
void kova_sl_tc_force_scheduled_locked(void* task);
void kova_sl_tc_force_parked_locked(void* task);
void kova_sl_tc_force_notified_locked(void* task);

void kova_sl_task_set_wait_mode(void* task, uint8_t mode, uint64_t active_gen);
uint8_t kova_sl_task_get_wait_mode(void* task);
uint64_t kova_sl_task_get_active_gen(void* task);
void kova_sl_wait_wake_ctrl(void* task, uint64_t gen, int32_t status);
bool kova_sl_task_cancel_atomic(void* task, bool force_destroy);
bool kova_sl_task_is_force_destroy(void* task);
bool kova_sl_task_try_park_atomic(void* sched, void* task, uint32_t park_kind);
void kova_sl_ready_publish_atomic(void* sched, void* task, bool wake);
void kova_sl_ready_publish_batch_atomic(void* sched, void** tasks, size_t count);
void kova_sl_task_tw_resume_atomic(keel_task_ctx_t* ctx);
void kova_sl_tc_wake_count_hint(void);

/* Sharded live-task ownership registry (4 * next_pow2(W) shards). */
void kova_sl_live_reg_insert(void* sched, void* task);
void kova_sl_live_reg_remove(void* sched, void* task);
size_t kova_sl_live_reg_count(void* sched);
size_t kova_sl_live_reg_shard_count(void* sched);
void kova_sl_live_reg_retire_all(void* sched);
void kova_sl_set_inline_budget(uint8_t* budget_ptr, bool* handoff_ptr);

/* Capacity-1 specialized channel (implemented in rt_stackless_park.c). */
bool kova_chan1_is(const void* ch);
void kova_chan1_lock(void* ch);
void kova_chan1_unlock(void* ch);
void* kova_chan1_create(bool permits);
void kova_chan1_destroy(void* ch);
void kova_chan1_close(void* ch);
void kova_chan1_finish_permit(void* ch, bool send, int64_t value);
int32_t kova_chan1_try_op(void* ch, bool send, bool reserve, int64_t value, int64_t* out_slot);
int32_t kova_chan1_generic_probe(void* ch, void* waiter, void* limits, void* winner, void* probe_op);
void kova_chan1_generic_register(void* ch, void* waiter);
void kova_chan1_generic_cancel(void* ch, void* op, void* wait_node);
keel_coro_frame_hdr_t* kova_chan1_sl_wait(keel_task_ctx_t* ctx, void* ch, int64_t value,
                                          int64_t* slot, bool send, bool reserve,
                                          void* cancel, int64_t deadline,
                                          int32_t* out, int64_t* wide);
int32_t kova_chan1_wait_blocking(void* ch, int64_t value, int64_t* out_slot,
                                 bool send, bool reserve, void* cancel, int64_t deadline);
#endif

keel_scope_stacks_t* keel_task_ctx_scopes(keel_task_ctx_t* ctx);
void keel_task_ctx_record_frame_cleanup(keel_task_ctx_t* ctx, keel_cleanup_node_t* prev_top);
void keel_task_ctx_drop_frame_cleanup_mark(keel_task_ctx_t* ctx, void* frame);
void keel_task_ctx_unwind_frame_cleanups(keel_task_ctx_t* ctx, void* frame, size_t bytes,
                                         keel_cleanup_reason_t reason, bool only_embedded);
keel_sl_sync_wait_t* keel_sl_sync_wait_acquire(keel_task_ctx_t* ctx);
void keel_sl_sync_wait_release(keel_sl_sync_wait_t* sw);
void keel_sl_sync_wait_set(keel_task_ctx_t* ctx, keel_sl_sync_wait_t* sw);
keel_carrier_waker_t kova_sl_ctx_waker(keel_task_ctx_t* ctx);
void kova_sl_ctx_wait_reset(keel_task_ctx_t* ctx);
void kova_sl_ctx_park_link(keel_task_ctx_t* ctx);
void kova_sl_ctx_park_unlink(keel_task_ctx_t* ctx);
void kova_sl_ctx_note_suspend(void);

keel_async_frame_hdr_t** keel_async_frame_slot(void);
bool keel_sl_cleanup_cancelled(void);
void keel_sl_cleanup_claim(void);
void keel_sl_cleanup_finish(void);
void keel_sl_cleanup_enter(void);
void keel_sl_cleanup_leave(void);
void kova_sl_check_pending_destroy(void);

static inline void keel_sl_heartbeat_flatten_sites(const keel_async_frame_hdr_t* frame, uint32_t sites[4]) {
    for (unsigned i = 0; i < 4 && frame; ++i, frame = frame->parent)
        sites[i] = frame->suspend_point;
}
uint64_t* keel_stackless_owner_id_slot(void);
keel_carrier_heartbeat_128b_t* keel_carrier_hb128_current(void);
void keel_sched_carrier_hb128_step(keel_carrier_heartbeat_128b_t* slot, uint32_t site_id);
void keel_carrier_hb128_record_task_polled(keel_carrier_heartbeat_128b_t* slot);
void keel_carrier_hb128_record_io_poll(keel_carrier_heartbeat_128b_t* slot,
                                      int is_zero_timeout, int is_empty_wake);
#else
/* Minimal wasm TaskLocalCtx layout for wasm32/wasm64 direct backends. */
struct keel_task_ctx {
    keel_coro_frame_hdr_t*    active_frame;
    keel_async_frame_hdr_t*   frame_head;
    keel_task_frame_arena_t   arena;
};
#endif

#if !defined(KEEL_WASM_MINIMAL)
void kova_record_task_thread(void);
void kova_record_sl_steal(void);
void kova_sl_record_ready(void);
void kova_record_carrier_stall(void);
bool kova_sl_poll_due(keel_task_ctx_t* ctx);
void kova_sl_ctx_wait_drain(keel_task_ctx_t* ctx);
void keel_async_slab_read_stats(keel_sl_stats_t* stats);
#endif
