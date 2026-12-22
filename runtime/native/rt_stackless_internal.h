#pragma once

#include "keel/runtime/rt_stackless.h"

#if !defined(__wasm__)
#include "keel/runtime/rt_conc.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_obs_stub.h"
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
    keel_cancel_shield_state_t saved_shield;
    struct keel_cancel_state* saved_cancel;
} keel_sl_sync_wait_t;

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
void keel_async_slab_read_stats(keel_sl_stats_t* stats);
#endif
