#pragma once

#include "kova/runtime/rt_stackless.h"

#if !defined(__wasm__)
#include "kova/runtime/rt_conc.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_obs_stub.h"
#include "rt_causal_internal.h"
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
    uint64_t state[46]; /* SlWaitState, checked before registration */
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
    keel_context_frame_t*     ctx_frame_ptr;      /*      always initialized to &ctx_frame */
    keel_scope_stacks_t*      scopes;             /*      lazily allocated mem/ctx/err/task evidence stacks */
    keel_cleanup_node_t*      cleanup_top;        /*      per-task defer/evidence cleanup chain */
    keel_task_local_t*        task_local;         /*      immutable refcounted task-local snapshot */
    keel_task_envelope_64b_t  envelope;           /*      64B obs trace/span/owner envelope */
    keel_task_causal_slot_t   causal;             /*      causal error breadcrumb slot */
    keel_isolation_state_t    isolation;          /*      trap/isolation state */
    struct keel_vscope*       vthread_scope;      /*      active structured TaskScope */

    /* Task-local cancellation & shield state (carrier-independent). */
    _Atomic uint32_t          canceled;
    uint32_t                  cancel_shield_depth;
    uint64_t                  cancel_shield_deadline;
    keel_cancel_state_t       task_cancel;
    keel_cancel_state_t       shield_cancel;

    /* Unified non-blocking park state. */
    keel_wait_op_t            wait_op;            /*      reusable wait_op (with sl_wait_ops / block_on waker) */
    keel_carrier_wait_node_t  wait_node;          /*      reusable intrusive wait node */
    sl_waitop_frame_t         single_wait;
    uint32_t                  park_kind;          /*      keel_sl_park_kind_t */
    uint32_t                  draining_frames;    /*      active managed defer frame count */
    uint32_t                  cleanup_depth;      /*      nested cleanup shield depth */
    uint8_t                   cancelled_exit;     /*      latched cancellation bit during cleanup */
    uint8_t                   is_sync_block_on;   /*      1 when driven by keel_sl_block_on_frame */
    uint8_t                   is_m23_frame;       /*      1 when task runs M23 2-arg $sl_init/$sl_resume */
    uint8_t                   m23_started;        /*      1 after init_fn has been invoked */
    uint64_t                  park_deadline_ns;   /*      deadline for KEEL_SL_PARK_TIMER / WAIT_OP / REACTOR */
    int64_t                   wait_status;        /*      last wait status / outcome */
    int64_t                   wait_result;        /*      last wait payload / fd / byte count */
    void                    (*park_cancel_fn)(void*); /* optional cancel hook on task destroy */
    void*                     park_cancel_arg;    /*      argument for park_cancel_fn */

    /* M23 entry closure & sync block_on wait target. */
    keel_sl_init_fn_t         init_fn;
    void*                     init_arg;
    void*                     init_out;
    keel_sl_sync_wait_t*      sync_wait;
    struct keel_task_ctx*     saved_ctx;          /*      previous TLS ctx saved on bind */
};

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

/* The stackless Kova implementation addresses these records by byte offset.
 * Keep a C mirror beside the constants in runtime/coro/stackless.kova so a
 * change to either side fails during compilation. */
typedef struct keel_sl_sched_layout {
    uint64_t gate;
    uint64_t park;
    uint64_t timers;
    uint64_t pool;
    uint64_t ready_head;
    uint64_t ready_tail;
    uint64_t wait_head;
    uint64_t wait_tail;
    uint64_t active;
    uint64_t spawned;
    uint64_t completed;
    uint64_t limit;
    uint64_t owns_pool;
    uint8_t local;
    uint8_t shutdown;
    uint8_t draining;
    uint8_t reserved[5];
    uint64_t owner;
    uint64_t ready_count, rejected_cap, admission, cleanup_count, parked_count;
    uint64_t in_flight_submits, drain_wakes;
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
    uint8_t wait_armed;
    uint8_t destroying;
    uint8_t wait_linked;
    uint8_t reserved_link[3];
    _Atomic uint32_t obs_wait_gen;
    uint64_t pin;
} keel_run_header_t;
_Static_assert(sizeof(keel_run_header_t) <= 64, "runnable header fits one cache line");

struct sl_task_view;
void* kova_sl_task_alloc(size_t bytes);
void kova_sl_task_free(struct sl_task_view* view);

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
    uint64_t status;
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
_Static_assert(offsetof(keel_sl_task_layout_t, bytes) == 256, "StacklessTask.bytes @ +256");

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
#endif

keel_scope_stacks_t* keel_task_ctx_scopes(keel_task_ctx_t* ctx);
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
