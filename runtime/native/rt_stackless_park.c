/* M23 Stackless Coroutine Trampoline, TaskFrameArena Allocator, Sync Dual-Entry
 * Driver (`keel_sl_block_on_frame`), and Unified 5-Kind Non-Blocking Park Primitives. */
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_io.h"
#include "kova/runtime/rt_mem.h"
#include "kova/runtime/rt_os_crypto.h"
#include "kova/runtime/rt_keel_abi.h"
#include "kova/runtime/rt_perf_counters.h"
#include "rt_lightlock.h"
#include "obs_runtime_hooks.h"
#include "rt_sched_sync_internal.h"
#include "kova/runtime/rt_mem.h"
#include "rt_stackless_internal.h"
#include "rt053_hooks.h"
#include "rt_latency.h"
#include "rt_completion.h"
#include "rt_run_budget.h"

#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>

/* ============================================================
 * External Kova Runtime Hooks
 * ============================================================ */
/* Kova declares these C-owned records as typed opaque pointers. The C ABI
 * intentionally keeps the concrete scheduler, task, timer, coroutine, and TLS
 * layouts private, so their representation remains pointer-sized here. */
extern void kova_sl_wait_wake(void* task, int32_t status);
extern int32_t kova_sl_wait_wake_gen(void* task, int32_t status, uint32_t gen);
#define SL_CANCEL_WAKE_STATUS (-1073741824)
extern void kova_sl_park_link_task(void* task);
extern void kova_sl_park_unlink_task(void* task);
extern void kova_sl_note_suspend(void);

extern int32_t kova_sl_wait_finish_stackless(void* state, void* op, bool timed_out, bool canceled);
extern int32_t kova_sl_wait_abort_stackless(void* state, void* op);
extern size_t kova_sl_wait_state_size(void);

extern int32_t kova_sl_arm_comutex(void* mutex, void* cancel, int64_t deadline,
                                   void* op, void* ctx, void* state, uint64_t* out_deadline);
extern int32_t kova_sl_arm_comutex_uninterruptible(void* mutex, void* op, void* ctx,
                                                   void* state, uint64_t* out_deadline);
extern int32_t kova_sl_arm_semaphore(void* sem, void* cancel, int64_t deadline,
                                     void* op, void* ctx, void* state, uint64_t* out_deadline);
extern int32_t kova_sl_arm_semaphore_uninterruptible(void* sem, void* op, void* ctx,
                                                     void* state, uint64_t* out_deadline);
extern int32_t kova_sl_arm_rwlock(void* rw, size_t mode, void* cancel, int64_t deadline,
                                  void* op, void* ctx, void* state, uint64_t* out_deadline);
extern void kova_sl_rwlock_republish_exclusive(void* rw);
extern int32_t kova_sl_arm_completion(void* owner, void* cancel, int64_t deadline,
                                      void* op, void* ctx, void* state, uint64_t* out_deadline);
extern int32_t kova_sl_arm_resource_predicate(uintptr_t owner, uintptr_t callback, uintptr_t first,
                                              uintptr_t second, uintptr_t third,
                                              void* cancel, int64_t deadline, bool fast, bool lock_wait,
                                              void* op, void* ctx, void* state, uint64_t* out_deadline);
extern int32_t kova_sl_arm_oneshot(void* ch, int64_t* out_slot, void* cancel, int64_t deadline,
                                   void* op, void* ctx, void* state, uint64_t* out_deadline);
extern int32_t kova_sl_arm_watch(const void* ch, uint64_t* cursor, int64_t* out_slot,
                                 void* cancel, int64_t deadline,
                                 void* op, void* ctx, void* state, uint64_t* out_deadline);
extern int32_t kova_sl_arm_broadcast(const void* ch, uint64_t* cursor, int64_t* out_slot,
                                     uint64_t* skipped, void* cancel, int64_t deadline,
                                     void* op, void* ctx, void* state, uint64_t* out_deadline);
extern int32_t kova_sl_arm_mpmc_chan(void* ch, int64_t value, int64_t* out_slot,
                                     bool send, bool reserve, void* cancel, int64_t deadline,
                                     void* op, void* ctx, void* state, uint64_t* out_deadline);

extern int32_t kova_select_arm_stackless(const void* arms, size_t count, void* cancel, int64_t deadline,
                                         size_t* winner_out, void* op, void* ctx,
                                         void** state_out, uint64_t* deadline_out);
extern int32_t kova_select_finish_stackless(void* state, void* op, size_t* winner_out,
                                            bool timed_out, bool canceled);

extern int32_t keel_once_begin_stackless(void* once, void* cancel, int64_t deadline,
                                         void* op, void* ctx, void* state, uint64_t* out_deadline);
extern int32_t keel_singleflight_begin_stackless(void* flight, int64_t key, bool cache,
                                                 void* cancel, int64_t deadline,
                                                 void* op, void* ctx, void* state,
                                                 void** token_out, int64_t* value_out, bool* shared_out,
                                                 uint64_t* out_deadline);
extern int32_t keel_singleflight_finish_stackless(void* call_addr, int32_t status,
                                                  void** token_out, int64_t* value_out, bool* shared_out);

extern int32_t kova_sl_mutex_try_step(void* lock);
extern int32_t kova_sl_rwlock_try_read_step(void* lock);
extern int32_t kova_sl_rwlock_try_write_step(void* lock);

extern int32_t kova_vscope_join_arm_stackless(int64_t scope, void* op, void* ctx, void* state,
                                              uint64_t* out_deadline, int32_t* out_phase, int32_t* out_result);
extern int32_t kova_vscope_join_complete_stackless(int64_t scope, int32_t status, int32_t phase,
                                                   void* op, void* ctx, void* state,
                                                   uint64_t* out_deadline, int32_t* out_phase,
                                                   int32_t* out_result);
extern int32_t kova_vsupervisor_drain_arm_stackless(int64_t supervisor, void* op, void* ctx, void* state);
extern void kova_vscope_release_stackless_child(void* group);
extern int32_t kova_vthread_poll_idle(int64_t manager);
extern int64_t kova_vthread_poll_cleanup(int64_t manager, int64_t deadline_ns, int32_t first_poll);

extern int32_t kova_tcp_step_connect_begin(int64_t port, int64_t* out_fd);
extern int64_t kova_tcp_step_connect_finish(int64_t fd);
extern int64_t kova_tcp_step_accept(int64_t fd);
extern int64_t kova_tcp_step_send(int64_t fd, const void* data, int32_t length);
extern int64_t kova_tcp_step_recv(int64_t fd, void* data, int32_t length, bool peek);
extern size_t kova_pal_socket_readable(int64_t fd);
extern int64_t kova_udp_step_recv(int64_t fd, void* data, int32_t length);
extern int64_t keel_tcp_connect_addr(const char* host, int64_t port);
extern void keel_tcp_close(int64_t fd);
extern void* keel_bytes_data(int64_t buffer);
extern int64_t keel_bytes_len(int64_t buffer);
extern int64_t keel_bytes_capacity(int64_t buffer);
extern void keel_bytes_commit(int64_t buffer, int64_t size);

extern void* kova_offload_default_pool(void);
extern int32_t kova_offload_arm_async(void* pool, void* callback, void* arg, void* cancel,
                                      bool wait_admission, void (*notify_cb)(void*, int32_t),
                                      void* notify_ctx, void** out_job);
extern bool kova_offload_poll_async(void* job, int32_t* out_status, int64_t* out_result);
extern bool kova_offload_cancel_async(void* job);
extern void kova_offload_release_async(void* job);
extern bool kova_offload_release_async_detached(void* job);

extern int64_t kova_http_step_send_parts(int64_t handle, const void* head, int64_t head_size,
                                         const void* body, int64_t body_size, int64_t* sent_inout,
                                         uint64_t pending_deadline,
                                         int64_t* out_fd, uint32_t* out_events, uint64_t* out_deadline);
extern int32_t kova_http_step_wait_readable(int64_t handle, int64_t* out_fd, uint64_t* out_deadline);
extern int32_t kova_http_step_wait_readable_finish(int64_t handle, int32_t ready);
extern int64_t kova_http_step_scan_begin(int64_t handle, int32_t track_progress, int64_t limit,
                                         int64_t* out_fd, uint32_t* out_events, uint64_t* out_deadline);
extern int64_t kova_http_step_scan_next(int64_t handle, int32_t header, int64_t limit,
                                        int64_t* out_fd, uint32_t* out_events, uint64_t* out_deadline);
extern int64_t kova_http_step_shutdown_accept_try(void* stop, int64_t listener, int32_t ready, void** out_cancel);
extern int32_t kova_http_shutdown_wait_parts(void* stop, void** out_completion, int64_t* out_deadline);
extern int32_t kova_http_shutdown_wait_finish(void* stop, int32_t status);

enum {
    SL_WAIT_PENDING = 0,
    SL_WAIT_READY = 1,
    SL_WAIT_CANCELED = 2,
    SL_WAIT_TIMED_OUT = 3,
    SL_WAIT_CLOSED = 4,
    SL_IO_OK = 0,
    SL_IO_READ = 1,
    SL_IO_WRITE = 2,
};

/* Core arena/trampoline/block_on definitions live in rt_stackless_core.c. */
static inline keel_coro_frame_hdr_t* frame_parent(const keel_coro_frame_hdr_t* f) {
    keel_async_frame_hdr_t* parent_hdr = f->async_hdr.parent;
    return parent_hdr
        ? (keel_coro_frame_hdr_t*)((char*)parent_hdr - offsetof(keel_coro_frame_hdr_t, async_hdr))
        : NULL;
}

/* ============================================================
 * 3. Unified 5-Kind Park Commit / Notify / Clear
 * ============================================================ */

void kova_sl_ctx_park_link(keel_task_ctx_t* ctx) {
    if (ctx && ctx->sched_task_view) kova_sl_park_link_task(ctx->sched_task_view);
}

void kova_sl_ctx_park_unlink(keel_task_ctx_t* ctx) {
    if (ctx && ctx->sched_task_view) kova_sl_park_unlink_task(ctx->sched_task_view);
}

void kova_sl_ctx_note_suspend(void) {
    kova_sl_note_suspend();
}

int32_t keel_sl_park_commit(keel_task_ctx_t* ctx, uint32_t park_kind, uint64_t deadline_ns,
                            void (*cancel_fn)(void*), void* cancel_arg) {
    if (!ctx) return KEEL_POLL_PENDING;
    if (park_kind > UINT8_MAX) keel_rt_fatal_trap("invalid stackless park kind");
    if (ctx->sched_task_view && kova_sl_task_wait_gen(ctx->sched_task_view) == 0u) {
        (void)kova_sl_task_begin_wait_gen(ctx);
    }
    ctx->park_kind = (uint8_t)park_kind;
    ctx->park_deadline_ns = deadline_ns;
    ctx->park_cancel_fn = cancel_fn;
    ctx->park_cancel_arg = cancel_arg;
    keel_sl_wait_phase_ensure_armed(ctx);
    kova_sl_note_suspend();
    return KEEL_POLL_PENDING;
}

typedef struct {
    keel_task_ctx_t* ctx;
    uint32_t gen;
} sl_wake_ref_t;

static void sl_park_notify_gen(keel_task_ctx_t* ctx, int64_t status, int64_t result,
                               uint32_t gen) {
    if (!ctx) return;
    if (ctx->sched_task_view) {
        if (gen == 0u) return;
        if (kova_sl_task_wait_gen(ctx->sched_task_view) != gen) return;
        if (!keel_sl_wait_try_publish(ctx, status, result)) return;
        (void)kova_sl_wait_wake_gen(ctx->sched_task_view, (int32_t)status, gen);
        return;
    }
    if (!keel_sl_wait_try_publish(ctx, status, result)) return;
    keel_sl_sync_wait_t* sw = keel_sl_sync_wait_acquire(ctx);
    if (sw) {
        keel_os_mutex_lock(&sw->gate);
        sw->notified = true;
        sw->status = status;
        sw->result = result;
        if (sw->carrier.target) keel_waker_wake(sw->carrier);
        else keel_os_cond_signal(&sw->cond);
        keel_os_mutex_unlock(&sw->gate);
        keel_sl_sync_wait_release(sw);
    }
}

void keel_sl_park_notify(keel_task_ctx_t* ctx, int64_t status, int64_t result) {
    sl_park_notify_gen(ctx, status, result, 0);
}

void keel_sl_park_clear(keel_task_ctx_t* ctx) {
    if (!ctx) return;
    ctx->park_kind = KEEL_SL_PARK_NONE;
    ctx->park_deadline_ns = 0;
    ctx->park_cancel_fn = NULL;
    ctx->park_cancel_arg = NULL;
}

extern keel_reactor_t* kova_tpc_local_reactor(void);

static keel_reactor_t* sl_default_reactor(void) {
    keel_reactor_t* local = kova_tpc_local_reactor();
    return local ? local : keel_default_reactor();
}

/* Provider handles synchronize callback retirement on this ABI. Keep the
 * notification target independent of the suspended frame, including while
 * the provider is arming and before the first poll. A bound task stays
 * pinned until release has drained the provider's last notification. */
typedef struct {
    kova_io_completion_t result;
    sl_wake_ref_t local;
    _Atomic uint64_t armed;
    bool shielded;
    void* borrowed_job;
} sl_io_binding_t;

extern bool kova_sl_io_bind(void*, kova_io_completion_t*);
extern void kova_sl_registration(void*, bool);

static sl_io_binding_t* sl_io_begin(keel_task_ctx_t* ctx, kova_completion_source_t source,
                                    bool shielded) {
    sl_io_binding_t* b = keel_task_aligned_alloc(sizeof(*b));
    if (!b) return NULL;
    memset(b, 0, sizeof(*b));
    atomic_init(&b->armed, 0);
    atomic_init(&b->result.refs, 1);
    atomic_init(&b->result.phase, KOVA_IO_REGISTERED);
    atomic_init(&b->result.task, 0);
    b->result.source = source;
    b->shielded = shielded || ctx->cancel_shield_depth;
    if (kova_sl_io_bind(ctx->sched_task_view, &b->result)) {
        kova_latency_sample_t* sample = kova_sl_sample_begin(ctx->sched_task_view, source,
                                                              b->result.wait_generation);
        if (sample) {
            b->result.sample = (uintptr_t)sample;
            if (source != KOVA_COMPLETION_TIMER) kova_latency_now(sample, KOVA_T0_ARRIVAL);
        }
        kova_sl_registration(ctx->sched_task_view, true);
    } else {
        b->local = (sl_wake_ref_t){ctx, kova_sl_task_begin_wait_gen(ctx)};
        kova_sl_ctx_park_link(ctx);
        keel_sl_wait_phase_begin(ctx);
    }
    return b;
}

static void sl_io_retire(sl_io_binding_t** binding) {
    sl_io_binding_t* b = *binding;
    if (!b) return;
    *binding = NULL;
    uint32_t phase = atomic_exchange_explicit(&b->result.phase, KOVA_IO_RETIRED, memory_order_acq_rel);
    if (b->local.ctx) {
        kova_sl_task_invalidate_wait_gen(b->local.ctx, b->local.gen);
        keel_sl_wait_phase_reset(b->local.ctx);
        kova_sl_ctx_park_unlink(b->local.ctx);
    } else {
        void* task = (void*)atomic_load_explicit(&b->result.task, memory_order_acquire);
        kova_latency_sample_t* sample = (void*)b->result.sample;
        if (sample && phase == KOVA_IO_RESULT_PUBLISHED) {
            int32_t status = b->result.status;
            if (status == KEEL_IO_CANCELED) sample->source = KOVA_COMPLETION_CANCEL;
            else if (status == KEEL_IO_CLOSED) sample->source = KOVA_COMPLETION_CLOSED;
            else if (status == KEEL_IO_WOULD_BLOCK) sample->source = KOVA_COMPLETION_DEADLINE;
            /* A withdrawn timer has no successful deadline-to-return pair. */
            if (b->result.source == KOVA_COMPLETION_TIMER && status != KEEL_IO_OK)
                atomic_fetch_and_explicit(&sample->valid_mask, (uint8_t)~(1u << KOVA_T0_ARRIVAL),
                                          memory_order_relaxed);
        }
        if (sample) kova_sl_sample_end(task, phase == KOVA_IO_RESULT_PUBLISHED);
        kova_sl_registration(task, false);
        kova_sl_delivery_release(task, b->result.wait_generation);
    }
    keel_task_aligned_free(b);
}

static void reactor_notify_cb(void* arg, int32_t status) {
    sl_io_binding_t* b = arg;
    kova_latency_sample_t* sample = (void*)b->result.sample;
    uint64_t observed = sample ? keel_monotonic_now_ns() : 0;
    uint32_t phase = KOVA_IO_REGISTERED;
    if (!atomic_compare_exchange_strong_explicit(&b->result.phase, &phase, KOVA_IO_COMPLETING,
                                                  memory_order_acq_rel, memory_order_acquire)) return;
    if (sample) {
        kova_latency_stamp(sample, KOVA_T1_OBSERVED, observed);
        kova_latency_now(sample, KOVA_T2_SETTLED);
    }
    b->result.status = status;
    if (sample) kova_latency_now(sample, KOVA_T3_RESULT);
    atomic_store_explicit(&b->result.phase, KOVA_IO_RESULT_PUBLISHED, memory_order_release);
    if (b->local.ctx) {
        sl_park_notify_gen(b->local.ctx, status, 0, b->local.gen);
        return;
    }
    /* The exchange pairs with park admission. Exactly one participant
     * sees the other's publication, even on completion during registration. */
    uint64_t gen = atomic_exchange_explicit(&b->armed, UINT64_MAX, memory_order_acq_rel);
    if (gen) kova_sl_wait_wake_ctrl((void*)atomic_load(&b->result.task), gen, status);
}

static void reactor_io_notify_cb(void* arg, keel_io_err_t status) {
    reactor_notify_cb(arg, (int32_t)status);
}

void kova_sl_io_cancel(void* arg) {
    sl_io_binding_t* b = arg;
    void* task = (void*)atomic_load_explicit(&b->result.task, memory_order_acquire);
    if (b->shielded && !kova_sl_task_is_force_destroy(task)) return;
    /* A running callback still owns its input. Its completion wakes us. */
    if (b->borrowed_job && !kova_offload_cancel_async(b->borrowed_job)) return;
    uint64_t gen = atomic_load_explicit(&b->armed, memory_order_acquire);
    if (gen && gen != UINT64_MAX) kova_sl_wait_wake_ctrl(task, gen, KEEL_IO_CANCELED);
}

static inline bool sl_effective_canceled(const keel_task_ctx_t* ctx);

static int32_t sl_io_commit(sl_io_binding_t* b, keel_task_ctx_t* ctx, uint32_t kind,
                             void (*cancel)(void*), void* frame) {
    if (b->local.ctx) return keel_sl_park_commit(ctx, kind, 0, cancel, frame);
    void* task = ctx->sched_task_view;
    ctx->park_cancel_fn = kova_sl_io_cancel;
    ctx->park_cancel_arg = b;
    ctx->park_deadline_ns = 0;
    ctx->park_kind = (uint8_t)kind;
    bool canceled;
    uint64_t gen = kova_sl_tc_begin_arm(task, &canceled);
    if (!gen) keel_rt_fatal_trap("I/O park generation exhausted");
    /* A completed binding stays disarmed even if a canceler arrives before
     * we deliver the status published by reactor_notify_cb. */
    uint64_t prev = 0;
    while (prev != UINT64_MAX &&
           !atomic_compare_exchange_weak_explicit(&b->armed, &prev, gen,
                                                  memory_order_acq_rel, memory_order_acquire)) {
        /* Retry with the observed generation unless completion won. */
    }
    kova_sl_task_set_wait_mode(task, KOVA_WAIT_MODE_ATOMIC, gen);
    if (prev == UINT64_MAX) kova_sl_wait_wake_ctrl(task, gen, b->result.status);
    else if (canceled || kova_sl_tc_is_cancel_requested(task) ||
             (!b->shielded && sl_effective_canceled(ctx))) kova_sl_io_cancel(b);
    kova_sl_note_suspend();
    return KEEL_POLL_PENDING;
}

/* ============================================================
 * 4. Primitive Frames: Yield & Timer
 * ============================================================ */

typedef struct {
    keel_coro_frame_hdr_t hdr;
} sl_yield_frame_t;

static int32_t sl_yield_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    if (h->state == 0) {
        h->state = 1;
        h->async_hdr.suspend_point = 1;
        return keel_sl_park_commit(ctx, KEEL_SL_PARK_YIELD, 0, NULL, NULL);
    }
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sl_yield_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

keel_coro_frame_hdr_t* keel_sl_yield_init(keel_task_ctx_t* ctx, void* out) {
    (void)out;
    uint32_t flags = 0;
    sl_yield_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    if (!f) return NULL;
    keel_coro_frame_link(ctx, &f->hdr, sl_yield_resume, sl_yield_destroy, "keel.sl.yield", sizeof(*f), flags);
    return &f->hdr;
}

static inline bool sl_effective_canceled(const keel_task_ctx_t* ctx) {
    if (ctx && (ctx->cancel_shield_depth != 0 || ctx->cleanup_depth != 0)) return false;
    if (keel_task_is_canceled()) return true;
    const keel_cancel_state_t* ambient = keel_task_ambient_cancel();
    if (ambient &&
        (keel_cancel_is_canceled(ambient) ||
         (ambient->deadline_ns > 0 && keel_monotonic_now_ns() >= (uint64_t)ambient->deadline_ns))) {
        return true;
    }
    if (!ctx) return false;
    if (atomic_load_explicit(&ctx->canceled, memory_order_acquire) != 0) return true;
    if (ctx->ctx_frame.cancel_state && keel_cancel_is_canceled(ctx->ctx_frame.cancel_state)) return true;
    return false;
}

static inline uint64_t sl_effective_shield_deadline_ns(const keel_task_ctx_t* ctx) {
    (void)ctx;
    keel_cancel_shield_state_t sh = keel_task_shield_state();
    return (sh.depth != 0) ? sh.deadline_ns : 0;
}

static inline bool sl_shield_expired(const keel_task_ctx_t* ctx, uint64_t shield_dl) {
    (void)ctx;
    return shield_dl != 0 && keel_monotonic_now_ns() >= shield_dl;
}

typedef struct {
    keel_coro_frame_hdr_t hdr;
    uint64_t deadline_ns;
    uint64_t shield_deadline_ns;
    int32_t* out;
} sl_sleep_frame_t;

static int32_t sl_sleep_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sl_sleep_frame_t* f = (sl_sleep_frame_t*)h;
    if (ctx && ctx->sched_task_view && keel_task_ctx_has_park_cancel(ctx)) {
        kova_sl_task_tw_resume_atomic(ctx);
    }
    if (sl_effective_canceled(ctx)) {
        keel_sl_park_clear(ctx);
        if (f->out) *f->out = (int32_t)KEEL_IO_CANCELED;
        h->resume_fn = NULL;
        h->state = 0xFFFFFFFFu;
        h->flags |= KEEL_CORO_HDR_COMPLETED;
        return KEEL_POLL_READY;
    }
    uint64_t now = keel_monotonic_now_ns();
    if (f->shield_deadline_ns != 0 && now >= f->shield_deadline_ns) {
        keel_sl_park_clear(ctx);
        if (f->out) *f->out = (int32_t)KEEL_IO_CANCELED;
        h->resume_fn = NULL;
        h->state = 0xFFFFFFFFu;
        h->flags |= KEEL_CORO_HDR_COMPLETED;
        return KEEL_POLL_READY;
    }
    /* A positive pool sleep still crosses its suspension point when the
     * owner is preempted between construction and the first poll. An
     * already due registration is serviced in the current wheel slot. */
    if (now < f->deadline_ns || (h->state == 0 && ctx && ctx->sched_task_view)) {
        uint64_t park_dl = (f->shield_deadline_ns != 0 && f->shield_deadline_ns < f->deadline_ns)
            ? f->shield_deadline_ns
            : f->deadline_ns;
        h->state = 1;
        h->async_hdr.suspend_point = 1;
        return keel_sl_park_commit(ctx, KEEL_SL_PARK_TIMER, park_dl, NULL, NULL);
    }
    keel_sl_park_clear(ctx);
    if (f->out) *f->out = sl_effective_canceled(ctx) ? (int32_t)KEEL_IO_CANCELED : 0;
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sl_sleep_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    if (ctx && ctx->sched_task_view && keel_task_ctx_has_park_cancel(ctx)) {
        kova_sl_task_tw_resume_atomic(ctx);
    }
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

keel_coro_frame_hdr_t* keel_sl_sleep_init(keel_task_ctx_t* ctx, int64_t ns, int32_t* out) {
    if (ns < 0) {
        if (out) *out = 10; /* IO_OTHER */
        return NULL;
    }
    uint64_t shield_dl = sl_effective_shield_deadline_ns(ctx);
    if (sl_effective_canceled(ctx) || sl_shield_expired(ctx, shield_dl)) {
        if (out) *out = (int32_t)KEEL_IO_CANCELED;
        return NULL;
    }
    if (ns == 0) {
        kova_sl_record_ready();
        if (out) *out = 0;
        return NULL;
    }
    uint64_t now = keel_monotonic_now_ns();
    uint64_t dur = (uint64_t)ns;
    uint64_t dl = dur > UINT64_MAX - now ? UINT64_MAX : now + dur;
    uint32_t flags = 0;
    sl_sleep_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    if (!f) {
        if (out) *out = 10;
        return NULL;
    }
    f->deadline_ns = dl;
    f->shield_deadline_ns = shield_dl;
    f->out = out;
    keel_coro_frame_link(ctx, &f->hdr, sl_sleep_resume, sl_sleep_destroy, "keel.sl.sleep", sizeof(*f), flags);
    return &f->hdr;
}

/* ============================================================
 * 5. Primitive Frame: Reactor Sleep & Reactor Wait FD
 * ============================================================ */

typedef struct {
    keel_coro_frame_hdr_t hdr;
    sl_io_binding_t* binding;
    void* handle;
    bool is_fd;
    bool shielded;
    bool park_unlinked;
    int32_t* out;
} sl_reactor_frame_t;

static void sl_reactor_park_unlink(sl_reactor_frame_t* f, keel_task_ctx_t* ctx) {
    if (!f || f->park_unlinked) return;
    f->park_unlinked = true;
    (void)ctx;
    sl_io_retire(&f->binding);
}

static void sl_reactor_cancel_hook(void* arg) {
    sl_reactor_frame_t* f = (sl_reactor_frame_t*)arg;
    if (!f || !f->handle) return;
    void* handle = f->handle;
    f->handle = NULL;
    if (f->is_fd) keel_reactor_wait_fd_release(handle);
    else keel_reactor_timer_release(handle);
}

static int32_t sl_reactor_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sl_reactor_frame_t* f = (sl_reactor_frame_t*)h;
    if (!f->shielded && sl_effective_canceled(ctx)) {
        sl_reactor_cancel_hook(f);
        keel_sl_park_clear(ctx);
        sl_reactor_park_unlink(f, ctx);
        if (f->out) *f->out = (int32_t)KEEL_IO_CANCELED;
        h->resume_fn = NULL;
        h->state = 0xFFFFFFFFu;
        h->flags |= KEEL_CORO_HDR_COMPLETED;
        return KEEL_POLL_READY;
    }
    int32_t st = 0;
    if (f->handle) {
        bool ready;
        if (f->is_fd) {
            ready = keel_reactor_wait_fd_poll(f->handle, &st);
        } else {
            keel_io_err_t io_st = KEEL_IO_OK;
            ready = keel_reactor_timer_poll((keel_reactor_timer_t*)f->handle, &io_st);
            st = (int32_t)io_st;
        }
        if (!ready) {
            h->state = 1;
            h->async_hdr.suspend_point = 1;
            return sl_io_commit(f->binding, ctx, KEEL_SL_PARK_REACTOR, sl_reactor_cancel_hook, f);
        }
        keel_sl_park_clear(ctx);
        void* handle = f->handle;
        f->handle = NULL;
        if (f->is_fd) keel_reactor_wait_fd_release(handle);
        else keel_reactor_timer_release((keel_reactor_timer_t*)handle);
    }
    sl_reactor_park_unlink(f, ctx);
    if (f->out) *f->out = st;
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sl_reactor_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sl_reactor_frame_t* f = (sl_reactor_frame_t*)h;
    if (ctx && ctx->park_cancel_arg == f) keel_sl_park_clear(ctx);
    sl_reactor_cancel_hook(f);
    sl_reactor_park_unlink(f, ctx);
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

extern keel_io_err_t kova_reactor_sleep_timed(keel_reactor_t*, uint64_t, keel_cancel_state_t*,
    keel_io_waker_cb_t, void*, keel_reactor_timer_t**, uint64_t*);

keel_coro_frame_hdr_t* keel_sl_reactor_sleep_init(keel_task_ctx_t* ctx, void* reactor, uint64_t ns,
                                                  void* cancel, int32_t* out) {
    if (!reactor) reactor = sl_default_reactor();
    uint32_t flags = 0;
    sl_reactor_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    if (!f) {
        if (out) *out = 10;
        return NULL;
    }
    f->handle = NULL;
    f->is_fd = false;
    f->shielded = cancel && ((const keel_cancel_state_t*)cancel)->shielded;
    f->park_unlinked = false;
    f->out = out;
    keel_reactor_timer_t* timer = NULL;
    f->binding = sl_io_begin(ctx, KOVA_COMPLETION_TIMER, f->shielded);
    uint64_t raw = 0;
    keel_io_err_t st = !f->binding ? KEEL_IO_OTHER :
        kova_reactor_sleep_timed(reactor, ns, cancel, reactor_io_notify_cb, f->binding, &timer, &raw);
    if (timer && f->binding->result.sample)
        kova_latency_stamp((void*)f->binding->result.sample, KOVA_T0_ARRIVAL, raw);
    if (!timer) {
        sl_io_retire(&f->binding);
        keel_task_frame_free(ctx, f, sizeof(*f), flags);
        if (out) *out = (int32_t)st;
        return NULL;
    }
    f->handle = timer;
    keel_coro_frame_link(ctx, &f->hdr, sl_reactor_resume, sl_reactor_destroy,
                         "keel.sl.reactor_sleep", sizeof(*f), flags);
    return &f->hdr;
}

keel_coro_frame_hdr_t* keel_sl_reactor_wait_fd_init(keel_task_ctx_t* ctx, void* reactor, int64_t fd,
                                                    uint32_t events, void* cancel, uint64_t deadline_ns,
                                                    int32_t* out) {
    if (!reactor) reactor = sl_default_reactor();
    uint32_t flags = 0;
    sl_reactor_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    if (!f) {
        if (out) *out = 10;
        return NULL;
    }
    f->handle = NULL;
    f->is_fd = true;
    f->shielded = cancel && ((const keel_cancel_state_t*)cancel)->shielded;
    f->park_unlinked = false;
    f->out = out;
    void* handle = NULL;
    f->binding = sl_io_begin(ctx, KOVA_COMPLETION_FD, f->shielded);
    int32_t st = !f->binding ? KEEL_IO_OTHER : keel_reactor_wait_fd_async(reactor, fd, events, cancel, deadline_ns,
                                            reactor_notify_cb, f->binding, &handle);
    if (!handle) {
        sl_io_retire(&f->binding);
        keel_task_frame_free(ctx, f, sizeof(*f), flags);
        if (out) *out = st;
        return NULL;
    }
    f->handle = handle;
    keel_coro_frame_link(ctx, &f->hdr, sl_reactor_resume, sl_reactor_destroy,
                         "keel.sl.reactor_wait_fd", sizeof(*f), flags);
    return &f->hdr;
}

/* The reader stays exclusively borrowed across reactor parks. The child
 * frame unregisters the fd before the parent can retire a closed reader. */
typedef struct {
    keel_coro_frame_hdr_t hdr;
    int64_t reader;
    uint64_t deadline;
    int64_t* out;
    int32_t status;
    bool (*finish)(void);
    int64_t (*result)(intptr_t, uint64_t, uintptr_t, int32_t);
} sl_signal_frame_t;

static int32_t sl_signal_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    if (!(h->flags & KEEL_CORO_HDR_COMPLETED)) (void)((sl_signal_frame_t*)h)->finish();
    keel_task_frame_free(ctx, h, sizeof(sl_signal_frame_t), h->flags);
    return KEEL_POLL_READY;
}

static int32_t sl_signal_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sl_signal_frame_t* f = (sl_signal_frame_t*)h;
    void* cancel = keel_cancel_current();
    for (;;) {
        if (sl_effective_canceled(ctx)) f->status = KEEL_IO_CANCELED;
        else if (!h->state) {
            h->state = 1;
            if (keel_sl_reactor_wait_fd_init(ctx, NULL, f->reader, SL_IO_READ, cancel,
                                              f->deadline, &f->status)) return KEEL_POLL_TAILCALL;
        }
        int64_t result = f->result((intptr_t)f->reader, f->deadline, (uintptr_t)cancel, f->status);
        if (result == KEEL_OS_BUSY) {
            h->state = 0;
            continue;
        }
        if (!f->finish()) result = KEEL_OS_CLOSED;
        if (f->out) *f->out = result;
        h->flags |= KEEL_CORO_HDR_COMPLETED;
        return KEEL_POLL_READY;
    }
}

keel_coro_frame_hdr_t* keel_sl_signal_wait_init(
    keel_task_ctx_t* ctx, int64_t reader, int64_t deadline_ns, int64_t* out,
    bool (*finish)(void), int64_t (*result)(intptr_t, uint64_t, uintptr_t, int32_t)) {
    if (reader < 0) { if (out) *out = reader; return NULL; }
    uint32_t flags = 0;
    sl_signal_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    if (!f) {
        (void)finish();
        if (out) *out = KEEL_OS_ERROR;
        return NULL;
    }
    f->finish = finish;
    f->result = result;
    f->reader = reader;
    f->deadline = (uint64_t)deadline_ns;
    f->out = out;
    keel_coro_frame_link(ctx, &f->hdr, sl_signal_resume, sl_signal_destroy, "keel.sl.signal", sizeof(*f), flags);
    return &f->hdr;
}

/* ============================================================
 * 6. Unified WaitOp Frame (Sync / Channel / Once / SF / VScope)
 * ============================================================ */

typedef enum {
    SL_WAITOP_PLAIN = 0,
    SL_WAITOP_RWLOCK_EXCL = 1,
    SL_WAITOP_SINGLEFLIGHT = 2,
    SL_WAITOP_VSCOPE_JOIN = 3,
    SL_WAITOP_HTTP_SHUTDOWN = 4,
} sl_waitop_kind_t;

static void sl_waitop_cancel_hook(void* arg) {
    sl_waitop_frame_t* f = (sl_waitop_frame_t*)arg;
    if (!f || !f->armed || f->uninterruptible) return;
    keel_task_ctx_t* ctx = f->owner ? f->owner : keel_sl_current_ctx();
    f->armed = false;
    int32_t outcome = SL_WAIT_CANCELED;
    if (ctx) {
        outcome = kova_sl_wait_abort_stackless(f->state, &ctx->wait_op);
    }
    if (f->kind == SL_WAITOP_SINGLEFLIGHT && f->extra_ptr) {
        void* call_addr = f->extra_ptr;
        f->extra_ptr = NULL;
        void* token = NULL;
        int64_t val = 0;
        bool shared = false;
        int32_t sf_res = keel_singleflight_finish_stackless(call_addr, outcome,
                                                            &token, &val, &shared);
        if (sf_res == 7 && token) {
            keel_singleflight_commit(token, f->sf_flight, 0, false);
        }
    } else if (f->kind == SL_WAITOP_RWLOCK_EXCL && outcome != SL_WAIT_READY && f->extra_ptr) {
        kova_sl_rwlock_republish_exclusive(f->extra_ptr);
    }
}

static int32_t sl_waitop_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sl_waitop_frame_t* f = (sl_waitop_frame_t*)h;
    /* A budget yield between registration and first resume can consume
     * NOTIFIED. Check settlement on every entry before committing a park. */
    if (h->state != 0) keel_sl_park_clear(ctx);
    bool timed_out = f->deadline_ns != 0 && keel_monotonic_now_ns() >= f->deadline_ns;
    bool canceled = sl_effective_canceled(ctx);
    int32_t outcome = SL_WAIT_CLOSED;
    if (f->armed) {
        outcome = kova_sl_wait_finish_stackless(f->state, &ctx->wait_op, timed_out, canceled);
        if (outcome == SL_WAIT_PENDING) {
            h->state = 1;
            h->async_hdr.suspend_point = 1;
            return keel_sl_park_commit(ctx, KEEL_SL_PARK_WAIT_OP, f->deadline_ns, sl_waitop_cancel_hook, f);
        }
        f->armed = false;
    }
    if (f->kind == SL_WAITOP_RWLOCK_EXCL && outcome != SL_WAIT_READY && f->extra_ptr) {
        kova_sl_rwlock_republish_exclusive(f->extra_ptr);
    } else if (f->kind == SL_WAITOP_SINGLEFLIGHT) {
        void* call_addr = f->extra_ptr;
        f->extra_ptr = NULL;
        outcome = keel_singleflight_finish_stackless(call_addr, outcome, f->token_out,
                                                     f->value_out, f->shared_out);
    } else if (f->kind == SL_WAITOP_VSCOPE_JOIN) {
        uint64_t next_dl = 0;
        int32_t next_phase = f->phase;
        int32_t join_code = 0;
        int32_t res = kova_vscope_join_complete_stackless(f->scope_handle, outcome, f->phase,
                                                          &ctx->wait_op, ctx, f->state,
                                                          &next_dl, &next_phase, &join_code);
        if (res == SL_WAIT_PENDING) {
            f->phase = next_phase;
            f->deadline_ns = next_dl;
            f->armed = true;
            h->state = 1;
            h->async_hdr.suspend_point = 1;
            return keel_sl_park_commit(ctx, KEEL_SL_PARK_WAIT_OP, f->deadline_ns, sl_waitop_cancel_hook, f);
        }
        outcome = join_code;
    } else if (f->kind == SL_WAITOP_HTTP_SHUTDOWN) {
        outcome = kova_http_shutdown_wait_finish(f->extra_ptr, outcome);
    }
    if (f->out) *f->out = outcome;
    if (f->wide_out) *f->wide_out = outcome;
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sl_waitop_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sl_waitop_frame_t* f = (sl_waitop_frame_t*)h;
    keel_task_ctx_t* owner = f->owner ? f->owner : ctx;
    if (!f->owner) f->owner = ctx;
    if (owner && owner->park_cancel_arg == f) keel_sl_park_clear(owner);
    if (ctx && ctx != owner && ctx->park_cancel_arg == f) keel_sl_park_clear(ctx);
    if (f->kind == SL_WAITOP_VSCOPE_JOIN &&
        (h->flags & KEEL_CORO_HDR_COMPLETED) == 0 &&
        f->scope_handle != 0) {
        keel_task_ctx_t* drain_ctx = ctx ? ctx : owner;
        if (!f->draining) {
            sl_waitop_cancel_hook(f);
            uint64_t next_dl = 0;
            int32_t next_phase = 1;
            int32_t join_rc = 0;
            int32_t st = kova_vscope_join_complete_stackless(
                f->scope_handle,
                0,
                -1,
                drain_ctx ? &drain_ctx->wait_op : NULL,
                drain_ctx,
                f->state,
                &next_dl,
                &next_phase,
                &join_rc);
            if (st == SL_WAIT_PENDING && drain_ctx) {
                f->draining = true;
                f->armed = true;
                f->phase = next_phase;
                f->deadline_ns = next_dl;
                h->state = 1;
                h->async_hdr.suspend_point = 1;
                return keel_sl_park_commit(drain_ctx, KEEL_SL_PARK_WAIT_OP, f->deadline_ns,
                                           NULL, NULL);
            }
            f->draining = false;
            h->resume_fn = NULL;
            h->state = 0xFFFFFFFFu;
            h->flags |= KEEL_CORO_HDR_COMPLETED;
            keel_task_frame_free(drain_ctx, h, h->async_hdr.frame_size, h->flags);
            return KEEL_POLL_READY;
        }
        int32_t outcome = SL_WAIT_CLOSED;
        if (f->armed && drain_ctx) {
            outcome = kova_sl_wait_finish_stackless(f->state, &drain_ctx->wait_op, false, false);
            if (outcome == SL_WAIT_PENDING) {
                h->state = 1;
                h->async_hdr.suspend_point = 1;
                return keel_sl_park_commit(drain_ctx, KEEL_SL_PARK_WAIT_OP, f->deadline_ns,
                                           NULL, NULL);
            }
            f->armed = false;
            uint64_t next_dl = 0;
            int32_t next_phase = f->phase;
            int32_t join_code = 0;
            int32_t res = kova_vscope_join_complete_stackless(
                f->scope_handle, outcome, f->phase,
                &drain_ctx->wait_op, drain_ctx, f->state,
                &next_dl, &next_phase, &join_code);
            if (res == SL_WAIT_PENDING) {
                f->armed = true;
                f->phase = next_phase;
                f->deadline_ns = next_dl;
                h->state = 1;
                h->async_hdr.suspend_point = 1;
                return keel_sl_park_commit(drain_ctx, KEEL_SL_PARK_WAIT_OP, f->deadline_ns,
                                           NULL, NULL);
            }
        } else {
            uint64_t next_dl = 0;
            int32_t next_phase = f->phase > 0 ? f->phase : 1;
            int32_t join_rc = 0;
            int32_t st = kova_vscope_join_complete_stackless(
                f->scope_handle,
                0,
                -1,
                drain_ctx ? &drain_ctx->wait_op : NULL,
                drain_ctx,
                f->state,
                &next_dl,
                &next_phase,
                &join_rc);
            if (st == SL_WAIT_PENDING && drain_ctx) {
                f->armed = true;
                f->phase = next_phase;
                f->deadline_ns = next_dl;
                h->state = 1;
                h->async_hdr.suspend_point = 1;
                return keel_sl_park_commit(drain_ctx, KEEL_SL_PARK_WAIT_OP, f->deadline_ns,
                                           NULL, NULL);
            }
        }
        f->draining = false;
        h->resume_fn = NULL;
        h->state = 0xFFFFFFFFu;
        h->flags |= KEEL_CORO_HDR_COMPLETED;
        keel_task_frame_free(drain_ctx, h, h->async_hdr.frame_size, h->flags);
        return KEEL_POLL_READY;
    }
    /* Forced destruction must unlink even a cancellation-shielded wait. */
    f->uninterruptible = false;
    sl_waitop_cancel_hook(f);
    sl_waitop_frame_t* owner_sw = keel_task_ctx_single_wait_peek(owner);
    if (owner_sw && f == owner_sw) {
        /* The retained waker references the task. Drain on rearm or task retirement. */
        f->owner = NULL;
    } else {
        keel_task_frame_free(ctx ? ctx : owner, h, h->async_hdr.frame_size, h->flags);
    }
    return KEEL_POLL_READY;
}

static sl_waitop_frame_t* waitop_frame_alloc(keel_task_ctx_t* ctx, uint32_t* out_flags) {
    if (kova_sl_wait_state_size() > sizeof(((sl_waitop_frame_t*)0)->state)) abort();
    *out_flags = 0;
    sl_waitop_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), out_flags);
    if (f) {
        memset(f, 0, sizeof(*f));
        f->owner = ctx;
    }
    return f;
}

static keel_coro_frame_hdr_t* waitop_finish_or_link(keel_task_ctx_t* ctx, sl_waitop_frame_t* f,
                                                    uint32_t flags, int32_t status, int32_t* out,
                                                    const char* fn_name) {
    if (status != SL_WAIT_PENDING) {
        keel_task_frame_free(ctx, f, sizeof(*f), flags);
        if (out) *out = status;
        return NULL;
    }
    f->owner = ctx;
    f->out = out;
    f->armed = true;
    keel_coro_frame_link(ctx, &f->hdr, sl_waitop_resume, sl_waitop_destroy, fn_name, sizeof(*f), flags);
    return &f->hdr;
}

/* Register directly in the task. The arm primitives perform the full
 * fast attempt (including cancellation, deadlines and channel ordering)
 * before publishing the intrusive node. Link a continuation only on park. */
static sl_waitop_frame_t* single_wait(keel_task_ctx_t* ctx) {
    sl_waitop_frame_t* f = keel_task_ctx_single_wait_ensure(ctx);
    if (!f || f->owner || kova_sl_wait_state_size() > sizeof(f->state))
        keel_rt_fatal_trap("invalid single-resource wait registration");
    f->deadline_ns = 0;
    return f;
}

static keel_coro_frame_hdr_t* single_finish(keel_task_ctx_t* ctx, int32_t status,
        int32_t* out, int64_t* wide, bool shielded, const char* name) {
    if (status != SL_WAIT_PENDING) {
        if (status == SL_WAIT_READY) kova_sl_record_ready();
        if (out) *out = status;
        if (wide) *wide = status;
        return NULL;
    }
    sl_waitop_frame_t* f = keel_task_ctx_single_wait_peek(ctx);
    if (!f) keel_rt_fatal_trap("missing single-resource wait frame");
    memset(&f->hdr, 0, sizeof(f->hdr));
    memset(&f->out, 0, sizeof(*f) - offsetof(sl_waitop_frame_t, out));
    f->owner = ctx;
    f->wide_out = wide;
    f->uninterruptible = shielded;
    return waitop_finish_or_link(ctx, f, 0, status, out, name);
}

keel_coro_frame_hdr_t* keel_sl_comutex_lock_init(keel_task_ctx_t* ctx, void* mutex, void* cancel,
                                                 int64_t deadline, int32_t* out) {
    sl_waitop_frame_t* f = single_wait(ctx);
    int32_t st = kova_sl_arm_comutex(mutex, cancel, deadline, &ctx->wait_op, ctx, f->state, &f->deadline_ns);
    return single_finish(ctx, st, out, NULL, false, "keel.sl.comutex_lock");
}

keel_coro_frame_hdr_t* keel_sl_semaphore_acquire_wait_init(keel_task_ctx_t* ctx, void* sem, void* cancel,
                                                           int64_t deadline, int32_t* out) {
    uint32_t flags = 0;
    sl_waitop_frame_t* f = waitop_frame_alloc(ctx, &flags);
    if (!f) { if (out) *out = SL_WAIT_CLOSED; return NULL; }
    int32_t st = kova_sl_arm_semaphore(sem, cancel, deadline, &ctx->wait_op, ctx, f->state, &f->deadline_ns);
    return waitop_finish_or_link(ctx, f, flags, st, out, "keel.sl.semaphore_acquire");
}

static keel_coro_frame_hdr_t* sl_semaphore_acquire_uninterruptible_init(keel_task_ctx_t* ctx, void* sem,
                                                                        int32_t* out) {
    uint32_t flags = 0;
    sl_waitop_frame_t* f = waitop_frame_alloc(ctx, &flags);
    if (!f) { if (out) *out = SL_WAIT_CLOSED; return NULL; }
    f->uninterruptible = true;
    int32_t st = kova_sl_arm_semaphore_uninterruptible(sem, &ctx->wait_op, ctx, f->state, &f->deadline_ns);
    return waitop_finish_or_link(ctx, f, flags, st, out, "keel.sl.semaphore_acquire");
}

static keel_coro_frame_hdr_t* sl_rwlock_init_mode(keel_task_ctx_t* ctx, void* rw, size_t mode,
                                                  void* cancel, int64_t deadline, int32_t* out,
                                                  const char* name) {
    uint32_t flags = 0;
    sl_waitop_frame_t* f = waitop_frame_alloc(ctx, &flags);
    if (!f) { if (out) *out = SL_WAIT_CLOSED; return NULL; }
    if (mode == 1 || mode == 3) {
        f->kind = SL_WAITOP_RWLOCK_EXCL;
        f->extra_ptr = rw;
    }
    int32_t st = kova_sl_arm_rwlock(rw, mode, cancel, deadline, &ctx->wait_op, ctx, f->state, &f->deadline_ns);
    return waitop_finish_or_link(ctx, f, flags, st, out, name);
}

keel_coro_frame_hdr_t* keel_sl_upgradable_rwlock_read_wait_init(keel_task_ctx_t* ctx, void* rw, void* cancel,
                                                                int64_t deadline, int32_t* out) {
    return sl_rwlock_init_mode(ctx, rw, 0, cancel, deadline, out, "keel.sl.rwlock_read");
}

keel_coro_frame_hdr_t* keel_sl_upgradable_rwlock_write_wait_init(keel_task_ctx_t* ctx, void* rw, void* cancel,
                                                                 int64_t deadline, int32_t* out) {
    return sl_rwlock_init_mode(ctx, rw, 1, cancel, deadline, out, "keel.sl.rwlock_write");
}

keel_coro_frame_hdr_t* keel_sl_upgradable_rwlock_upgradable_wait_init(keel_task_ctx_t* ctx, void* rw,
                                                                      void* cancel, int64_t deadline,
                                                                      int32_t* out) {
    return sl_rwlock_init_mode(ctx, rw, 2, cancel, deadline, out, "keel.sl.rwlock_upgradable");
}

keel_coro_frame_hdr_t* keel_sl_upgradable_rwlock_upgrade_wait_init(keel_task_ctx_t* ctx, void* rw,
                                                                   void* cancel, int64_t deadline,
                                                                   int32_t* out) {
    return sl_rwlock_init_mode(ctx, rw, 3, cancel, deadline, out, "keel.sl.rwlock_upgrade");
}

keel_coro_frame_hdr_t* keel_sl_completion_wait_init(keel_task_ctx_t* ctx, void* completion, void* cancel,
                                                    int64_t deadline, int32_t* out) {
    uint32_t flags = 0;
    sl_waitop_frame_t* f = waitop_frame_alloc(ctx, &flags);
    if (!f) { if (out) *out = SL_WAIT_CLOSED; return NULL; }
    int32_t st = kova_sl_arm_completion(completion, cancel, deadline, &ctx->wait_op, ctx, f->state, &f->deadline_ns);
    return waitop_finish_or_link(ctx, f, flags, st, out, "keel.sl.completion_wait");
}

keel_coro_frame_hdr_t* keel_sl_sync_wait_resource_init(keel_task_ctx_t* ctx, uintptr_t owner,
                                                       uintptr_t callback, uintptr_t first,
                                                       uintptr_t second, uintptr_t third,
                                                       void* cancel, int64_t deadline,
                                                       bool fast, bool lock_wait, bool pin_data,
                                                       int32_t* out) {
    (void)pin_data;
    uint32_t flags = 0;
    sl_waitop_frame_t* f = waitop_frame_alloc(ctx, &flags);
    if (!f) { if (out) *out = SL_WAIT_CLOSED; return NULL; }
    int32_t st = kova_sl_arm_resource_predicate(owner, callback, first, second, third,
                                                cancel, deadline, fast, lock_wait,
                                                &ctx->wait_op, ctx, f->state, &f->deadline_ns);
    return waitop_finish_or_link(ctx, f, flags, st, out, "keel.sl.wait_resource");
}

keel_coro_frame_hdr_t* keel_sl_shutdown_wait_init(keel_task_ctx_t* ctx, void* shutdown, void* cancel,
                                                  int64_t deadline, int32_t* out) {
    return keel_sl_completion_wait_init(ctx, shutdown, cancel, deadline, out);
}

keel_coro_frame_hdr_t* keel_sl_oneshot_i64_recv_wait_init(keel_task_ctx_t* ctx, void* ch, int64_t* value_out,
                                                          void* cancel, int64_t deadline, int32_t* out) {
    uint32_t flags = 0;
    sl_waitop_frame_t* f = waitop_frame_alloc(ctx, &flags);
    if (!f) { if (out) *out = SL_WAIT_CLOSED; return NULL; }
    int32_t st = kova_sl_arm_oneshot(ch, value_out, cancel, deadline, &ctx->wait_op, ctx, f->state, &f->deadline_ns);
    return waitop_finish_or_link(ctx, f, flags, st, out, "keel.sl.oneshot_recv");
}

keel_coro_frame_hdr_t* keel_sl_watch_i64_changed_wait_init(keel_task_ctx_t* ctx, const void* ch,
                                                           uint64_t* cursor, int64_t* value_out,
                                                           void* cancel, int64_t deadline, int32_t* out) {
    uint32_t flags = 0;
    sl_waitop_frame_t* f = waitop_frame_alloc(ctx, &flags);
    if (!f) { if (out) *out = SL_WAIT_CLOSED; return NULL; }
    int32_t st = kova_sl_arm_watch(ch, cursor, value_out, cancel, deadline, &ctx->wait_op, ctx,
                                   f->state, &f->deadline_ns);
    return waitop_finish_or_link(ctx, f, flags, st, out, "keel.sl.watch_changed");
}

keel_coro_frame_hdr_t* keel_sl_broadcast_i64_recv_wait_init(keel_task_ctx_t* ctx, const void* ch,
                                                            uint64_t* cursor, int64_t* value_out,
                                                            uint64_t* skipped_out, void* cancel,
                                                            int64_t deadline, int32_t* out) {
    uint32_t flags = 0;
    sl_waitop_frame_t* f = waitop_frame_alloc(ctx, &flags);
    if (!f) { if (out) *out = SL_WAIT_CLOSED; return NULL; }
    int32_t st = kova_sl_arm_broadcast(ch, cursor, value_out, skipped_out, cancel, deadline,
                                       &ctx->wait_op, ctx, f->state, &f->deadline_ns);
    return waitop_finish_or_link(ctx, f, flags, st, out, "keel.sl.broadcast_recv");
}

/* ============================================================
 * Wave 2: Capacity-1 Specialized Channel (KovaChan1) &
 * Compact 144B Intrusive Single-Wait Continuation Frame
 * ============================================================ */
#define KOVA_CH1_CLOSED   (1u << 0)
#define KOVA_CH1_OCCUPIED (1u << 1)
#define KOVA_CH1_PERMITS  (1u << 2)
#define KOVA_CH1_MAGIC    0x43483121u

enum {
    KOVA_CH1_NODE_COMPACT = 0u,
    KOVA_CH1_NODE_GENERIC = 1u,
};

typedef struct kova_chan1_node {
    struct kova_chan1_node* prev;
    struct kova_chan1_node* next;
    uint8_t kind;
    uint8_t is_send;
    uint8_t is_reserve;
    uint8_t linked;
    uint8_t shielded;
    uint8_t pad[3];
    int64_t value;
    int64_t* out_slot;
    void* task_view;
    uint64_t wait_gen;
    _Atomic int32_t outcome;
} kova_chan1_node_t;

typedef struct kova_chan1_gen_node {
    kova_chan1_node_t base;
    void* generic_waiter;
    void* generic_node;
    void* generic_op;
    size_t generic_arm;
    void (*retire_fn)(void*);
    _Atomic size_t* hint_ptr;
} kova_chan1_gen_node_t;

typedef struct sl_chan1_wait {
    keel_coro_frame_hdr_t hdr; /* 48 B */
    kova_chan1_node_t node;    /* 64 B */
    void* ch;                  /*  8 B */
    int32_t* out;              /*  8 B */
    int64_t* wide_out;         /*  8 B */
    keel_task_ctx_t* owner;    /*  8 B */
} sl_chan1_wait_t;

_Static_assert(sizeof(sl_chan1_wait_t) <= 160, "compact single-wait fits 128-160B budget");
_Static_assert(sizeof(sl_chan1_wait_t) <= KEEL_TASK_INLINE_FRAME_BYTES,
               "compact single-wait fits 192B inline frame");
_Static_assert(sizeof(sl_chan1_wait_t) <= sizeof(keel_wait_op_t) + sizeof(keel_carrier_wait_node_t),
               "compact single-wait embeds directly in task wait_op + wait_node (160B)");
#define KEEL_CORO_HDR_EMBEDDED_CHAN1 (1u << 16)

typedef struct kova_chan1 {
    /* Exact prefix match for rt.sync.mpmc.Ring. */
    uint64_t capacity;
    uint64_t size;
    uint64_t mask;
    uintptr_t slots;
    uint8_t permits;
    uint8_t pad[3];
    uint32_t magic;
    keel_lightlock_t lock;
    uint32_t flags;
    int64_t slot;
    uint64_t reserved;
    void* reserved_peer;
    kova_chan1_node_t* recv_head;
    kova_chan1_node_t* recv_tail;
    kova_chan1_node_t* send_head;
    kova_chan1_node_t* send_tail;
    uint64_t incarnation, ticket;
    uint16_t detail;
} kova_chan1_t;

typedef struct {
    uint8_t is_generic;
    void* task_view;
    uint64_t wait_gen;
    int32_t status;
    keel_carrier_waker_t waker;
} kova_ch1_wake_t;

/* Waiter / WaitNodeLinks / WaitRegistration byte offsets (verified against waiters.kova & carrier_queue.kova). */
enum {
    KOVA_W_NODE      = 0u,
    KOVA_W_DATA      = 88u,
    KOVA_W_ARM       = 96u,
    KOVA_W_RETIRE    = 104u,
    KOVA_WN_PREV     = 0u,
    KOVA_WN_NEXT     = 8u,
    KOVA_WN_QUEUE    = 16u,
    KOVA_WN_OP       = 24u,
    KOVA_WN_DONE     = 48u,
    KOVA_TR_SEND     = 0u,
    KOVA_TR_RESERVE  = 1u,
    KOVA_TR_VALUE    = 8u,
    KOVA_TR_OUT      = 16u,
    KOVA_LIM_CANCEL  = 16u,
    KOVA_LIM_DEADLINE= 0u,
    KOVA_LIM_CARM    = 24u,
    KOVA_LIM_DARM    = 8u,
    KOVA_LIM_TASK    = 32u,
    KOVA_LIM_ARMS    = 48u,
    KOVA_LIM_COUNT   = 56u,
    KOVA_NO_ARM_VAL  = ~0ULL,
};

extern void kova_wait_op_lock(void* op);
extern void kova_wait_op_unlock(void* op);
extern void kova_sl_live_reg_insert(void* sched, void* task);

bool kova_chan1_is(const void* ch) {
    if (!ch) return false;
    const kova_chan1_t* c = (const kova_chan1_t*)ch;
    return c->capacity == 1ULL && c->magic == KOVA_CH1_MAGIC;
}

void* kova_chan1_create(bool permits) {
    kova_chan1_t* c = (kova_chan1_t*)calloc(1, sizeof(*c));
    if (!c) return NULL;
    c->capacity = 1ULL;
    c->size = 1ULL;
    c->mask = 0ULL;
    c->slots = 0u;
    c->permits = permits ? 1u : 0u;
    c->magic = KOVA_CH1_MAGIC;
    c->incarnation = keel_resource_next_incarnation();
    if (!keel_lightlock_init(&c->lock)) {
        free(c);
        return NULL;
    }
    c->flags = permits ? KOVA_CH1_PERMITS : 0u;
    return c;
}

void kova_chan1_destroy(void* ch) {
    kova_chan1_t* c = (kova_chan1_t*)ch;
    if (!c) return;
    if (c->reserved != 0ULL) {
        keel_rt_fatal_trap("channel destroyed with an outstanding send permit");
        return;
    }
    keel_lightlock_destroy(&c->lock);
    c->magic = 0u;
    free(c);
}


static inline void ch1_q_push(kova_chan1_node_t** head, kova_chan1_node_t** tail, kova_chan1_node_t* n) {
    n->prev = *tail;
    n->next = NULL;
    if (*tail) (*tail)->next = n;
    else *head = n;
    *tail = n;
    n->linked = 1u;
    if (n->kind == KOVA_CH1_NODE_COMPACT) kova_sl_registration(n->task_view, true);
}

static inline void ch1_q_unlink(kova_chan1_node_t** head, kova_chan1_node_t** tail, kova_chan1_node_t* n) {
    if (!n->linked) return;
    if (n->prev) n->prev->next = n->next;
    else *head = n->next;
    if (n->next) n->next->prev = n->prev;
    else *tail = n->prev;
    n->prev = NULL;
    n->next = NULL;
    n->linked = 0u;
    if (n->kind == KOVA_CH1_NODE_COMPACT) kova_sl_registration(n->task_view, false);
}

/* Copy everything needed by the producer before publishing outcome.
 * The owner may immediately destroy the embedded frame after the store. */
static kova_ch1_wake_t ch1_pin(kova_chan1_node_t* node, int32_t status) {
    kova_ch1_wake_t wake = {.task_view = node->task_view, .wait_gen = node->wait_gen,
                            .status = status};
    if (!kova_sl_delivery_retain(wake.task_view, wake.wait_gen))
        keel_rt_fatal_trap("invalid compact channel registration");
    return wake;
}

static void ch1_settle(kova_chan1_node_t* node, kova_ch1_wake_t wake) {
    atomic_store_explicit(&node->outcome, wake.status, memory_order_release);
    RT053_HOOK(RT053_H_OUTCOME_STORED, wake.task_view, wake.wait_gen);
}

static void ch1_deliver_wakes(const kova_ch1_wake_t* wakes, size_t count) {
    for (size_t i = 0; i < count; ++i) {
        if (wakes[i].is_generic) {
            if (wakes[i].waker.target) {
                keel_waker_wake(wakes[i].waker);
                keel_waker_release(wakes[i].waker);
            }
        } else if (wakes[i].task_view) {
            kova_sl_wait_wake_ctrl(wakes[i].task_view, wakes[i].wait_gen, wakes[i].status);
            kova_sl_delivery_release(wakes[i].task_view, wakes[i].wait_gen);
        }
    }
}

void kova_chan1_lock(void* ch) {
    kova_chan1_t* c = (kova_chan1_t*)ch;
    if (c) keel_lightlock_lock(&c->lock);
}

void kova_chan1_unlock(void* ch) {
    kova_chan1_t* c = (kova_chan1_t*)ch;
    if (c) keel_lightlock_unlock(&c->lock);
}

static void ch1_finish_generic_node_locked(kova_chan1_gen_node_t* g) {
    /* P0-6(a): Invoke retire_fn strictly BEFORE publishing wn->done = 1 (release)
     * so the waiter cannot free the waiter struct while retire_fn still accesses it. */
    void (*retire_fn)(void*) = g->retire_fn;
    void* waiter = g->generic_waiter;
    uint8_t* wn = (uint8_t*)g->generic_node;
    if (wn) {
        *(uintptr_t*)(wn + KOVA_WN_PREV) = 0u;
        *(uintptr_t*)(wn + KOVA_WN_QUEUE) = 0u;
    }
    if (retire_fn && waiter) {
        retire_fn(waiter);
    }
    if (wn) {
        atomic_store_explicit((_Atomic uint8_t*)(wn + KOVA_WN_DONE), 1u, memory_order_release);
    }
}

static bool ch1_claim_generic_locked(kova_chan1_gen_node_t* g, int32_t status,
                                     int64_t deliver_val, bool write_val,
                                     kova_ch1_wake_t* out_wake) {
    void* op = g->generic_op;
    if (!op) {
        if (write_val && g->base.out_slot) *g->base.out_slot = deliver_val;
        atomic_store_explicit(&g->base.outcome, status, memory_order_release);
        ch1_finish_generic_node_locked(g);
        *out_wake = (kova_ch1_wake_t){0};
        return true;
    }
    /* Lock order is strictly ch->lock -> op_lock (generic KovaChan1 waiters never call try_apply). */
    kova_wait_op_lock(op);
    bool won = false;
    keel_carrier_waker_t waker = {0};
    if (keel_wait_op_outcome((keel_wait_op_t*)op) == SL_WAIT_PENDING) {
        if (write_val && g->base.out_slot) *g->base.out_slot = deliver_val;
        waker = keel_wait_op_claim_locked((keel_wait_op_t*)op, (keel_wait_outcome_t)status, g->generic_arm, 0u);
        won = (waker.target != NULL) || (keel_wait_op_outcome((keel_wait_op_t*)op) != SL_WAIT_PENDING);
    }
    kova_wait_op_unlock(op);
    ch1_finish_generic_node_locked(g);
    if (won && waker.target) {
        *out_wake = (kova_ch1_wake_t){ .is_generic = 1u, .waker = waker };
    } else {
        *out_wake = (kova_ch1_wake_t){0};
    }
    return won;
}

/* The channel lock serializes ticket ownership with the occupied bit.
 * A reservation alone does not transfer a value. Match mpmc.observe_slot
 * and observe_direct detail codes (buffered, direct, permit). */
static void ch1_publish(kova_chan1_t* c, int64_t value, bool permit) {
    c->slot = value;
    c->flags |= KOVA_CH1_OCCUPIED;
    c->ticket = kova_obs_active() ? obs_next_incarnation() : 0;
    if (!c->ticket) return;
    c->detail = permit ? 3 : 1;
    obs_operation(OBS_CHANNEL, c->incarnation, c->ticket, keel_carrier_current_owner_id(),
                  c->ticket, 1, c->ticket, c->detail, OBS_OK);
}

static void ch1_consume(kova_chan1_t* c, int64_t* out) {
    if (out) *out = c->slot;
    c->flags &= ~KOVA_CH1_OCCUPIED;
    uint64_t ticket = c->ticket;
    c->ticket = 0;
    if (ticket && kova_obs_active())
        obs_operation(OBS_CHANNEL + 1, c->incarnation, ticket, keel_carrier_current_owner_id(),
                      ticket, 1, ticket, c->detail, OBS_OK);
}

static void ch1_direct(kova_chan1_t* c) {
    if (!kova_obs_active()) return;
    uint64_t ticket = obs_next_incarnation() | (UINT64_C(1) << 63);
    obs_operation(OBS_CHANNEL, c->incarnation, ticket, 0, 0, 1, ticket, 2, OBS_OK);
    obs_operation(OBS_CHANNEL + 1, c->incarnation, ticket, 0, 0, 1, ticket, 2, OBS_OK);
}

static bool ch1_handoff_to_recv_locked(kova_chan1_t* c, int64_t value,
                                       kova_ch1_wake_t* wakes, size_t* wake_count, size_t max_wakes) {
    while (c->recv_head && *wake_count < max_wakes) {
        kova_chan1_node_t* w = c->recv_head;
        ch1_q_unlink(&c->recv_head, &c->recv_tail, w);
        if (w->kind == KOVA_CH1_NODE_COMPACT) {
            kova_ch1_wake_t compact = ch1_pin(w, SL_WAIT_READY);
            if (w->out_slot) *w->out_slot = value;
            ch1_settle(w, compact);
            wakes[(*wake_count)++] = compact;
            kova_sl_wave2_stat_inc_chan1_handoff();
            ch1_direct(c);
            return true;
        }
        kova_chan1_gen_node_t* g = (kova_chan1_gen_node_t*)w;
        kova_ch1_wake_t wk = {0};
        bool won = ch1_claim_generic_locked(g, SL_WAIT_READY, value, true, &wk);
        free(g);
        if (won) {
            if (wk.waker.target) wakes[(*wake_count)++] = wk;
            ch1_direct(c);
            return true;
        }
    }
    return false;
}

static void ch1_pump_senders_locked(kova_chan1_t* c, kova_ch1_wake_t* wakes,
                                    size_t* wake_count, size_t max_wakes) {
    while (c->send_head && *wake_count < max_wakes) {
        uint64_t used = ((c->flags & KOVA_CH1_OCCUPIED) ? 1ULL : 0ULL) + c->reserved;
        if (used >= 1ULL) break;
        if (c->flags & KOVA_CH1_CLOSED) break;
        kova_chan1_node_t* s = c->send_head;
        if (s->is_reserve) {
            ch1_q_unlink(&c->send_head, &c->send_tail, s);
            if (s->kind == KOVA_CH1_NODE_GENERIC) {
                kova_chan1_gen_node_t* g = (kova_chan1_gen_node_t*)s;
                kova_ch1_wake_t wk = {0};
                void* op = g->generic_op;
                bool won = false;
                if (op) {
                    kova_wait_op_lock(op);
                    if (keel_wait_op_outcome((keel_wait_op_t*)op) == SL_WAIT_PENDING) {
                        c->reserved += 1ULL;
                        wk.is_generic = 1u;
                        wk.waker = keel_wait_op_claim_locked((keel_wait_op_t*)op, (keel_wait_outcome_t)SL_WAIT_READY, g->generic_arm, 0u);
                        won = true;
                    }
                    kova_wait_op_unlock(op);
                    ch1_finish_generic_node_locked(g);
                }
                free(g);
                if (won && wk.waker.target) wakes[(*wake_count)++] = wk;
                continue;
            }
            kova_ch1_wake_t compact = ch1_pin(s, SL_WAIT_READY);
            c->reserved += 1ULL;
            ch1_settle(s, compact);
            wakes[(*wake_count)++] = compact;
            continue;
        }
        /* P0-5(a): For direct senders, prefer handing off directly to a waiting
         * receiver (using address-ordered dual op lock for generic/generic pairs)
         * before buffering into c->slot so receivers never strand. */
        if (s->kind == KOVA_CH1_NODE_COMPACT) {
            if (*wake_count + 2u > max_wakes) break;
            kova_ch1_wake_t compact = ch1_pin(s, SL_WAIT_READY);
            ch1_q_unlink(&c->send_head, &c->send_tail, s);
            bool handed = ch1_handoff_to_recv_locked(c, s->value, wakes, wake_count, max_wakes);
            if (!handed) {
                ch1_publish(c, s->value, false);
            }
            ch1_settle(s, compact);
            wakes[(*wake_count)++] = compact;
            kova_sl_wave2_stat_inc_chan1_handoff();
            if (handed) continue;
            break;
        }
        kova_chan1_gen_node_t* g = (kova_chan1_gen_node_t*)s;
        void* sop = g->generic_op;
        if (!sop) {
            if (*wake_count + 2u > max_wakes) break;
            ch1_q_unlink(&c->send_head, &c->send_tail, s);
            bool handed = ch1_handoff_to_recv_locked(c, g->base.value, wakes, wake_count, max_wakes);
            if (!handed) {
                ch1_publish(c, g->base.value, false);
            }
            atomic_store_explicit(&g->base.outcome, SL_WAIT_READY, memory_order_release);
            ch1_finish_generic_node_locked(g);
            free(g);
            if (handed) continue;
            break;
        }
        /* Generic sender with select op: try waiting receivers first with dual-op locking. */
        if (*wake_count + 2u > max_wakes) break;
        bool s_done = false;
        bool handed = false;
        kova_chan1_node_t* r = c->recv_head;
        while (r && *wake_count + 2u <= max_wakes) {
            kova_chan1_node_t* next_r = r->next;
            if (r->kind == KOVA_CH1_NODE_COMPACT) {
                kova_wait_op_lock(sop);
                if (keel_wait_op_outcome((keel_wait_op_t*)sop) != SL_WAIT_PENDING) {
                    kova_wait_op_unlock(sop);
                    ch1_q_unlink(&c->send_head, &c->send_tail, s);
                    ch1_finish_generic_node_locked(g);
                    free(g);
                    s_done = true;
                    break;
                }
                ch1_q_unlink(&c->send_head, &c->send_tail, s);
                ch1_q_unlink(&c->recv_head, &c->recv_tail, r);
                kova_ch1_wake_t compact = ch1_pin(r, SL_WAIT_READY);
                if (r->out_slot) *r->out_slot = g->base.value;
                ch1_settle(r, compact);
                keel_carrier_waker_t sw = keel_wait_op_claim_locked((keel_wait_op_t*)sop, (keel_wait_outcome_t)SL_WAIT_READY, g->generic_arm, 0u);
                kova_wait_op_unlock(sop);
                ch1_finish_generic_node_locked(g);
                free(g);
                wakes[(*wake_count)++] = compact;
                if (sw.target) wakes[(*wake_count)++] = (kova_ch1_wake_t){ .is_generic = 1u, .waker = sw };
                kova_sl_wave2_stat_inc_chan1_handoff();
                s_done = true;
                handed = true;
                break;
            }
            kova_chan1_gen_node_t* rg = (kova_chan1_gen_node_t*)r;
            void* rop = rg->generic_op;
            if (rop == sop) {
                r = next_r;
                continue;
            }
            if (!rop) {
                kova_wait_op_lock(sop);
                if (keel_wait_op_outcome((keel_wait_op_t*)sop) != SL_WAIT_PENDING) {
                    kova_wait_op_unlock(sop);
                    ch1_q_unlink(&c->send_head, &c->send_tail, s);
                    ch1_finish_generic_node_locked(g);
                    free(g);
                    s_done = true;
                    break;
                }
                ch1_q_unlink(&c->send_head, &c->send_tail, s);
                ch1_q_unlink(&c->recv_head, &c->recv_tail, r);
                if (rg->base.out_slot) *rg->base.out_slot = g->base.value;
                atomic_store_explicit(&rg->base.outcome, SL_WAIT_READY, memory_order_release);
                keel_carrier_waker_t sw = keel_wait_op_claim_locked((keel_wait_op_t*)sop, (keel_wait_outcome_t)SL_WAIT_READY, g->generic_arm, 0u);
                kova_wait_op_unlock(sop);
                ch1_finish_generic_node_locked(rg);
                free(rg);
                ch1_finish_generic_node_locked(g);
                free(g);
                if (sw.target) wakes[(*wake_count)++] = (kova_ch1_wake_t){ .is_generic = 1u, .waker = sw };
                s_done = true;
                handed = true;
                break;
            }
            /* Dual-op address-ordered lock under c->lock. */
            if ((uintptr_t)sop < (uintptr_t)rop) {
                kova_wait_op_lock(sop);
                kova_wait_op_lock(rop);
            } else {
                kova_wait_op_lock(rop);
                kova_wait_op_lock(sop);
            }
            bool s_ok = (keel_wait_op_outcome((keel_wait_op_t*)sop) == SL_WAIT_PENDING);
            bool r_ok = (keel_wait_op_outcome((keel_wait_op_t*)rop) == SL_WAIT_PENDING);
            if (!s_ok) {
                ch1_q_unlink(&c->send_head, &c->send_tail, s);
                kova_wait_op_unlock(rop);
                kova_wait_op_unlock(sop);
                ch1_finish_generic_node_locked(g);
                free(g);
                s_done = true;
                break;
            }
            if (!r_ok) {
                ch1_q_unlink(&c->recv_head, &c->recv_tail, r);
                kova_wait_op_unlock(rop);
                kova_wait_op_unlock(sop);
                ch1_finish_generic_node_locked(rg);
                free(rg);
                r = next_r;
                continue;
            }
            ch1_q_unlink(&c->send_head, &c->send_tail, s);
            ch1_q_unlink(&c->recv_head, &c->recv_tail, r);
            if (rg->base.out_slot) *rg->base.out_slot = g->base.value;
            keel_carrier_waker_t rw = keel_wait_op_claim_locked((keel_wait_op_t*)rop, (keel_wait_outcome_t)SL_WAIT_READY, rg->generic_arm, 0u);
            keel_carrier_waker_t sw = keel_wait_op_claim_locked((keel_wait_op_t*)sop, (keel_wait_outcome_t)SL_WAIT_READY, g->generic_arm, 0u);
            kova_wait_op_unlock(rop);
            kova_wait_op_unlock(sop);
            ch1_finish_generic_node_locked(rg);
            free(rg);
            ch1_finish_generic_node_locked(g);
            free(g);
            if (rw.target) wakes[(*wake_count)++] = (kova_ch1_wake_t){ .is_generic = 1u, .waker = rw };
            if (sw.target) wakes[(*wake_count)++] = (kova_ch1_wake_t){ .is_generic = 1u, .waker = sw };
            s_done = true;
            handed = true;
            break;
        }
        if (s_done) {
            if (handed) ch1_direct(c);
            continue;
        }
        /* No waiting receiver matched; buffer sender's value into c->slot. */
        ch1_q_unlink(&c->send_head, &c->send_tail, s);
        kova_ch1_wake_t wk = {0};
        bool won = false;
        kova_wait_op_lock(sop);
        if (keel_wait_op_outcome((keel_wait_op_t*)sop) == SL_WAIT_PENDING) {
            ch1_publish(c, g->base.value, false);
            wk.is_generic = 1u;
            wk.waker = keel_wait_op_claim_locked((keel_wait_op_t*)sop, (keel_wait_outcome_t)SL_WAIT_READY, g->generic_arm, 0u);
            won = true;
        }
        kova_wait_op_unlock(sop);
        ch1_finish_generic_node_locked(g);
        free(g);
        if (won && wk.waker.target) wakes[(*wake_count)++] = wk;
        if (won) break;
    }
}

static void ch1_drain_closed_locked(kova_chan1_t* c, kova_ch1_wake_t* wakes,
                                    size_t* wake_count, size_t max_wakes) {
    while (c->send_head && *wake_count < max_wakes) {
        kova_chan1_node_t* s = c->send_head;
        ch1_q_unlink(&c->send_head, &c->send_tail, s);
        if (s->kind == KOVA_CH1_NODE_COMPACT) {
            kova_ch1_wake_t compact = ch1_pin(s, SL_WAIT_CLOSED);
            ch1_settle(s, compact);
            wakes[(*wake_count)++] = compact;
        } else {
            kova_chan1_gen_node_t* g = (kova_chan1_gen_node_t*)s;
            kova_ch1_wake_t wk = {0};
            (void)ch1_claim_generic_locked(g, SL_WAIT_CLOSED, 0, false, &wk);
            free(g);
            if (wk.waker.target) wakes[(*wake_count)++] = wk;
        }
    }
    if ((c->flags & KOVA_CH1_OCCUPIED) == 0u && c->reserved == 0ULL) {
        while (c->recv_head && *wake_count < max_wakes) {
            kova_chan1_node_t* r = c->recv_head;
            ch1_q_unlink(&c->recv_head, &c->recv_tail, r);
            if (r->kind == KOVA_CH1_NODE_COMPACT) {
                kova_ch1_wake_t compact = ch1_pin(r, SL_WAIT_CLOSED);
                ch1_settle(r, compact);
                wakes[(*wake_count)++] = compact;
            } else {
                kova_chan1_gen_node_t* g = (kova_chan1_gen_node_t*)r;
                kova_ch1_wake_t wk = {0};
                (void)ch1_claim_generic_locked(g, SL_WAIT_CLOSED, 0, false, &wk);
                free(g);
                if (wk.waker.target) wakes[(*wake_count)++] = wk;
            }
        }
    }
}

static int32_t ch1_try_locked(kova_chan1_t* c, bool send, bool reserve,
                              int64_t value, int64_t* out_slot,
                              kova_ch1_wake_t* wakes, size_t* wake_count, size_t max_wakes) {
    if (send) {
        if (c->flags & KOVA_CH1_CLOSED) return SL_WAIT_CLOSED;
        if (reserve) {
            if (!c->permits) return 6;
            uint64_t used = ((c->flags & KOVA_CH1_OCCUPIED) ? 1ULL : 0ULL) + c->reserved;
            if (used >= 1ULL || c->send_head != NULL) return SL_WAIT_PENDING;
            c->reserved += 1ULL;
            return SL_WAIT_READY;
        }
        uint64_t used = ((c->flags & KOVA_CH1_OCCUPIED) ? 1ULL : 0ULL) + c->reserved;
        if (used >= 1ULL || c->send_head != NULL) return SL_WAIT_PENDING;
        if (ch1_handoff_to_recv_locked(c, value, wakes, wake_count, max_wakes)) {
            return SL_WAIT_READY;
        }
        ch1_publish(c, value, false);
        return SL_WAIT_READY;
    }
    /* Receive */
    if (c->flags & KOVA_CH1_OCCUPIED) {
        ch1_consume(c, out_slot);
        ch1_pump_senders_locked(c, wakes, wake_count, max_wakes);
        if ((c->flags & KOVA_CH1_CLOSED) != 0u) {
            ch1_drain_closed_locked(c, wakes, wake_count, max_wakes);
        }
        return SL_WAIT_READY;
    }
    if ((c->flags & KOVA_CH1_CLOSED) != 0u && c->reserved == 0ULL) {
        return SL_WAIT_CLOSED;
    }
    return SL_WAIT_PENDING;
}

static inline bool ch1_has_closed_waiters_locked(const kova_chan1_t* c) {
    if ((c->flags & KOVA_CH1_CLOSED) == 0u) return false;
    return (c->send_head != NULL) ||
           (((c->flags & KOVA_CH1_OCCUPIED) == 0u) && c->reserved == 0ULL && c->recv_head != NULL);
}

static void ch1_drain_closed_all(kova_chan1_t* c) {
    for (;;) {
        kova_ch1_wake_t wakes[16];
        size_t n = 0u;
        keel_lightlock_lock(&c->lock);
        if (!ch1_has_closed_waiters_locked(c)) {
            keel_lightlock_unlock(&c->lock);
            return;
        }
        ch1_drain_closed_locked(c, wakes, &n, 16u);
        bool more = ch1_has_closed_waiters_locked(c);
        keel_lightlock_unlock(&c->lock);
        ch1_deliver_wakes(wakes, n);
        if (!more) return;
    }
}

void kova_chan1_close(void* ch) {
    kova_chan1_t* c = (kova_chan1_t*)ch;
    if (!c) return;
    kova_ch1_wake_t wakes[16];
    size_t n = 0u;
    keel_lightlock_lock(&c->lock);
    c->flags |= KOVA_CH1_CLOSED;
    ch1_drain_closed_locked(c, wakes, &n, 16u);
    bool more = ch1_has_closed_waiters_locked(c);
    keel_lightlock_unlock(&c->lock);
    ch1_deliver_wakes(wakes, n);
    if (more) ch1_drain_closed_all(c);
}

static void ch1_drain_pending_all(kova_chan1_t* c) {
    for (;;) {
        kova_ch1_wake_t wakes[16];
        size_t n = 0u;
        keel_lightlock_lock(&c->lock);
        bool can_pump = ((c->flags & (KOVA_CH1_CLOSED | KOVA_CH1_OCCUPIED)) == 0u) &&
                        (c->reserved == 0ULL) && (c->send_head != NULL);
        if (can_pump) ch1_pump_senders_locked(c, wakes, &n, 16u);
        if (ch1_has_closed_waiters_locked(c)) ch1_drain_closed_locked(c, wakes, &n, 16u);
        bool more = (((c->flags & (KOVA_CH1_CLOSED | KOVA_CH1_OCCUPIED)) == 0u) &&
                     (c->reserved == 0ULL) && (c->send_head != NULL)) ||
                    ch1_has_closed_waiters_locked(c);
        keel_lightlock_unlock(&c->lock);
        if (n == 0u && !more) return;
        ch1_deliver_wakes(wakes, n);
        if (!more) return;
    }
}

void kova_chan1_finish_permit(void* ch, bool send, int64_t value) {
    kova_chan1_t* c = (kova_chan1_t*)ch;
    if (!c) return;
    kova_ch1_wake_t wakes[16];
    size_t n = 0u;
    bool more_pending = false;
    keel_lightlock_lock(&c->lock);
    if (c->reserved == 0ULL) {
        keel_lightlock_unlock(&c->lock);
        keel_rt_fatal_trap("channel send permit underflow");
        return;
    }
    c->reserved -= 1ULL;
    if (send) {
        if ((c->flags & KOVA_CH1_OCCUPIED) != 0u) {
            keel_lightlock_unlock(&c->lock);
            keel_rt_fatal_trap("channel send permit lost its reserved capacity");
            return;
        }
        if (!ch1_handoff_to_recv_locked(c, value, wakes, &n, 16u)) {
            ch1_publish(c, value, true);
        } else if ((c->flags & KOVA_CH1_CLOSED) != 0u) {
            /* P0-5(b): After handing off to R1 on a closed channel, drain R2+! */
            ch1_drain_closed_locked(c, wakes, &n, 16u);
        }
    } else {
        ch1_pump_senders_locked(c, wakes, &n, 16u);
        if ((c->flags & KOVA_CH1_CLOSED) != 0u) {
            ch1_drain_closed_locked(c, wakes, &n, 16u);
        }
    }
    more_pending = (((c->flags & (KOVA_CH1_CLOSED | KOVA_CH1_OCCUPIED)) == 0u) &&
                    (c->reserved == 0ULL) && (c->send_head != NULL)) ||
                   ch1_has_closed_waiters_locked(c);
    keel_lightlock_unlock(&c->lock);
    ch1_deliver_wakes(wakes, n);
    if (more_pending) ch1_drain_pending_all(c);
}

int32_t kova_chan1_try_op(void* ch, bool send, bool reserve, int64_t value, int64_t* out_slot) {
    kova_chan1_t* c = (kova_chan1_t*)ch;
    if (!c) return SL_WAIT_CLOSED;
    kova_ch1_wake_t wakes[16];
    size_t n = 0u;
    keel_lightlock_lock(&c->lock);
    int32_t st = ch1_try_locked(c, send, reserve, value, out_slot, wakes, &n, 16u);
    bool more_closed = ch1_has_closed_waiters_locked(c);
    keel_lightlock_unlock(&c->lock);
    ch1_deliver_wakes(wakes, n);
    if (more_closed) ch1_drain_closed_all(c);
    return st;
}

static bool ch1_limits_interrupted(void* limits, void* winner, int32_t* out_status) {
    if (!limits) return false;
    uint8_t* lm = (uint8_t*)limits;
    void* task = *(void**)(lm + KOVA_LIM_TASK);
    void* cancel = *(void**)(lm + KOVA_LIM_CANCEL);
    uint64_t deadline = *(uint64_t*)(lm + KOVA_LIM_DEADLINE);
    if (keel_task_exec_canceled(task) || (cancel && keel_cancel_is_canceled(cancel))) {
        if (winner) *(size_t*)winner = *(size_t*)(lm + KOVA_LIM_CARM);
        *out_status = SL_WAIT_CANCELED;
        return true;
    }
    size_t count = *(size_t*)(lm + KOVA_LIM_COUNT);
    if (count) {
        uint8_t* arms = *(uint8_t**)(lm + KOVA_LIM_ARMS);
        for (size_t i = 0; i < count; ++i) {
            uint8_t* arm = arms + i * 24u;
            int32_t kind = *(int32_t*)arm;
            void* res = *(void**)(arm + 8u);
            if (kind == 3 && res && keel_cancel_is_canceled(res)) {
                if (winner) *(size_t*)winner = i;
                *out_status = SL_WAIT_CANCELED;
                return true;
            }
        }
    }
    if (deadline != 0ULL && keel_monotonic_now_ns() >= deadline) {
        if (winner) *(size_t*)winner = *(size_t*)(lm + KOVA_LIM_DARM);
        *out_status = SL_WAIT_TIMED_OUT;
        return true;
    }
    return false;
}

#define CH1_OP_ALREADY_DONE (-99)

static inline void ch1_lock_two_ops(void* a, void* b) {
    if ((uintptr_t)a < (uintptr_t)b) {
        kova_wait_op_lock(a);
        kova_wait_op_lock(b);
    } else if ((uintptr_t)a > (uintptr_t)b) {
        kova_wait_op_lock(b);
        kova_wait_op_lock(a);
    } else {
        kova_wait_op_lock(a);
    }
}

static inline void ch1_unlock_two_ops(void* a, void* b) {
    kova_wait_op_unlock(a);
    if (a != b) kova_wait_op_unlock(b);
}

/* Lock order: c->lock -> op_lock(lower) -> op_lock(higher).
 * Never mutates channel state if `op` is already decided by another select arm. */
static int32_t ch1_try_for_op_locked(kova_chan1_t* c, bool send, bool reserve,
                                     int64_t value, int64_t* out_slot,
                                     void* op, size_t arm,
                                     kova_ch1_wake_t* self_wake,
                                     kova_ch1_wake_t* wakes, size_t* wake_count, size_t max_wakes) {
    *self_wake = (kova_ch1_wake_t){0};
    if (!op) return ch1_try_locked(c, send, reserve, value, out_slot, wakes, wake_count, max_wakes);

    kova_wait_op_lock(op);
    if (keel_wait_op_outcome((keel_wait_op_t*)op) != SL_WAIT_PENDING) {
        kova_wait_op_unlock(op);
        return CH1_OP_ALREADY_DONE;
    }

    if (send) {
        if (c->flags & KOVA_CH1_CLOSED) {
            keel_carrier_waker_t waker = keel_wait_op_claim_locked((keel_wait_op_t*)op, (keel_wait_outcome_t)SL_WAIT_CLOSED, arm, 0u);
            kova_wait_op_unlock(op);
            if (waker.target) *self_wake = (kova_ch1_wake_t){ .is_generic = 1u, .waker = waker };
            return SL_WAIT_CLOSED;
        }
        if (reserve) {
            if (!c->permits) {
                keel_carrier_waker_t waker = keel_wait_op_claim_locked((keel_wait_op_t*)op, (keel_wait_outcome_t)6, arm, 0u);
                kova_wait_op_unlock(op);
                if (waker.target) *self_wake = (kova_ch1_wake_t){ .is_generic = 1u, .waker = waker };
                return 6;
            }
            uint64_t used = ((c->flags & KOVA_CH1_OCCUPIED) ? 1ULL : 0ULL) + c->reserved;
            if (used >= 1ULL || c->send_head != NULL) {
                kova_wait_op_unlock(op);
                return SL_WAIT_PENDING;
            }
            c->reserved += 1ULL;
            keel_carrier_waker_t waker = keel_wait_op_claim_locked((keel_wait_op_t*)op, (keel_wait_outcome_t)SL_WAIT_READY, arm, 0u);
            kova_wait_op_unlock(op);
            if (waker.target) *self_wake = (kova_ch1_wake_t){ .is_generic = 1u, .waker = waker };
            return SL_WAIT_READY;
        }
        uint64_t used = ((c->flags & KOVA_CH1_OCCUPIED) ? 1ULL : 0ULL) + c->reserved;
        if (used >= 1ULL || c->send_head != NULL) {
            kova_wait_op_unlock(op);
            return SL_WAIT_PENDING;
        }
        /* Direct send: try waiting receivers while strictly preserving winner-first for both ops. */
        kova_chan1_node_t* r = c->recv_head;
        while (r && *wake_count < max_wakes) {
            kova_chan1_node_t* next_r = r->next;
            if (r->kind == KOVA_CH1_NODE_COMPACT) {
                ch1_q_unlink(&c->recv_head, &c->recv_tail, r);
                kova_ch1_wake_t compact = ch1_pin(r, SL_WAIT_READY);
                if (r->out_slot) *r->out_slot = value;
                ch1_settle(r, compact);
                wakes[(*wake_count)++] = compact;
                kova_sl_wave2_stat_inc_chan1_handoff();
                keel_carrier_waker_t waker = keel_wait_op_claim_locked((keel_wait_op_t*)op, (keel_wait_outcome_t)SL_WAIT_READY, arm, 0u);
                kova_wait_op_unlock(op);
                if (waker.target) *self_wake = (kova_ch1_wake_t){ .is_generic = 1u, .waker = waker };
                ch1_direct(c);
                return SL_WAIT_READY;
            }
            kova_chan1_gen_node_t* g = (kova_chan1_gen_node_t*)r;
            void* peer_op = g->generic_op;
            if (peer_op == op) {
                /* Do not match two arms belonging to the same select op. */
                r = next_r;
                continue;
            }
            if (!peer_op) {
                ch1_q_unlink(&c->recv_head, &c->recv_tail, r);
                if (g->base.out_slot) *g->base.out_slot = value;
                atomic_store_explicit(&g->base.outcome, SL_WAIT_READY, memory_order_release);
                ch1_finish_generic_node_locked(g);
                free(g);
                keel_carrier_waker_t waker = keel_wait_op_claim_locked((keel_wait_op_t*)op, (keel_wait_outcome_t)SL_WAIT_READY, arm, 0u);
                kova_wait_op_unlock(op);
                if (waker.target) *self_wake = (kova_ch1_wake_t){ .is_generic = 1u, .waker = waker };
                ch1_direct(c);
                return SL_WAIT_READY;
            }
            /* Dual-op handoff: release op lock, acquire both in address order under c->lock. */
            kova_wait_op_unlock(op);
            ch1_lock_two_ops(op, peer_op);
            if (keel_wait_op_outcome((keel_wait_op_t*)op) != SL_WAIT_PENDING) {
                ch1_unlock_two_ops(op, peer_op);
                return CH1_OP_ALREADY_DONE;
            }
            if (keel_wait_op_outcome((keel_wait_op_t*)peer_op) == SL_WAIT_PENDING) {
                ch1_q_unlink(&c->recv_head, &c->recv_tail, r);
                if (g->base.out_slot) *g->base.out_slot = value;
                keel_carrier_waker_t pw = keel_wait_op_claim_locked((keel_wait_op_t*)peer_op, (keel_wait_outcome_t)SL_WAIT_READY, g->generic_arm, 0u);
                keel_carrier_waker_t sw = keel_wait_op_claim_locked((keel_wait_op_t*)op, (keel_wait_outcome_t)SL_WAIT_READY, arm, 0u);
                ch1_unlock_two_ops(op, peer_op);
                ch1_finish_generic_node_locked(g);
                free(g);
                if (pw.target) wakes[(*wake_count)++] = (kova_ch1_wake_t){ .is_generic = 1u, .waker = pw };
                if (sw.target) *self_wake = (kova_ch1_wake_t){ .is_generic = 1u, .waker = sw };
                ch1_direct(c);
                return SL_WAIT_READY;
            }
            /* Peer already lost its select; retire it and continue holding only op. */
            ch1_q_unlink(&c->recv_head, &c->recv_tail, r);
            kova_wait_op_unlock(peer_op);
            ch1_finish_generic_node_locked(g);
            free(g);
            r = next_r;
        }
        /* No waiting receiver matched; op is still locked and PENDING. */
        ch1_publish(c, value, false);
        keel_carrier_waker_t waker = keel_wait_op_claim_locked((keel_wait_op_t*)op, (keel_wait_outcome_t)SL_WAIT_READY, arm, 0u);
        kova_wait_op_unlock(op);
        if (waker.target) *self_wake = (kova_ch1_wake_t){ .is_generic = 1u, .waker = waker };
        return SL_WAIT_READY;
    }

    /* Receive */
    if (c->flags & KOVA_CH1_OCCUPIED) {
        ch1_consume(c, out_slot);
        keel_carrier_waker_t waker = keel_wait_op_claim_locked((keel_wait_op_t*)op, (keel_wait_outcome_t)SL_WAIT_READY, arm, 0u);
        kova_wait_op_unlock(op);
        if (waker.target) *self_wake = (kova_ch1_wake_t){ .is_generic = 1u, .waker = waker };
        ch1_pump_senders_locked(c, wakes, wake_count, max_wakes);
        if ((c->flags & KOVA_CH1_CLOSED) != 0u) {
            ch1_drain_closed_locked(c, wakes, wake_count, max_wakes);
        }
        return SL_WAIT_READY;
    }
    if ((c->flags & KOVA_CH1_CLOSED) != 0u && c->reserved == 0ULL) {
        keel_carrier_waker_t waker = keel_wait_op_claim_locked((keel_wait_op_t*)op, (keel_wait_outcome_t)SL_WAIT_CLOSED, arm, 0u);
        kova_wait_op_unlock(op);
        if (waker.target) *self_wake = (kova_ch1_wake_t){ .is_generic = 1u, .waker = waker };
        return SL_WAIT_CLOSED;
    }
    kova_wait_op_unlock(op);
    return SL_WAIT_PENDING;
}

int32_t kova_chan1_generic_probe(void* ch, void* waiter, void* limits, void* winner, void* probe_op) {
    (void)probe_op;
    kova_chan1_t* c = (kova_chan1_t*)ch;
    if (!c || !waiter) return SL_WAIT_CLOSED;
    int32_t intr = SL_WAIT_PENDING;
    if (ch1_limits_interrupted(limits, winner, &intr)) return intr;
    uint8_t* wr = (uint8_t*)waiter;
    uint8_t* tr = *(uint8_t**)(wr + KOVA_W_DATA);
    size_t arm = *(size_t*)(wr + KOVA_W_ARM);
    bool send = tr[KOVA_TR_SEND] != 0u;
    bool reserve = tr[KOVA_TR_RESERVE] != 0u;
    int64_t val = *(int64_t*)(tr + KOVA_TR_VALUE);
    int64_t* out_slot = *(int64_t**)(tr + KOVA_TR_OUT);

    kova_ch1_wake_t wakes[16];
    size_t n = 0u;
    keel_lightlock_lock(&c->lock);
    int32_t st = ch1_try_locked(c, send, reserve, val, out_slot, wakes, &n, 16u);
    bool more_closed = ch1_has_closed_waiters_locked(c);
    keel_lightlock_unlock(&c->lock);
    ch1_deliver_wakes(wakes, n);
    if (more_closed) ch1_drain_closed_all(c);
    if (st != SL_WAIT_PENDING && winner) *(size_t*)winner = arm;
    return st;
}

void kova_chan1_generic_register(void* ch, void* waiter) {
    kova_chan1_t* c = (kova_chan1_t*)ch;
    if (!c || !waiter) return;
    uint8_t* wr = (uint8_t*)waiter;
    uint8_t* wn = *(uint8_t**)(wr + KOVA_W_NODE);
    uint8_t* tr = *(uint8_t**)(wr + KOVA_W_DATA);
    void* op = *(void**)(wn + KOVA_WN_OP);
    size_t arm = *(size_t*)(wr + KOVA_W_ARM);
    bool send = tr[KOVA_TR_SEND] != 0u;
    bool reserve = tr[KOVA_TR_RESERVE] != 0u;
    int64_t val = *(int64_t*)(tr + KOVA_TR_VALUE);
    int64_t* out_slot = *(int64_t**)(tr + KOVA_TR_OUT);
    void (*retire_fn)(void*) = *(void (**)(void*))(wr + KOVA_W_RETIRE);

    kova_sl_wave2_stat_inc_chan1_generic();
    kova_ch1_wake_t wakes[16];
    kova_ch1_wake_t self_wk = {0};
    size_t n = 0u;
    keel_lightlock_lock(&c->lock);
    /* Mandatory registration-time recheck under c->lock with winner-first op claim. */
    int32_t st = ch1_try_for_op_locked(c, send, reserve, val, out_slot, op, arm, &self_wk, wakes, &n, 16u);
    if (st != SL_WAIT_PENDING) {
        bool more_closed = ch1_has_closed_waiters_locked(c);
        *(uintptr_t*)(wn + KOVA_WN_PREV) = 0u;
        *(uintptr_t*)(wn + KOVA_WN_QUEUE) = 0u;
        /* P0-6(a): Invoke retire_fn strictly BEFORE publishing wn->done = 1. */
        if (retire_fn) retire_fn(waiter);
        atomic_store_explicit((_Atomic uint8_t*)(wn + KOVA_WN_DONE), 1u, memory_order_release);
        keel_lightlock_unlock(&c->lock);
        if (self_wk.waker.target && n < 16u) wakes[n++] = self_wk;
        ch1_deliver_wakes(wakes, n);
        if (more_closed) ch1_drain_closed_all(c);
        return;
    }
    kova_chan1_gen_node_t* g = (kova_chan1_gen_node_t*)calloc(1, sizeof(*g));
    if (!g) {
        keel_lightlock_unlock(&c->lock);
        if (op) (void)keel_wait_op_try_complete((keel_wait_op_t*)op, (keel_wait_outcome_t)SL_WAIT_CLOSED, arm, 0u);
        return;
    }
    g->base.kind = KOVA_CH1_NODE_GENERIC;
    g->base.is_send = send ? 1u : 0u;
    g->base.is_reserve = reserve ? 1u : 0u;
    g->base.value = val;
    g->base.out_slot = out_slot;
    atomic_init(&g->base.outcome, SL_WAIT_PENDING);
    g->generic_waiter = waiter;
    g->generic_node = wn;
    g->generic_op = op;
    g->generic_arm = arm;
    g->retire_fn = retire_fn;
    *(uintptr_t*)(wn + KOVA_WN_PREV) = (uintptr_t)g;
    *(uintptr_t*)(wn + KOVA_WN_QUEUE) = (uintptr_t)c;
    atomic_store_explicit((_Atomic uint8_t*)(wn + KOVA_WN_DONE), 0u, memory_order_relaxed);
    if (send) ch1_q_push(&c->send_head, &c->send_tail, &g->base);
    else ch1_q_push(&c->recv_head, &c->recv_tail, &g->base);
    keel_lightlock_unlock(&c->lock);
    ch1_deliver_wakes(wakes, n);
}

void kova_chan1_generic_cancel(void* ch, void* op, void* wait_node) {
    kova_chan1_t* c = (kova_chan1_t*)ch;
    if (!c || !wait_node) return;
    uint8_t* wn = (uint8_t*)wait_node;
    kova_chan1_gen_node_t* g = NULL;
    keel_lightlock_lock(&c->lock);
    if (*(uintptr_t*)(wn + KOVA_WN_QUEUE) == (uintptr_t)c) {
        g = (kova_chan1_gen_node_t*)(*(uintptr_t*)(wn + KOVA_WN_PREV));
        if (g && g->base.linked) {
            if (g->base.is_send) ch1_q_unlink(&c->send_head, &c->send_tail, &g->base);
            else ch1_q_unlink(&c->recv_head, &c->recv_tail, &g->base);
            ch1_finish_generic_node_locked(g);
        } else {
            g = NULL;
        }
    }
    keel_lightlock_unlock(&c->lock);
    if (g) {
        free(g);
        if (op) (void)keel_wait_op_try_complete((keel_wait_op_t*)op, (keel_wait_outcome_t)SL_WAIT_CANCELED, (size_t)KOVA_NO_ARM_VAL, 0u);
    }
}

int32_t kova_chan1_wait_blocking(void* ch, int64_t value, int64_t* out_slot,
                                 bool send, bool reserve, void* cancel, int64_t deadline) {
    kova_chan1_t* c = (kova_chan1_t*)ch;
    if (!c) return SL_WAIT_CLOSED;
    if (keel_task_is_canceled()) return SL_WAIT_CANCELED;
    if (reserve && !c->permits) return 6;
    kova_ch1_wake_t wakes[16];
    size_t n = 0u;
    if (!cancel && deadline == 0 && keel_task_shield_state().deadline_ns == 0) {
        keel_lightlock_lock(&c->lock);
        int32_t st = ch1_try_locked(c, send, reserve, value, out_slot, wakes, &n, 16u);
        bool more_closed = ch1_has_closed_waiters_locked(c);
        keel_lightlock_unlock(&c->lock);
        ch1_deliver_wakes(wakes, n);
        if (more_closed) ch1_drain_closed_all(c);
        if (st != SL_WAIT_PENDING) {
            kova_sl_wave2_stat_inc_chan1_fast();
            return st;
        }
    }
    /* Fall back cleanly to generic wait_op/blocking infrastructure using kova_chan1_generic_*. */
    extern int32_t kova_chan1_wait_blocking_slow(void* ch, int64_t value, int64_t* out_slot,
                                                 bool send, bool reserve, void* cancel, int64_t deadline);
    if (send || !out_slot)
        return kova_chan1_wait_blocking_slow(ch, value, out_slot, send, reserve, cancel, deadline);
    /* Wait Core can publish a blocking receiver from a different carrier.
     * Pair the C payload copy with the producer's channel unlock, including
     * when the intervening Wait Core is a separately compiled archive. */
    int64_t received = 0;
    int32_t st = kova_chan1_wait_blocking_slow(ch, value, &received, false, reserve, cancel, deadline);
    if (st == SL_WAIT_READY) {
        keel_lightlock_lock(&c->lock);
        *out_slot = received;
        keel_lightlock_unlock(&c->lock);
    }
    return st;
}

static void kova_chan1_cancel_cb(void* arg) {
    sl_chan1_wait_t* cw = (sl_chan1_wait_t*)arg;
    if (!cw) return;
    kova_chan1_t* c = (kova_chan1_t*)cw->ch;
    if (!c) return;
    bool force_destroy = cw->node.task_view && kova_sl_task_is_force_destroy(cw->node.task_view);
    if (cw->node.shielded && !force_destroy) return;
    kova_ch1_wake_t wake = {0};
    keel_lightlock_lock(&c->lock);
    if (cw->node.linked) {
        wake = ch1_pin(&cw->node, SL_WAIT_CANCELED);
        if (cw->node.is_send) ch1_q_unlink(&c->send_head, &c->send_tail, &cw->node);
        else ch1_q_unlink(&c->recv_head, &c->recv_tail, &cw->node);
        ch1_settle(&cw->node, wake);
    }
    keel_lightlock_unlock(&c->lock);
    if (wake.task_view) ch1_deliver_wakes(&wake, 1);
}

static void ch1_drain_abort_arm(void* task_view, uint64_t wait_gen) {
    for (;;) {
        int32_t ar = kova_sl_tc_abort_arm(task_view, wait_gen);
        if (ar != KOVA_TC_ABORT_HELD) break;
        keel_wait_spin_yield();
    }
}

static int32_t sl_chan1_wait_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sl_chan1_wait_t* cw = (sl_chan1_wait_t*)h;
    kova_chan1_t* c = (kova_chan1_t*)cw->ch;
    void* task_view = cw->node.task_view;
    int32_t st = atomic_load_explicit(&cw->node.outcome, memory_order_acquire);
    if (st == SL_WAIT_PENDING) {
        if (!cw->node.shielded && sl_effective_canceled(ctx)) {
            keel_lightlock_lock(&c->lock);
            if (cw->node.linked) {
                if (cw->node.is_send) ch1_q_unlink(&c->send_head, &c->send_tail, &cw->node);
                else ch1_q_unlink(&c->recv_head, &c->recv_tail, &cw->node);
                atomic_store_explicit(&cw->node.outcome, SL_WAIT_CANCELED, memory_order_release);
                st = SL_WAIT_CANCELED;
            } else {
                st = atomic_load_explicit(&cw->node.outcome, memory_order_acquire);
            }
            keel_lightlock_unlock(&c->lock);
        } else if (h->state == 0) {
            /* Initial arm already transitioned ctrl -> ARMING in kova_chan1_sl_wait. */
            h->state = 1;
            h->async_hdr.suspend_point = 1;
            ctx->park_kind = KEEL_SL_PARK_WAIT_OP;
            ctx->park_deadline_ns = 0ULL;
            RT053_HOOK(RT053_H_PENDING_RETURN, task_view, cw->node.wait_gen);
            kova_sl_note_suspend();
            return KEEL_POLL_PENDING;
        } else {
            /* P0-7(b): Re-park after a non-terminal wake (e.g. shielded cancel / spurious wake):
             * re-check outcome and transition RUNNING/EARLY_NOTIFIED -> ARMING under c->lock! */
            keel_lightlock_lock(&c->lock);
            st = atomic_load_explicit(&cw->node.outcome, memory_order_acquire);
            if (st == SL_WAIT_PENDING && task_view) {
                /* Publish cancel callback BEFORE begin_arm so concurrent cancel leases see valid state. */
                ctx->park_cancel_fn = kova_chan1_cancel_cb;
                ctx->park_cancel_arg = cw;
                bool creq = false;
                uint64_t new_gen = kova_sl_tc_begin_arm(task_view, &creq);
                if (new_gen == 0ULL) {
                    if (cw->node.linked) {
                        if (cw->node.is_send) ch1_q_unlink(&c->send_head, &c->send_tail, &cw->node);
                        else ch1_q_unlink(&c->recv_head, &c->recv_tail, &cw->node);
                    }
                    st = SL_WAIT_CLOSED;
                    atomic_store_explicit(&cw->node.outcome, st, memory_order_release);
                    keel_lightlock_unlock(&c->lock);
                } else if (!cw->node.shielded && (creq || sl_effective_canceled(ctx))) {
                    if (cw->node.linked) {
                        if (cw->node.is_send) ch1_q_unlink(&c->send_head, &c->send_tail, &cw->node);
                        else ch1_q_unlink(&c->recv_head, &c->recv_tail, &cw->node);
                    }
                    cw->node.wait_gen = new_gen;
                    st = SL_WAIT_CANCELED;
                    atomic_store_explicit(&cw->node.outcome, st, memory_order_release);
                    keel_lightlock_unlock(&c->lock);
                } else {
                    cw->node.wait_gen = new_gen;
                    kova_sl_task_set_wait_mode(task_view, KOVA_WAIT_MODE_ATOMIC, new_gen);
                    keel_lightlock_unlock(&c->lock);
                    h->state = 1;
                    h->async_hdr.suspend_point = 1;
                    ctx->park_kind = KEEL_SL_PARK_WAIT_OP;
                    ctx->park_deadline_ns = 0ULL;
                    kova_sl_note_suspend();
                    return KEEL_POLL_PENDING;
                }
            } else {
                keel_lightlock_unlock(&c->lock);
            }
        }
    }
    /* P0-7(c): Drain active cancel leases strictly BEFORE clearing park_cancel_fn/arg or wait_mode! */
    uint64_t wait_gen = cw->node.wait_gen;
    if (task_view) {
        ch1_drain_abort_arm(task_view, wait_gen);
    }
    if (ctx->park_cancel_arg == cw) {
        ctx->park_cancel_fn = NULL;
        ctx->park_cancel_arg = NULL;
        keel_sl_park_clear(ctx);
    }
    if (task_view) {
        kova_sl_task_set_wait_mode(task_view, KOVA_WAIT_MODE_LEGACY, 0ULL);
    }
    if (cw->out) *cw->out = st;
    if (cw->wide_out) *cw->wide_out = st;
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sl_chan1_wait_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sl_chan1_wait_t* cw = (sl_chan1_wait_t*)h;
    keel_task_ctx_t* owner = cw->owner ? cw->owner : ctx;
    kova_chan1_t* c = (kova_chan1_t*)cw->ch;
    if (c && (h->flags & KEEL_CORO_HDR_COMPLETED) == 0u) {
        keel_lightlock_lock(&c->lock);
        if (cw->node.linked) {
            if (cw->node.is_send) ch1_q_unlink(&c->send_head, &c->send_tail, &cw->node);
            else ch1_q_unlink(&c->recv_head, &c->recv_tail, &cw->node);
            atomic_store_explicit(&cw->node.outcome, SL_WAIT_CANCELED, memory_order_release);
        }
        keel_lightlock_unlock(&c->lock);
    }
    /* P0-7(c): Drain active cancel leases strictly BEFORE clearing park_cancel_fn/arg or wait_mode! */
    if (cw->node.task_view) {
        ch1_drain_abort_arm(cw->node.task_view, cw->node.wait_gen);
    }
    if (owner && owner->park_cancel_arg == cw) {
        owner->park_cancel_fn = NULL;
        owner->park_cancel_arg = NULL;
        keel_sl_park_clear(owner);
    }
    if (cw->node.task_view) {
        kova_sl_task_set_wait_mode(cw->node.task_view, KOVA_WAIT_MODE_LEGACY, 0ULL);
    }
    if ((h->flags & KEEL_CORO_HDR_EMBEDDED_CHAN1) == 0u) {
        keel_task_frame_free(owner, h, h->async_hdr.frame_size, h->flags);
    } else if (owner) {
        owner->wait_op.waker = (keel_carrier_waker_t){NULL, NULL};
    }
    return KEEL_POLL_READY;
}

keel_coro_frame_hdr_t* kova_chan1_sl_wait(keel_task_ctx_t* ctx, void* ch, int64_t value,
                                          int64_t* slot, bool send, bool reserve,
                                          void* cancel, int64_t deadline,
                                          int32_t* out, int64_t* wide) {
    kova_chan1_t* c = (kova_chan1_t*)ch;
    if (!c) {
        if (out) *out = SL_WAIT_CLOSED;
        if (wide) *wide = SL_WAIT_CLOSED;
        return NULL;
    }
    bool shielded = ctx && (ctx->cancel_shield_depth != 0u || ctx->cleanup_depth != 0u);
    if (!shielded && sl_effective_canceled(ctx)) {
        if (out) *out = SL_WAIT_CANCELED;
        if (wide) *wide = SL_WAIT_CANCELED;
        return NULL;
    }
    if (reserve && !c->permits) {
        if (out) *out = 6;
        if (wide) *wide = 6;
        return NULL;
    }
    /* P1-2: Route cancel-token, deadline, or timed cancel-shield waits through generic waitop frame. */
    if (cancel != NULL || deadline != 0 || (ctx && ctx->cancel_shield_deadline != 0ULL)) {
        sl_waitop_frame_t* f = single_wait(ctx);
        int32_t st = kova_sl_arm_mpmc_chan(ch, value, slot, send, reserve, cancel, deadline,
                                           &ctx->wait_op, ctx, f->state, &f->deadline_ns);
        return single_finish(ctx, st, out, wide, shielded,
                             reserve ? "keel.sl.mpmc_reserve" :
                             send ? "keel.sl.mpmc_send" : "keel.sl.mpmc_recv");
    }

    kova_ch1_wake_t wakes[16];
    size_t n = 0u;
    keel_lightlock_lock(&c->lock);
    int32_t st = ch1_try_locked(c, send, reserve, value, slot, wakes, &n, 16u);
    if (st != SL_WAIT_PENDING) {
        bool more_closed = ch1_has_closed_waiters_locked(c);
        keel_lightlock_unlock(&c->lock);
        ch1_deliver_wakes(wakes, n);
        if (more_closed) ch1_drain_closed_all(c);
        kova_sl_wave2_stat_inc_chan1_fast();
        if (st == SL_WAIT_READY) kova_sl_record_ready();
        if (out) *out = st;
        if (wide) *wide = st;
        return NULL;
    }

    void* task_view = ctx ? ctx->sched_task_view : NULL;
    bool is_pool_task = false;
    if (task_view) {
        void* sched = (void*)(uintptr_t)((keel_sl_task_layout_t*)task_view)->sched;
        if (sched) is_pool_task = (((keel_sl_sched_layout_t*)sched)->local == 0u);
    }
    if (!is_pool_task) {
        keel_lightlock_unlock(&c->lock);
        ch1_deliver_wakes(wakes, n);
        sl_waitop_frame_t* f = single_wait(ctx);
        int32_t gst = kova_sl_arm_mpmc_chan(ch, value, slot, send, reserve, NULL, 0,
                                            &ctx->wait_op, ctx, f->state, &f->deadline_ns);
        return single_finish(ctx, gst, out, wide, shielded,
                             reserve ? "keel.sl.mpmc_reserve" :
                             send ? "keel.sl.mpmc_send" : "keel.sl.mpmc_recv");
    }

    uint32_t flags = 0u;
    sl_chan1_wait_t* cw = NULL;
    if (kova_sl_task_get_wait_mode(task_view) == KOVA_WAIT_MODE_LEGACY &&
        ctx->park_cancel_arg == NULL &&
        ctx->wait_op.waker.target == NULL) {
        /* Reuse task-owned wait_op + wait_node (160B, already hot in keel_task_ctx_t!):
         * zero allocation, zero inline_miss, zero memset! */
        cw = (sl_chan1_wait_t*)(void*)&ctx->wait_op;
        flags = KEEL_CORO_HDR_EMBEDDED_CHAN1;
    } else {
        cw = (sl_chan1_wait_t*)keel_task_frame_alloc(ctx, sizeof(*cw), &flags);
    }
    if (!cw) {
        keel_lightlock_unlock(&c->lock);
        ch1_deliver_wakes(wakes, n);
        if (out) *out = SL_WAIT_CLOSED;
        if (wide) *wide = SL_WAIT_CLOSED;
        return NULL;
    }
    /* Explicit field initialization (zero full memset!). */
    cw->node.prev = NULL;
    cw->node.next = NULL;
    cw->node.kind = KOVA_CH1_NODE_COMPACT;
    cw->node.is_send = send ? 1u : 0u;
    cw->node.is_reserve = reserve ? 1u : 0u;
    cw->node.linked = 0u;
    cw->node.shielded = shielded ? 1u : 0u;
    cw->node.value = value;
    cw->node.out_slot = slot;
    cw->node.task_view = task_view;
    cw->node.wait_gen = 0ULL;
    atomic_init(&cw->node.outcome, SL_WAIT_PENDING);
    cw->ch = ch;
    cw->out = out;
    cw->wide_out = wide;
    cw->owner = ctx;

    /* Publish cancel callback BEFORE ARMING so any concurrent cancel lease sees valid state. */
    ctx->park_cancel_fn = kova_chan1_cancel_cb;
    ctx->park_cancel_arg = cw;

    bool creq = false;
    uint64_t gen = kova_sl_tc_begin_arm(task_view, &creq);
    if (gen == 0ULL) {
        ctx->park_cancel_fn = NULL;
        ctx->park_cancel_arg = NULL;
        keel_lightlock_unlock(&c->lock);
        if ((flags & KEEL_CORO_HDR_EMBEDDED_CHAN1) == 0u) {
            keel_task_frame_free(ctx, cw, sizeof(*cw), flags);
        }
        ch1_deliver_wakes(wakes, n);
        if (out) *out = SL_WAIT_CLOSED;
        if (wide) *wide = SL_WAIT_CLOSED;
        return NULL;
    }
    cw->node.wait_gen = gen;
    kova_sl_task_set_wait_mode(task_view, KOVA_WAIT_MODE_ATOMIC, gen);
    if (!shielded && (creq || sl_effective_canceled(ctx) ||
                      atomic_load_explicit(&ctx->canceled, memory_order_acquire))) {
        /* Unlock c->lock BEFORE draining cancel leases to avoid ABBA with kova_chan1_cancel_cb. */
        keel_lightlock_unlock(&c->lock);
        ch1_drain_abort_arm(task_view, gen);
        kova_sl_task_set_wait_mode(task_view, KOVA_WAIT_MODE_LEGACY, 0);
        ctx->park_cancel_fn = NULL;
        ctx->park_cancel_arg = NULL;
        if ((flags & KEEL_CORO_HDR_EMBEDDED_CHAN1) == 0u) {
            keel_task_frame_free(ctx, cw, sizeof(*cw), flags);
        }
        ch1_deliver_wakes(wakes, n);
        if (out) *out = SL_WAIT_CANCELED;
        if (wide) *wide = SL_WAIT_CANCELED;
        return NULL;
    }
    if (send) ch1_q_push(&c->send_head, &c->send_tail, &cw->node);
    else ch1_q_push(&c->recv_head, &c->recv_tail, &cw->node);
    keel_lightlock_unlock(&c->lock);

    RT053_HOOK(RT053_H_CHANNEL_LINKED, task_view, gen);
    ch1_deliver_wakes(wakes, n);
    keel_coro_frame_link(ctx, &cw->hdr, sl_chan1_wait_resume, sl_chan1_wait_destroy,
                         reserve ? "keel.sl.chan1_reserve" :
                         send ? "keel.sl.chan1_send" : "keel.sl.chan1_recv",
                         sizeof(*cw), flags);
    kova_sl_wave2_stat_inc_chan1_compact_park();
    return &cw->hdr;
}

static keel_coro_frame_hdr_t* channel_wait(keel_task_ctx_t* ctx, void* ch, int64_t value,
        int64_t* slot, bool send, bool reserve, void* cancel, int64_t deadline,
        int32_t* out, int64_t* wide) {
    if (kova_chan1_is(ch)) {
        return kova_chan1_sl_wait(ctx, ch, value, slot, send, reserve, cancel, deadline, out, wide);
    }
    sl_waitop_frame_t* f = single_wait(ctx);
    int32_t st = kova_sl_arm_mpmc_chan(ch, value, slot, send, reserve, cancel, deadline,
                                       &ctx->wait_op, ctx, f->state, &f->deadline_ns);
    return single_finish(ctx, st, out, wide, false, reserve ? "keel.sl.mpmc_reserve" :
                         send ? "keel.sl.mpmc_send" : "keel.sl.mpmc_recv");
}

keel_coro_frame_hdr_t* keel_sl_mpmc_chan_recv_wait_init(keel_task_ctx_t* ctx, void* ch, int64_t* slot_out,
                                                        void* cancel, int64_t deadline, int32_t* out) {
    return channel_wait(ctx, ch, 0, slot_out, false, false, cancel, deadline, out, NULL);
}

keel_coro_frame_hdr_t* keel_sl_mpmc_chan_send_wait_init(keel_task_ctx_t* ctx, void* ch, int64_t value,
                                                        void* cancel, int64_t deadline, int32_t* out) {
    return channel_wait(ctx, ch, value, NULL, true, false, cancel, deadline, out, NULL);
}

keel_coro_frame_hdr_t* keel_sl_mpmc_chan_reserve_wait_init(keel_task_ctx_t* ctx, void* ch, void* cancel,
                                                           int64_t deadline, int32_t* out) {
    return channel_wait(ctx, ch, 0, NULL, true, true, cancel, deadline, out, NULL);
}

keel_coro_frame_hdr_t* keel_sl_once_begin_init(keel_task_ctx_t* ctx, void* once, void* cancel,
                                               int64_t deadline, int32_t* out) {
    uint32_t flags = 0;
    sl_waitop_frame_t* f = waitop_frame_alloc(ctx, &flags);
    if (!f) { if (out) *out = SL_WAIT_CLOSED; return NULL; }
    int32_t st = keel_once_begin_stackless(once, cancel, deadline, &ctx->wait_op, ctx, f->state, &f->deadline_ns);
    return waitop_finish_or_link(ctx, f, flags, st, out, "keel.sl.once_begin");
}

keel_coro_frame_hdr_t* keel_sl_singleflight_begin_init(keel_task_ctx_t* ctx, void* flight, int64_t key,
                                                       bool cache, void* cancel, int64_t deadline,
                                                       void** token_out, int64_t* value_out, bool* shared_out,
                                                       int32_t* out) {
    uint32_t flags = 0;
    sl_waitop_frame_t* f = waitop_frame_alloc(ctx, &flags);
    if (!f) { if (out) *out = SL_WAIT_CLOSED; return NULL; }
    void* call_token = NULL;
    int32_t st = keel_singleflight_begin_stackless(flight, key, cache, cancel, deadline,
                                                   &ctx->wait_op, ctx, f->state,
                                                   &call_token, value_out, shared_out, &f->deadline_ns);
    if (st != SL_WAIT_PENDING) {
        if (token_out) *token_out = call_token;
        keel_task_frame_free(ctx, f, sizeof(*f), flags);
        if (out) *out = st;
        return NULL;
    }
    f->kind = SL_WAITOP_SINGLEFLIGHT;
    f->extra_ptr = call_token;
    f->sf_flight = flight;
    f->token_out = token_out;
    f->value_out = value_out;
    f->shared_out = shared_out;
    return waitop_finish_or_link(ctx, f, flags, st, out, "keel.sl.singleflight_begin");
}

keel_coro_frame_hdr_t* keel_sl_vscope_join_init(keel_task_ctx_t* ctx, int64_t scope, int32_t* out) {
    uint32_t flags = 0;
    sl_waitop_frame_t* f = waitop_frame_alloc(ctx, &flags);
    if (!f) { if (out) *out = -1; return NULL; }
    f->kind = SL_WAITOP_VSCOPE_JOIN;
    f->scope_handle = scope;
    int32_t join_code = 0;
    int32_t st = kova_vscope_join_arm_stackless(scope, &ctx->wait_op, ctx, f->state,
                                                &f->deadline_ns, &f->phase, &join_code);
    if (st != SL_WAIT_PENDING) {
        keel_task_frame_free(ctx, f, sizeof(*f), flags);
        if (out) *out = join_code;
        return NULL;
    }
    return waitop_finish_or_link(ctx, f, flags, st, out, "keel.sl.vscope_join");
}

keel_coro_frame_hdr_t* keel_sl_vsupervisor_drain_init(keel_task_ctx_t* ctx, int64_t supervisor, int32_t* out) {
    uint32_t flags = 0;
    sl_waitop_frame_t* f = waitop_frame_alloc(ctx, &flags);
    if (!f) { if (out) *out = 0; return NULL; }
    int32_t st = kova_vsupervisor_drain_arm_stackless(supervisor, &ctx->wait_op, ctx, f->state);
    if (st != SL_WAIT_PENDING) {
        keel_task_frame_free(ctx, f, sizeof(*f), flags);
        if (out) *out = 0;
        return NULL;
    }
    return waitop_finish_or_link(ctx, f, flags, st, out, "keel.sl.vsupervisor_drain");
}

/* ============================================================
 * 7. Select Stackless Frame (stores SelectRegistration[] in TaskFrameArena)
 * ============================================================ */

typedef struct {
    keel_coro_frame_hdr_t hdr;
    keel_task_ctx_t* owner;
    void* select_state;
    uint64_t deadline_ns;
    size_t* winner_out;
    int32_t* out;
} sl_select_frame_t;

static void sl_select_cancel_hook(void* arg) {
    sl_select_frame_t* f = (sl_select_frame_t*)arg;
    if (!f || !f->select_state) return;
    keel_task_ctx_t* ctx = f->owner ? f->owner : keel_sl_current_ctx();
    void* st = f->select_state;
    f->select_state = NULL;
    if (ctx) (void)kova_select_finish_stackless(st, &ctx->wait_op, f->winner_out, false, true);
}

static int32_t sl_select_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sl_select_frame_t* f = (sl_select_frame_t*)h;
    /* A budget requeue may have consumed the winning arm's notification
     * before the first resume. Only park if the select is still pending. */
    if (h->state != 0) keel_sl_park_clear(ctx);
    bool timed_out = f->deadline_ns != 0 && keel_monotonic_now_ns() >= f->deadline_ns;
    bool canceled = sl_effective_canceled(ctx);
    int32_t outcome = SL_WAIT_CLOSED;
    if (f->select_state) {
        outcome = kova_select_finish_stackless(f->select_state, &ctx->wait_op, f->winner_out, timed_out, canceled);
        if (outcome == SL_WAIT_PENDING) {
            h->state = 1;
            h->async_hdr.suspend_point = 1;
            return keel_sl_park_commit(ctx, KEEL_SL_PARK_WAIT_OP, f->deadline_ns, sl_select_cancel_hook, f);
        }
        f->select_state = NULL;
    }
    if (f->out) *f->out = outcome;
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sl_select_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sl_select_frame_t* f = (sl_select_frame_t*)h;
    keel_task_ctx_t* owner = f->owner ? f->owner : ctx;
    if (!f->owner) f->owner = ctx;
    if (owner && owner->park_cancel_arg == f) keel_sl_park_clear(owner);
    if (ctx && ctx != owner && ctx->park_cancel_arg == f) keel_sl_park_clear(ctx);
    sl_select_cancel_hook(f);
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

keel_coro_frame_hdr_t* keel_sl_select_wait_init(keel_task_ctx_t* ctx, const void* arms, size_t count,
                                                void* cancel, int64_t deadline, size_t* winner_out,
                                                int32_t* out) {
    uint32_t flags = 0;
    sl_select_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    if (!f) { if (out) *out = SL_WAIT_CLOSED; return NULL; }
    memset(f, 0, sizeof(*f));
    f->owner = ctx;
    int32_t st = kova_select_arm_stackless(arms, count, cancel, deadline, winner_out,
                                           &ctx->wait_op, ctx, &f->select_state, &f->deadline_ns);
    if (st != SL_WAIT_PENDING) {
        keel_task_frame_free(ctx, f, sizeof(*f), flags);
        if (out) *out = st;
        return NULL;
    }
    f->winner_out = winner_out;
    f->out = out;
    keel_coro_frame_link(ctx, &f->hdr, sl_select_resume, sl_select_destroy,
                         "keel.sl.select_wait", sizeof(*f), flags);
    return &f->hdr;
}

/* ============================================================
 * 8. Unified FIFO Shared Lock Admission Domain (M5-BUG-8)
 *    & Cooperative VThread Join Frames
 * ============================================================ */

extern bool kova_slock_push_cleanup(void* lock, int32_t kind);

enum {
    KOVA_SLOCK_MUTEX    = 0,
    KOVA_SLOCK_RW_READ  = 1,
    KOVA_SLOCK_RW_WRITE = 2,
    KOVA_SLOCK_SHARDS   = 64,
    KOVA_SLOCK_POISON_TRAP_KIND = 5,
    KOVA_SLOCK_POISON_OFFSET = 4,
    KOVA_SLOCK_TRAP_ON_POISON_OFFSET = 5,
};

enum {
    KOVA_WAITER_WAITING  = 0u,
    KOVA_WAITER_GRANTED  = 1u,
    KOVA_WAITER_CANCELED = 2u,
    KOVA_WAITER_POISONED = 3u,
};

typedef struct slock_waiter {
    struct slock_waiter* prev;
    struct slock_waiter* next;
    void* lock;
    keel_wait_op_t* op;
    int32_t kind;
    _Atomic uint8_t state;
    bool queued;
} slock_waiter_t;

typedef struct {
    keel_lightlock_t gate;
    slock_waiter_t* head;
    slock_waiter_t* tail;
} slock_shard_t;

#define SLOCK_SHARD_1 { KEEL_LIGHTLOCK_INIT, NULL, NULL }
#define SLOCK_SHARD_4 SLOCK_SHARD_1, SLOCK_SHARD_1, SLOCK_SHARD_1, SLOCK_SHARD_1
#define SLOCK_SHARD_16 SLOCK_SHARD_4, SLOCK_SHARD_4, SLOCK_SHARD_4, SLOCK_SHARD_4
static slock_shard_t g_slock_shards[KOVA_SLOCK_SHARDS] = {
    SLOCK_SHARD_16, SLOCK_SHARD_16, SLOCK_SHARD_16, SLOCK_SHARD_16
};
#undef SLOCK_SHARD_16
#undef SLOCK_SHARD_4
#undef SLOCK_SHARD_1

static inline slock_shard_t* slock_shard_for(const void* lock) {
    uintptr_t a = (uintptr_t)lock;
    size_t idx = ((a >> 4) ^ (a >> 11) ^ (a >> 19)) & (KOVA_SLOCK_SHARDS - 1u);
    return &g_slock_shards[idx];
}

static inline _Atomic int32_t* slock_state_ptr(void* lock) {
    return (_Atomic int32_t*)lock;
}

static inline bool slock_is_poisoned(const void* lock) {
    const _Atomic bool* p = (const _Atomic bool*)((const uint8_t*)lock + KOVA_SLOCK_POISON_OFFSET);
    return atomic_load_explicit(p, memory_order_acquire);
}

static inline bool slock_trap_on_poison(const void* lock) {
    const _Atomic bool* t = (const _Atomic bool*)((const uint8_t*)lock + KOVA_SLOCK_TRAP_ON_POISON_OFFSET);
    return atomic_load_explicit(t, memory_order_relaxed);
}

static inline void slock_maybe_trap_poison(const void* lock) {
    if (slock_is_poisoned(lock) && slock_trap_on_poison(lock)) {
        keel_trap_with_kind((keel_trap_kind_t)KOVA_SLOCK_POISON_TRAP_KIND,
                            "acquisition of a poisoned shared lock");
    }
}

static void slock_unlink_locked(slock_shard_t* shard, slock_waiter_t* w) {
    if (!w->queued) return;
    if (w->prev) w->prev->next = w->next;
    else shard->head = w->next;
    if (w->next) w->next->prev = w->prev;
    else shard->tail = w->prev;
    w->prev = w->next = NULL;
    w->queued = false;
}

static bool slock_has_waiter_locked(const slock_shard_t* shard, const void* lock) {
    for (const slock_waiter_t* w = shard->head; w != NULL; w = w->next) {
        if (w->lock == lock) return true;
    }
    return false;
}

static int32_t slock_try_cas_locked(void* lock, int32_t kind) {
    if (slock_is_poisoned(lock)) return -1;
    _Atomic int32_t* st = slock_state_ptr(lock);
    bool acquired = false;
    if (kind == KOVA_SLOCK_RW_READ) {
        int32_t readers = atomic_load_explicit(st, memory_order_relaxed);
        while (readers >= 0 && readers < INT32_MAX) {
            if (atomic_compare_exchange_weak_explicit(st, &readers, readers + 1,
                                                      memory_order_acquire,
                                                      memory_order_relaxed)) {
                acquired = true;
                break;
            }
        }
    } else {
        int32_t expected = 0;
        int32_t held = (kind == KOVA_SLOCK_MUTEX) ? 1 : -1;
        acquired = atomic_compare_exchange_strong_explicit(st, &expected, held,
                                                           memory_order_acquire,
                                                           memory_order_relaxed);
    }
    if (!acquired) return 0;
    if (slock_is_poisoned(lock)) {
        if (kind == KOVA_SLOCK_RW_READ) {
            atomic_fetch_sub_explicit(st, 1, memory_order_release);
        } else {
            atomic_store_explicit(st, 0, memory_order_release);
        }
        return -1;
    }
    return 1;
}

enum { SLOCK_WAKE_BATCH_CAP = 32 };

typedef struct {
    keel_carrier_waker_t buf[SLOCK_WAKE_BATCH_CAP];
    size_t count;
} slock_wake_batch_t;

static inline void slock_wake_batch_init(slock_wake_batch_t* b) {
    b->count = 0;
}

static inline void slock_wake_batch_push(slock_wake_batch_t* b, keel_carrier_waker_t w) {
    if (!w.target) return;
    if (b->count >= SLOCK_WAKE_BATCH_CAP) keel_rt_fatal_trap("slock wake batch overflow");
    b->buf[b->count++] = w;
}

static void slock_wake_batch_flush(slock_wake_batch_t* b) {
    for (size_t i = 0; i < b->count; ++i) {
        keel_waker_wake(b->buf[i]);
        keel_waker_release(b->buf[i]);
    }
    b->count = 0;
}

static keel_carrier_waker_t slock_claim_waiter_locked(slock_waiter_t* w, uint8_t terminal) {
    /* P0 #1: Read w->op and claim/retain the waker BEFORE publishing terminal
     * state, so a concurrent waiter observing GRANTED cannot destroy w while
     * the granter still accesses it. The release store MUST be the final touch. */
    keel_wait_op_t* op = w->op;
    keel_carrier_waker_t wake = {NULL, NULL};
    if (op) {
        keel_wait_gate_lock(&op->gate);
        wake = keel_wait_op_claim_locked(op, KEEL_WAIT_OK, KEEL_WAIT_NO_ARM, 0);
        keel_wait_gate_unlock(&op->gate);
    }
    atomic_store_explicit(&w->state, terminal, memory_order_release);
    return wake;
}

/* Called with shard->gate held. Grants at most SLOCK_WAKE_BATCH_CAP waiters
 * into `wakes` with zero heap allocation. Returns true if more poisoned or
 * contiguous head reader waiters remain and the caller should flush outside
 * shard->gate and re-enter the loop. */
static bool slock_grant_batch_locked(slock_shard_t* shard, void* lock, int32_t kind,
                                     bool exclusive_handoff, slock_wake_batch_t* wakes) {
    _Atomic int32_t* st = slock_state_ptr(lock);
    if (slock_is_poisoned(lock)) {
        if (exclusive_handoff || atomic_load_explicit(st, memory_order_acquire) == 0) {
            atomic_store_explicit(st, 0, memory_order_release);
        }
        bool more = false;
        slock_waiter_t* w = shard->head;
        while (w != NULL) {
            slock_waiter_t* next = w->next;
            if (w->lock == lock) {
                if (wakes->count == SLOCK_WAKE_BATCH_CAP) {
                    more = true;
                    break;
                }
                slock_unlink_locked(shard, w);
                slock_wake_batch_push(wakes, slock_claim_waiter_locked(w, KOVA_WAITER_POISONED));
            }
            w = next;
        }
        return more;
    }

    slock_waiter_t* first = NULL;
    for (slock_waiter_t* w = shard->head; w != NULL; w = w->next) {
        if (w->lock == lock) {
            first = w;
            break;
        }
    }
    if (!first) {
        if (exclusive_handoff) {
            atomic_store_explicit(st, 0, memory_order_release);
        }
        return false;
    }

    if (kind == KOVA_SLOCK_MUTEX) {
        /* Direct handoff: keep locked == 1 so no barger can steal ownership. */
        if (!exclusive_handoff) {
            int32_t expected = 0;
            if (!atomic_compare_exchange_strong_explicit(st, &expected, 1,
                                                         memory_order_acquire,
                                                         memory_order_relaxed)) {
                return false;
            }
        }
        slock_unlink_locked(shard, first);
        slock_wake_batch_push(wakes, slock_claim_waiter_locked(first, KOVA_WAITER_GRANTED));
        return false;
    }

    if (first->kind == KOVA_SLOCK_RW_WRITE) {
        /* Grant FIFO head writer exclusively only when lock is free/handed off. */
        if (!exclusive_handoff) {
            int32_t expected = 0;
            if (!atomic_compare_exchange_strong_explicit(st, &expected, -1,
                                                         memory_order_acquire,
                                                         memory_order_relaxed)) {
                return false;
            }
        } else {
            atomic_store_explicit(st, -1, memory_order_release);
        }
        slock_unlink_locked(shard, first);
        slock_wake_batch_push(wakes, slock_claim_waiter_locked(first, KOVA_WAITER_GRANTED));
        return false;
    }

    /* Grant up to SLOCK_WAKE_BATCH_CAP contiguous head readers (stopping at first writer). */
    int32_t batch = 0;
    bool more = false;
    for (slock_waiter_t* w = first; w != NULL; w = w->next) {
        if (w->lock != lock) continue;
        if (w->kind != KOVA_SLOCK_RW_READ) break;
        if (batch == SLOCK_WAKE_BATCH_CAP) {
            more = true;
            break;
        }
        ++batch;
    }
    if (exclusive_handoff) {
        atomic_store_explicit(st, batch, memory_order_release);
    } else {
        int32_t cur = atomic_load_explicit(st, memory_order_acquire);
        if (cur < 0) return false;
        while (!atomic_compare_exchange_weak_explicit(st, &cur, cur + batch,
                                                      memory_order_acq_rel,
                                                      memory_order_acquire)) {
            if (cur < 0) return false;
        }
    }
    slock_waiter_t* w = first;
    int32_t remaining = batch;
    while (w != NULL && remaining > 0) {
        slock_waiter_t* next = w->next;
        if (w->lock == lock && w->kind == KOVA_SLOCK_RW_READ) {
            slock_unlink_locked(shard, w);
            slock_wake_batch_push(wakes, slock_claim_waiter_locked(w, KOVA_WAITER_GRANTED));
            --remaining;
        }
        w = next;
    }
    return more;
}

int32_t kova_slock_try_acquire(void* lock, int32_t kind) {
    if (!lock) return -1;
    slock_shard_t* shard = slock_shard_for(lock);
    keel_lightlock_lock(&shard->gate);
    int32_t res = 0;
    if (slock_is_poisoned(lock)) {
        res = -1;
    } else if (!slock_has_waiter_locked(shard, lock)) {
        res = slock_try_cas_locked(lock, kind);
    }
    keel_lightlock_unlock(&shard->gate);
    if (res == 0 && keel_task_is_canceled()) return -1;
    return res;
}

static int32_t slock_enqueue_or_acquire(void* lock, int32_t kind, keel_wait_op_t* op,
                                        slock_waiter_t* w) {
    slock_shard_t* shard = slock_shard_for(lock);
    keel_lightlock_lock(&shard->gate);
    if (slock_is_poisoned(lock)) {
        keel_lightlock_unlock(&shard->gate);
        return -1;
    }
    if (!slock_has_waiter_locked(shard, lock)) {
        int32_t res = slock_try_cas_locked(lock, kind);
        if (res != 0) {
            keel_lightlock_unlock(&shard->gate);
            return res;
        }
    }
    w->lock = lock;
    w->op = op;
    w->kind = kind;
    atomic_init(&w->state, KOVA_WAITER_WAITING);
    w->prev = shard->tail;
    w->next = NULL;
    w->queued = true;
    if (shard->tail) shard->tail->next = w;
    else shard->head = w;
    shard->tail = w;
    keel_lightlock_unlock(&shard->gate);
    return 0;
}

/* Returns: 0 = canceled cleanly, 1 = grant beat cancel (caller owns lock!), -1 = poisoned/already canceled. */
static int32_t slock_cancel_waiter(void* lock, slock_waiter_t* w) {
    slock_shard_t* shard = slock_shard_for(lock);
    slock_wake_batch_t wakes;
    slock_wake_batch_init(&wakes);
    keel_lightlock_lock(&shard->gate);
    uint8_t st = atomic_load_explicit(&w->state, memory_order_acquire);
    int32_t ret = -1;
    bool more = false;
    int32_t kind = w->kind;
    if (st == KOVA_WAITER_WAITING) {
        atomic_store_explicit(&w->state, KOVA_WAITER_CANCELED, memory_order_release);
        slock_unlink_locked(shard, w);
        if (atomic_load_explicit(slock_state_ptr(lock), memory_order_acquire) == 0) {
            more = slock_grant_batch_locked(shard, lock, kind, false, &wakes);
        }
        ret = 0;
    } else if (st == KOVA_WAITER_GRANTED) {
        ret = 1;
    }
    keel_lightlock_unlock(&shard->gate);
    slock_wake_batch_flush(&wakes);
    while (more) {
        keel_lightlock_lock(&shard->gate);
        more = slock_grant_batch_locked(shard, lock, kind, false, &wakes);
        keel_lightlock_unlock(&shard->gate);
        slock_wake_batch_flush(&wakes);
    }
    return ret;
}

void kova_slock_release_and_grant(void* lock, int32_t kind) {
    if (!lock) return;
    slock_shard_t* shard = slock_shard_for(lock);
    slock_wake_batch_t wakes;
    slock_wake_batch_init(&wakes);
    keel_lightlock_lock(&shard->gate);
    bool more = false;
    if (kind == KOVA_SLOCK_RW_READ) {
        int32_t prev = atomic_fetch_sub_explicit(slock_state_ptr(lock), 1, memory_order_acq_rel);
        if (prev == 1) {
            more = slock_grant_batch_locked(shard, lock, KOVA_SLOCK_RW_READ, false, &wakes);
        }
    } else {
        more = slock_grant_batch_locked(shard, lock, kind, true, &wakes);
    }
    keel_lightlock_unlock(&shard->gate);
    slock_wake_batch_flush(&wakes);
    while (more) {
        keel_lightlock_lock(&shard->gate);
        more = slock_grant_batch_locked(shard, lock, kind, false, &wakes);
        keel_lightlock_unlock(&shard->gate);
        slock_wake_batch_flush(&wakes);
    }
}

size_t kova_sl_lock_waiter_count_for_test(void* lock) {
    if (!lock) return 0u;
    slock_shard_t* shard = slock_shard_for(lock);
    keel_lightlock_lock(&shard->gate);
    size_t count = 0u;
    for (const slock_waiter_t* w = shard->head; w != NULL; w = w->next) {
        if (w->lock == lock) ++count;
    }
    keel_lightlock_unlock(&shard->gate);
    return count;
}

int32_t kova_slock_acquire_sync(void* lock, int32_t kind) {
    if (!lock) return -1;
    int32_t fast = kova_slock_try_acquire(lock, kind);
    if (fast != 0) return fast;
    keel_wait_op_t op;
    if (!keel_wait_op_init(&op)) return -1;
    slock_waiter_t w = {0};
    int32_t st = slock_enqueue_or_acquire(lock, kind, &op, &w);
    if (st != 0) {
        keel_wait_op_destroy(&op);
        return st;
    }
    keel_wait_outcome_t outcome = keel_wait_op_park_resource(&op, 0, true, 3, lock);
    uint8_t wst = atomic_load_explicit(&w.state, memory_order_acquire);
    if (wst == KOVA_WAITER_WAITING && outcome == KEEL_WAIT_OK) {
        /* R2 P0 #1: slock_claim_waiter_locked() settles op while holding shard->gate
         * before writing the terminal state as its final touch to w. Re-read under
         * shard->gate so a successful handoff is never mistaken for cancellation. */
        slock_shard_t* shard = slock_shard_for(lock);
        slock_wake_batch_t wakes;
        slock_wake_batch_init(&wakes);
        bool more = false;
        keel_lightlock_lock(&shard->gate);
        wst = atomic_load_explicit(&w.state, memory_order_acquire);
        if (wst == KOVA_WAITER_WAITING) {
            atomic_store_explicit(&w.state, KOVA_WAITER_CANCELED, memory_order_release);
            slock_unlink_locked(shard, &w);
            if (atomic_load_explicit(slock_state_ptr(lock), memory_order_acquire) == 0) {
                more = slock_grant_batch_locked(shard, lock, kind, false, &wakes);
            }
            keel_lightlock_unlock(&shard->gate);
            slock_wake_batch_flush(&wakes);
            while (more) {
                keel_lightlock_lock(&shard->gate);
                more = slock_grant_batch_locked(shard, lock, kind, false, &wakes);
                keel_lightlock_unlock(&shard->gate);
                slock_wake_batch_flush(&wakes);
            }
            keel_wait_op_destroy(&op);
            return 0;
        }
        keel_lightlock_unlock(&shard->gate);
    }
    int32_t res = -1;
    if (wst == KOVA_WAITER_WAITING) {
        int32_t cr = slock_cancel_waiter(lock, &w);
        if (cr == 1) {
            kova_slock_release_and_grant(lock, kind);
        }
        res = 0; /* canceled */
    } else if (wst == KOVA_WAITER_GRANTED) {
        if (outcome != KEEL_WAIT_OK || slock_is_poisoned(lock)) {
            kova_slock_release_and_grant(lock, kind);
            res = slock_is_poisoned(lock) ? -1 : 0;
        } else {
            res = 1;
        }
    } else {
        res = -1;
    }
    keel_wait_op_destroy(&op);
    return res;
}

typedef struct {
    keel_coro_frame_hdr_t hdr;
    keel_task_ctx_t* owner;
    void* lock;
    bool* bool_out;
    slock_waiter_t waiter;
    int32_t kind;
    bool armed;
    bool deferred_enroll;
} sl_lock_wait_frame_t;

static void sl_lock_wait_cancel_hook(void* arg) {
    sl_lock_wait_frame_t* f = (sl_lock_wait_frame_t*)arg;
    if (!f || !f->armed) return;
    f->armed = false;
    int32_t cr = slock_cancel_waiter(f->lock, &f->waiter);
    if (cr == 1) {
        kova_slock_release_and_grant(f->lock, f->kind);
    }
}

static int32_t sl_lock_wait_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sl_lock_wait_frame_t* f = (sl_lock_wait_frame_t*)h;
    if (f->deferred_enroll) {
        /* P1 #4: Standalone keel_sl_block_on_frame attaches ctx->sync_wait
         * after _init; enroll now that the live sync waker is installed. */
        f->deferred_enroll = false;
        if (sl_effective_canceled(ctx)) {
            if (f->bool_out) *f->bool_out = false;
            goto done;
        }
        int32_t fast = kova_slock_try_acquire(f->lock, f->kind);
        if (fast != 0) {
            if (fast == 1) {
                bool ok = kova_slock_push_cleanup(f->lock, f->kind);
                if (!ok) kova_slock_release_and_grant(f->lock, f->kind);
                if (f->bool_out) *f->bool_out = ok;
            } else {
                slock_maybe_trap_poison(f->lock);
                if (f->bool_out) *f->bool_out = false;
            }
            goto done;
        }
        kova_sl_ctx_wait_reset(ctx);
        int32_t st = slock_enqueue_or_acquire(f->lock, f->kind, &ctx->wait_op, &f->waiter);
        if (st != 0) {
            if (st == 1) {
                bool ok = kova_slock_push_cleanup(f->lock, f->kind);
                if (!ok) kova_slock_release_and_grant(f->lock, f->kind);
                if (f->bool_out) *f->bool_out = ok;
            } else {
                slock_maybe_trap_poison(f->lock);
                if (f->bool_out) *f->bool_out = false;
            }
            goto done;
        }
        f->armed = true;
    }
    if (!f->armed) {
        keel_sl_park_clear(ctx);
        if (f->bool_out) *f->bool_out = false;
        goto done;
    }
    uint8_t wst = atomic_load_explicit(&f->waiter.state, memory_order_acquire);
    if (wst == KOVA_WAITER_WAITING) {
        if (sl_effective_canceled(ctx)) {
            f->armed = false;
            keel_sl_park_clear(ctx);
            int32_t cr = slock_cancel_waiter(f->lock, &f->waiter);
            if (cr == 1) kova_slock_release_and_grant(f->lock, f->kind);
            if (f->bool_out) *f->bool_out = false;
            goto done;
        }
        h->state = 1;
        h->async_hdr.suspend_point = 1;
        return keel_sl_park_commit(ctx, KEEL_SL_PARK_WAIT_OP, 0, sl_lock_wait_cancel_hook, f);
    }
    f->armed = false;
    keel_sl_park_clear(ctx);
    if (wst == KOVA_WAITER_GRANTED) {
        if (slock_is_poisoned(f->lock)) {
            kova_slock_release_and_grant(f->lock, f->kind);
            slock_maybe_trap_poison(f->lock);
            if (f->bool_out) *f->bool_out = false;
            goto done;
        }
        if (sl_effective_canceled(ctx)) {
            kova_slock_release_and_grant(f->lock, f->kind);
            if (f->bool_out) *f->bool_out = false;
            goto done;
        }
        bool ok = kova_slock_push_cleanup(f->lock, f->kind);
        if (!ok) kova_slock_release_and_grant(f->lock, f->kind);
        if (f->bool_out) *f->bool_out = ok;
    } else {
        if (wst == KOVA_WAITER_POISONED) slock_maybe_trap_poison(f->lock);
        if (f->bool_out) *f->bool_out = false;
    }
done:
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sl_lock_wait_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sl_lock_wait_frame_t* f = (sl_lock_wait_frame_t*)h;
    keel_task_ctx_t* owner = f->owner ? f->owner : ctx;
    if (owner && owner->park_cancel_arg == f) keel_sl_park_clear(owner);
    if (ctx && ctx != owner && ctx->park_cancel_arg == f) keel_sl_park_clear(ctx);
    sl_lock_wait_cancel_hook(f);
    keel_task_frame_free(ctx ? ctx : owner, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* sl_shared_lock_init_impl(keel_task_ctx_t* ctx, void* lock,
                                                       int32_t kind, bool* out,
                                                       const char* name) {
    if (!lock) {
        if (out) *out = false;
        return NULL;
    }
    int32_t fast = kova_slock_try_acquire(lock, kind);
    if (fast == 1) {
        bool ok = kova_slock_push_cleanup(lock, kind);
        if (!ok) kova_slock_release_and_grant(lock, kind);
        if (out) *out = ok;
        return NULL;
    }
    if (fast < 0) {
        slock_maybe_trap_poison(lock);
        if (out) *out = false;
        return NULL;
    }
    uint32_t flags = 0;
    sl_lock_wait_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    if (!f) {
        if (out) *out = false;
        return NULL;
    }
    memset(f, 0, sizeof(*f));
    f->owner = ctx;
    f->lock = lock;
    f->bool_out = out;
    f->kind = kind;
    if (!ctx->sched_task_view) {
        /* P1 #4 / R2 P0 #3: Defer registration for ALL non-scheduled contexts so
         * standalone and nested block_on_frame drivers always enroll with their
         * own live sync_wait waker on first resume rather than an outer driver's. */
        f->deferred_enroll = true;
        f->armed = false;
        keel_coro_frame_link(ctx, &f->hdr, sl_lock_wait_resume, sl_lock_wait_destroy,
                             name, sizeof(*f), flags);
        return &f->hdr;
    }
    kova_sl_ctx_wait_reset(ctx);
    int32_t st = slock_enqueue_or_acquire(lock, kind, &ctx->wait_op, &f->waiter);
    if (st != 0) {
        keel_task_frame_free(ctx, f, sizeof(*f), flags);
        if (st == 1) {
            bool ok = kova_slock_push_cleanup(lock, kind);
            if (!ok) kova_slock_release_and_grant(lock, kind);
            if (out) *out = ok;
        } else {
            slock_maybe_trap_poison(lock);
            if (out) *out = false;
        }
        return NULL;
    }
    f->armed = true;
    keel_coro_frame_link(ctx, &f->hdr, sl_lock_wait_resume, sl_lock_wait_destroy,
                         name, sizeof(*f), flags);
    return &f->hdr;
}

typedef enum {
    SL_POLL_MUTEX = 0,
    SL_POLL_RWLOCK_READ = 1,
    SL_POLL_RWLOCK_WRITE = 2,
    SL_POLL_VTHREAD_JOIN = 3,
    SL_POLL_VTHREAD_JOIN_CLEANUP = 4,
} sl_poll_kind_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    void* lock;
    int64_t manager;
    int64_t deadline_ns;
    bool* bool_out;
    int32_t* i32_out;
    int64_t* i64_out;
    uint32_t kind;
} sl_poll_yield_frame_t;

static int32_t sl_poll_yield_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sl_poll_yield_frame_t* f = (sl_poll_yield_frame_t*)h;
    if (f->kind == SL_POLL_VTHREAD_JOIN) {
        if (kova_vthread_poll_idle(f->manager) != 0) {
            if (f->i32_out) *f->i32_out = 1;
            goto done;
        }
        if (f->deadline_ns > 0 && keel_monotonic_now_ns() >= (uint64_t)f->deadline_ns) {
            if (f->i32_out) *f->i32_out = 0;
            goto done;
        }
        h->state = 1;
        h->async_hdr.suspend_point = 1;
        return keel_sl_park_commit(ctx, KEEL_SL_PARK_YIELD, 0, NULL, NULL);
    }
    if (f->kind == SL_POLL_VTHREAD_JOIN_CLEANUP) {
        if (h->state != 0) {
            int64_t st = kova_vthread_poll_cleanup(f->manager, f->deadline_ns, 0);
            if (st != -4) {
                if (f->i64_out) *f->i64_out = st;
                goto done;
            }
        }
        h->state = 1;
        h->async_hdr.suspend_point = 1;
        return keel_sl_park_commit(ctx, KEEL_SL_PARK_YIELD, 0, NULL, NULL);
    }
    int32_t st = 0;
    if (f->kind == SL_POLL_MUTEX) st = kova_sl_mutex_try_step(f->lock);
    else if (f->kind == SL_POLL_RWLOCK_READ) st = kova_sl_rwlock_try_read_step(f->lock);
    else st = kova_sl_rwlock_try_write_step(f->lock);
    if (st == 0) {
        h->state = 1;
        h->async_hdr.suspend_point = 1;
        return keel_sl_park_commit(ctx, KEEL_SL_PARK_YIELD, 0, NULL, NULL);
    }
    if (f->bool_out) *f->bool_out = (st > 0);
done:
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sl_poll_yield_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

keel_coro_frame_hdr_t* keel_sl_mutex_lock_init(keel_task_ctx_t* ctx, void* lock, bool* out) {
    return sl_shared_lock_init_impl(ctx, lock, KOVA_SLOCK_MUTEX, out, "keel.sl.mutex_lock");
}

keel_coro_frame_hdr_t* keel_sl_rwlock_read_lock_init(keel_task_ctx_t* ctx, void* lock, bool* out) {
    return sl_shared_lock_init_impl(ctx, lock, KOVA_SLOCK_RW_READ, out, "keel.sl.rwlock_read_lock");
}

keel_coro_frame_hdr_t* keel_sl_rwlock_write_lock_init(keel_task_ctx_t* ctx, void* lock, bool* out) {
    return sl_shared_lock_init_impl(ctx, lock, KOVA_SLOCK_RW_WRITE, out, "keel.sl.rwlock_write_lock");
}

keel_coro_frame_hdr_t* keel_sl_vthread_join_init(keel_task_ctx_t* ctx, int64_t manager,
                                                 int64_t deadline_ns, int32_t* out) {
    if (kova_vthread_poll_idle(manager) != 0) {
        if (out) *out = 1;
        return NULL;
    }
    uint32_t flags = 0;
    sl_poll_yield_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    if (!f) { if (out) *out = 0; return NULL; }
    memset(f, 0, sizeof(*f));
    f->manager = manager;
    f->deadline_ns = deadline_ns;
    f->i32_out = out;
    f->kind = SL_POLL_VTHREAD_JOIN;
    keel_coro_frame_link(ctx, &f->hdr, sl_poll_yield_resume, sl_poll_yield_destroy,
                         "keel.sl.vthread_join", sizeof(*f), flags);
    return &f->hdr;
}

keel_coro_frame_hdr_t* keel_sl_vthread_join_cleanup_init(keel_task_ctx_t* ctx, int64_t manager,
                                                         int64_t deadline_ns, int64_t* out) {
    int64_t st = kova_vthread_poll_cleanup(manager, deadline_ns, 1);
    if (st != -4) {
        if (out) *out = st;
        return NULL;
    }
    uint32_t flags = 0;
    sl_poll_yield_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    if (!f) { if (out) *out = -2; return NULL; }
    memset(f, 0, sizeof(*f));
    f->manager = manager;
    f->deadline_ns = deadline_ns;
    f->i64_out = out;
    f->kind = SL_POLL_VTHREAD_JOIN_CLEANUP;
    keel_coro_frame_link(ctx, &f->hdr, sl_poll_yield_resume, sl_poll_yield_destroy,
                         "keel.sl.vthread_join_cleanup", sizeof(*f), flags);
    return &f->hdr;
}

/* ============================================================
 * 9. Non-Blocking TCP / Net / HTTP Step State Machines
 * ============================================================ */

typedef enum {
    SL_IO_TCP_CONNECT_LOOPBACK = 0,
    SL_IO_TCP_ACCEPT = 1,
    SL_IO_TCP_SEND = 2,
    SL_IO_TCP_RECV = 3,
    SL_IO_TCP_RECV_STR = 4,
    SL_IO_NET_RECV_BUF = 5,
    SL_IO_HTTP_SEND_PARTS = 6,
    SL_IO_HTTP_WAIT_READABLE = 7,
    SL_IO_HTTP_SCAN_BEGIN = 8,
    SL_IO_HTTP_SCAN_NEXT = 9,
    SL_IO_HTTP_SHUTDOWN_ACCEPT = 10,
    SL_IO_UDP_RECV = 11,
} sl_io_op_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    sl_io_binding_t* binding;
    void* wait_handle;
    int64_t fd;
    int64_t handle;
    const void* buf_a;
    int64_t len_a;
    const void* buf_b;
    int64_t len_b;
    int64_t progress;
    uint64_t send_deadline;
    void* out_ptr;
    void* extra_ptr;
    int32_t flag_a;
    uint32_t op;
    uint8_t tcp_pending;
    uint8_t string_phase;
    bool owns_string;
} sl_io_step_frame_t;

/* SL_IO_TCP_CONNECT_LOOPBACK exclusively owns f->fd until delivered or closed.
 * All other sl_io_op_t frames borrow caller-owned sockets and must never close f->fd. */
static void sl_io_step_close_owned_fd(sl_io_step_frame_t* f) {
    if (!f || f->op != SL_IO_TCP_CONNECT_LOOPBACK || f->fd < 0) return;
    int64_t fd = f->fd;
    f->fd = -1;
    keel_tcp_close(fd);
}

static void sl_tcp_connect_finish_or_close(int64_t fd, int32_t ready_status, int64_t* out) {
    int64_t res = -1;
    if (fd >= 0) {
        if (ready_status == SL_IO_OK) {
            /* kova_tcp_step_connect_finish already closes fd on failure. */
            res = kova_tcp_step_connect_finish(fd);
        } else {
            keel_tcp_close(fd);
        }
    }
    if (out) {
        *out = res;
    } else if (res >= 0) {
        keel_tcp_close(res);
    }
}

static void sl_io_step_cancel_hook(void* arg) {
    sl_io_step_frame_t* f = (sl_io_step_frame_t*)arg;
    if (!f) return;
    if (f->wait_handle) {
        void* h = f->wait_handle;
        f->wait_handle = NULL;
        keel_reactor_wait_fd_release(h);
    }
    if (f->owns_string) {
        free((void*)f->buf_a);
        f->owns_string = false;
    }
    sl_io_step_close_owned_fd(f);
}

static int32_t sl_io_register_fd(sl_io_step_frame_t* f, keel_task_ctx_t* ctx, int64_t fd,
                             uint32_t events, void* cancel, uint64_t deadline, int32_t* imm_status) {
    void* reactor = sl_default_reactor();
    void* handle = NULL;
    if (!cancel) cancel = keel_cancel_current();
    f->binding = sl_io_begin(ctx, KOVA_COMPLETION_FD, cancel && ((keel_cancel_state_t*)cancel)->shielded);
    int32_t st = !f->binding ? KEEL_IO_OTHER : keel_reactor_wait_fd_async(reactor, fd, events, cancel,
                                            deadline, reactor_notify_cb, f->binding, &handle);
    if (!handle) {
        sl_io_retire(&f->binding);
        *imm_status = st;
        return 0; /* immediate result */
    }
    f->wait_handle = handle;
    f->hdr.state = 1;
    f->hdr.async_hdr.suspend_point = 1;
    return KEEL_POLL_PENDING;
}

static int32_t sl_io_park_fd(sl_io_step_frame_t* f, keel_task_ctx_t* ctx, int64_t fd,
                             uint32_t events, void* cancel, uint64_t deadline, int32_t* imm_status) {
    if (sl_io_register_fd(f, ctx, fd, events, cancel, deadline, imm_status) != KEEL_POLL_PENDING)
        return 0;
    return sl_io_commit(f->binding, ctx, KEEL_SL_PARK_REACTOR, sl_io_step_cancel_hook, f);
}

enum { TCP_DONE, TCP_BLOCKED, TCP_YIELD };
enum { TCP_PEEK, TCP_SIZE, TCP_READ };

typedef struct {
    uint64_t start;
    unsigned calls;
    int64_t bytes;
} sl_tcp_budget_t;

static void sl_tcp_error(sl_io_step_frame_t* f) {
    if (f->owns_string) {
        free((void*)f->buf_a);
        f->owns_string = false;
    }
    if (!f->out_ptr) return;
    if (f->op == SL_IO_TCP_RECV_STR) *(const char**)f->out_ptr = "";
    else *(int64_t*)f->out_ptr = f->progress > 0 ? f->progress : -1;
}

/* Initialization and resumption share the same limits. An immediately
 * ready FD registration does not reset the current turn's budget. */
static int sl_tcp_turn(sl_io_step_frame_t* f, keel_task_ctx_t* ctx, sl_tcp_budget_t* budget) {
    bool send = f->op == SL_IO_TCP_SEND;
    bool string = f->op == SL_IO_TCP_RECV_STR;
    for (;;) {
        if (sl_effective_canceled(ctx)) break;
        if (budget->calls >= KOVA_TCP_TURN_CALLS || budget->bytes >= KOVA_TCP_TURN_BYTES ||
            (budget->calls && keel_monotonic_now_ns() - budget->start >= KOVA_TCP_TURN_NS))
            return TCP_YIELD;
        int64_t request = f->len_a - f->progress;
        if (request > KOVA_TCP_TURN_BYTES - budget->bytes) request = KOVA_TCP_TURN_BYTES - budget->bytes;
        int64_t n;
        ++budget->calls;
        if (send) {
            n = kova_tcp_step_send(f->fd, (const uint8_t*)f->buf_a + f->progress, (int32_t)request);
        } else if (string && f->string_phase == TCP_PEEK) {
            char first;
            n = kova_tcp_step_recv(f->fd, &first, 1, true);
            if (n > 0) {
                f->string_phase = TCP_SIZE;
                continue;
            }
        } else if (string && f->string_phase == TCP_SIZE) {
            size_t available = kova_pal_socket_readable(f->fd);
            if (available < (size_t)request) request = (int64_t)available;
            f->len_a = request;
            f->string_phase = TCP_READ;
            continue;
        } else {
            if (string && !f->buf_a) {
                f->buf_a = keel_rt_alloc_cstr((size_t)request);
                if (!f->buf_a) break;
                f->owns_string = !keel_mem_has_scoped_arena();
            }
            n = kova_tcp_step_recv(f->fd, (void*)f->buf_a, (int32_t)request, f->flag_a != 0);
        }
        if (n == -2) continue;
        if (n == -3) return TCP_BLOCKED;
        if (n < 0 || (!n && (send || string))) break;
        if (send) {
            f->progress += n;
            budget->bytes += n;
            if (f->progress < f->len_a) continue;
            n = f->progress;
        }
        if (string) {
            ((char*)f->buf_a)[n] = 0;
            if (f->out_ptr) {
                *(const char**)f->out_ptr = f->buf_a;
                f->owns_string = false;
            } else {
                sl_tcp_error(f);
            }
        } else {
            if (f->op == SL_IO_NET_RECV_BUF) keel_bytes_commit(f->handle, n);
            if (f->out_ptr) *(int64_t*)f->out_ptr = n;
        }
        return TCP_DONE;
    }
    sl_tcp_error(f);
    return TCP_DONE;
}

static int32_t sl_io_step_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sl_io_step_frame_t* f = (sl_io_step_frame_t*)h;
    int32_t ready_status = SL_IO_OK;
    if (f->wait_handle) {
        if (!f->binding->shielded && sl_effective_canceled(ctx)) {
            ready_status = KEEL_IO_CANCELED;
        } else if (!keel_reactor_wait_fd_poll(f->wait_handle, &ready_status)) {
            return sl_io_commit(f->binding, ctx, KEEL_SL_PARK_REACTOR, sl_io_step_cancel_hook, f);
        }
        keel_sl_park_clear(ctx);
        void* wh = f->wait_handle;
        f->wait_handle = NULL;
        keel_reactor_wait_fd_release(wh);
        sl_io_retire(&f->binding);
    }

    for (;;) {
        switch (f->op) {
        case SL_IO_TCP_CONNECT_LOOPBACK: {
            int64_t fd = f->fd;
            f->fd = -1;
            sl_tcp_connect_finish_or_close(fd, ready_status, (int64_t*)f->out_ptr);
            goto complete;
        }
        case SL_IO_TCP_ACCEPT: {
            if (ready_status != SL_IO_OK) {
                if (f->out_ptr) *(int64_t*)f->out_ptr = -1;
                goto complete;
            }
            int64_t acc = kova_tcp_step_accept(f->fd);
            if (acc == -2) continue;
            if (acc == -3) {
                int32_t imm = 0;
                if (sl_io_park_fd(f, ctx, f->fd, SL_IO_READ, NULL, 0, &imm) == KEEL_POLL_PENDING)
                    return KEEL_POLL_PENDING;
                ready_status = imm;
                continue;
            }
            if (f->out_ptr) *(int64_t*)f->out_ptr = acc;
            goto complete;
        }
        case SL_IO_TCP_SEND:
        case SL_IO_TCP_RECV:
        case SL_IO_NET_RECV_BUF:
        case SL_IO_TCP_RECV_STR: {
            sl_tcp_budget_t budget = {.start = keel_monotonic_now_ns()};
            int pending = f->tcp_pending;
            f->tcp_pending = 0;
            for (;;) {
                if (ready_status != SL_IO_OK || sl_effective_canceled(ctx)) {
                    sl_tcp_error(f);
                    goto complete;
                }
                int result = pending ? pending : sl_tcp_turn(f, ctx, &budget);
                pending = 0;
                if (result == TCP_DONE) goto complete;
                if (result == TCP_YIELD) {
                    ctx->park_kind = KEEL_SL_PARK_YIELD;
                    ctx->park_deadline_ns = 0;
                    kova_sl_note_suspend();
                    return KEEL_POLL_PENDING;
                }
                uint32_t events = f->op == SL_IO_TCP_SEND ? SL_IO_WRITE : SL_IO_READ;
                if (sl_io_park_fd(f, ctx, f->fd, events, NULL, 0, &ready_status) == KEEL_POLL_PENDING)
                    return KEEL_POLL_PENDING;
            }
        }
        case SL_IO_UDP_RECV: {
            if (ready_status != SL_IO_OK) {
                if (f->out_ptr) *(int64_t*)f->out_ptr = -1;
                goto complete;
            }
            int64_t lim = f->len_a > 2147483647 ? 2147483647 : f->len_a;
            int64_t n = kova_udp_step_recv(f->fd, (void*)f->buf_a, (int32_t)lim);
            if (n == -2) continue;
            if (n == -3) {
                int32_t imm = 0;
                if (sl_io_park_fd(f, ctx, f->fd, SL_IO_READ, NULL, 0, &imm) == KEEL_POLL_PENDING)
                    return KEEL_POLL_PENDING;
                ready_status = imm;
                continue;
            }
            if (f->out_ptr) *(int64_t*)f->out_ptr = n;
            goto complete;
        }
        case SL_IO_HTTP_SEND_PARTS: {
            if (ready_status != SL_IO_OK) {
                extern void keel_http_wire_scan_fail(int64_t handle, int32_t error);
                int32_t err = (ready_status == 9) ? -4 : (ready_status == 4 ? -10 : -5);
                keel_http_wire_scan_fail(f->handle, err);
                if (f->out_ptr) *(int64_t*)f->out_ptr = (int64_t)err;
                goto complete;
            }
            int64_t wfd = -1;
            uint32_t wev = 0;
            uint64_t wdl = 0;
            int64_t r = kova_http_step_send_parts(f->handle, f->buf_a, f->len_a, f->buf_b, f->len_b,
                                                  &f->progress, f->send_deadline, &wfd, &wev, &wdl);
            f->send_deadline = wdl;
            if (r == -2) {
                int32_t imm = 0;
                if (sl_io_park_fd(f, ctx, wfd, wev, NULL, wdl, &imm) == KEEL_POLL_PENDING)
                    return KEEL_POLL_PENDING;
                ready_status = imm;
                continue;
            }
            if (f->out_ptr) *(int64_t*)f->out_ptr = r;
            goto complete;
        }
        case SL_IO_HTTP_WAIT_READABLE: {
            int32_t res = kova_http_step_wait_readable_finish(f->handle, ready_status);
            if (f->out_ptr) *(int32_t*)f->out_ptr = res;
            goto complete;
        }
        case SL_IO_HTTP_SCAN_BEGIN:
        case SL_IO_HTTP_SCAN_NEXT: {
            extern void* kova_http_step_wire_cancel(int64_t handle);
            extern bool kova_http_step_wire_stopping(int64_t handle);
            extern void keel_http_wire_scan_fail(int64_t handle, int32_t error);
            if (ready_status != SL_IO_OK) {
                if (f->op == SL_IO_HTTP_SCAN_BEGIN && kova_http_step_wire_stopping(f->handle)) {
                    if (f->out_ptr) *(int64_t*)f->out_ptr = 0;
                    goto complete;
                }
                int32_t err = (ready_status == 9) ? -4 : (ready_status == 4 ? -10 : -5);
                keel_http_wire_scan_fail(f->handle, err);
                if (f->out_ptr) *(int64_t*)f->out_ptr = (int64_t)err;
                goto complete;
            }
            int64_t wfd = -1;
            uint32_t wev = 0;
            uint64_t wdl = 0;
            int64_t r = (f->op == SL_IO_HTTP_SCAN_BEGIN)
                ? kova_http_step_scan_begin(f->handle, (f->flag_a & 1) | 2, f->len_a, &wfd, &wev, &wdl)
                : kova_http_step_scan_next(f->handle, f->flag_a, f->len_a, &wfd, &wev, &wdl);
            if (r == -8 || r == -9) {
                int32_t imm = 0;
                void* cancel = (f->op == SL_IO_HTTP_SCAN_BEGIN) ? kova_http_step_wire_cancel(f->handle) : NULL;
                if (sl_io_park_fd(f, ctx, wfd, wev, cancel, wdl, &imm) == KEEL_POLL_PENDING)
                    return KEEL_POLL_PENDING;
                ready_status = imm;
                continue;
            }
            if (f->out_ptr) *(int64_t*)f->out_ptr = r;
            goto complete;
        }
        case SL_IO_HTTP_SHUTDOWN_ACCEPT: {
            void* stop_cancel = NULL;
            int64_t peer = kova_http_step_shutdown_accept_try(f->extra_ptr, f->fd, ready_status, &stop_cancel);
            if (peer == -2) {
                int32_t imm = 0;
                if (sl_io_park_fd(f, ctx, f->fd, SL_IO_READ, stop_cancel, 0, &imm) == KEEL_POLL_PENDING)
                    return KEEL_POLL_PENDING;
                ready_status = imm;
                continue;
            }
            if (f->out_ptr) *(int64_t*)f->out_ptr = peer;
            goto complete;
        }
        }
    }
complete:
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sl_io_step_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sl_io_step_frame_t* f = (sl_io_step_frame_t*)h;
    if (ctx && ctx->park_cancel_arg == f) keel_sl_park_clear(ctx);
    sl_io_step_cancel_hook(f);
    sl_io_retire(&f->binding);
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static sl_io_step_frame_t* io_frame_new(keel_task_ctx_t* ctx, uint32_t op, const char* name) {
    uint32_t flags = 0;
    sl_io_step_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    if (!f) return NULL;
    memset(f, 0, sizeof(*f));
    f->fd = -1;
    f->op = op;
    keel_coro_frame_link(ctx, &f->hdr, sl_io_step_resume, sl_io_step_destroy, name, sizeof(*f), flags);
    return f;
}

keel_coro_frame_hdr_t* keel_sl_tcp_connect_loopback_init(keel_task_ctx_t* ctx, int64_t port, int64_t* out) {
    int64_t fd = -1;
    int32_t st = kova_tcp_step_connect_begin(port, &fd);
    if (st == 0) {
        if (out) {
            *out = fd;
        } else if (fd >= 0) {
            keel_tcp_close(fd);
        }
        return NULL;
    }
    if (st != -3) {
        if (out) *out = -1;
        return NULL;
    }
    sl_io_step_frame_t* f = io_frame_new(ctx, SL_IO_TCP_CONNECT_LOOPBACK, "keel.sl.tcp_connect");
    if (!f) {
        if (fd >= 0) keel_tcp_close(fd);
        if (out) *out = -1;
        return NULL;
    }
    f->fd = fd;
    f->out_ptr = out;
    int32_t imm = 0;
    if (sl_io_register_fd(f, ctx, fd, SL_IO_WRITE, NULL, 0, &imm) != KEEL_POLL_PENDING) {
        f->fd = -1;
        keel_async_frame_hdr_t* p = f->hdr.async_hdr.parent;
        if (ctx) {
            ctx->active_frame = frame_parent(&f->hdr);
            ctx->frame_head = p;
        }
        keel_task_frame_free(ctx, f, sizeof(*f), f->hdr.flags);
        sl_tcp_connect_finish_or_close(fd, imm, out);
        return NULL;
    }
    return &f->hdr;
}

keel_coro_frame_hdr_t* keel_sl_tcp_accept_init(keel_task_ctx_t* ctx, int64_t fd, int64_t* out) {
    if (fd < 0) { if (out) *out = -1; return NULL; }
    for (;;) {
        int64_t acc = kova_tcp_step_accept(fd);
        if (acc == -2) continue;
        if (acc != -3) { if (out) *out = acc; return NULL; }
        break;
    }
    sl_io_step_frame_t* f = io_frame_new(ctx, SL_IO_TCP_ACCEPT, "keel.sl.tcp_accept");
    if (!f) { if (out) *out = -1; return NULL; }
    f->fd = fd;
    f->out_ptr = out;
    return &f->hdr;
}

static keel_coro_frame_hdr_t* sl_tcp_start(keel_task_ctx_t* ctx, sl_io_step_frame_t initial,
                                             const char* name) {
    sl_tcp_budget_t budget = {.start = keel_monotonic_now_ns()};
    int result = sl_tcp_turn(&initial, ctx, &budget);
    if (result == TCP_DONE) return NULL;
    uint32_t flags = 0;
    sl_io_step_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    if (!f) {
        sl_tcp_error(&initial);
        return NULL;
    }
    *f = initial;
    f->tcp_pending = (uint8_t)result;
    keel_coro_frame_link(ctx, &f->hdr, sl_io_step_resume, sl_io_step_destroy, name, sizeof(*f), flags);
    return &f->hdr;
}

keel_coro_frame_hdr_t* keel_sl_tcp_send_bytes_init(keel_task_ctx_t* ctx, int64_t fd, const void* data,
                                                   int64_t length, int64_t* out) {
    if (fd < 0 || length < 0 || (!data && length > 0)) { if (out) *out = -1; return NULL; }
    if (!length) { if (out) *out = 0; return NULL; }
    return sl_tcp_start(ctx, (sl_io_step_frame_t){.op = SL_IO_TCP_SEND, .fd = fd,
        .buf_a = data, .len_a = length, .out_ptr = out}, "keel.sl.tcp_send");
}

keel_coro_frame_hdr_t* keel_sl_tcp_send_str_init(keel_task_ctx_t* ctx, int64_t fd, const char* text,
                                                 int64_t* out) {
    if (!text) { if (out) *out = -1; return NULL; }
    return keel_sl_tcp_send_bytes_init(ctx, fd, text, (int64_t)strlen(text), out);
}

keel_coro_frame_hdr_t* keel_sl_tcp_recv_bytes_init(keel_task_ctx_t* ctx, int64_t fd, void* data,
                                                   int64_t length, int32_t peek, int64_t* out) {
    if (fd < 0 || length < 0 || (!data && length > 0)) { if (out) *out = -1; return NULL; }
    if (length == 0) { if (out) *out = 0; return NULL; }
    return sl_tcp_start(ctx, (sl_io_step_frame_t){.op = SL_IO_TCP_RECV, .fd = fd,
        .buf_a = data, .len_a = length, .flag_a = peek, .out_ptr = out}, "keel.sl.tcp_recv");
}

keel_coro_frame_hdr_t* keel_sl_tcp_recv_str_init(keel_task_ctx_t* ctx, int64_t fd, int64_t max_bytes,
                                                 const char** out) {
    if (fd < 0 || max_bytes <= 0) { if (out) *out = ""; return NULL; }
    return sl_tcp_start(ctx, (sl_io_step_frame_t){.op = SL_IO_TCP_RECV_STR, .fd = fd,
        .len_a = max_bytes, .out_ptr = out}, "keel.sl.tcp_recv_str");
}

keel_coro_frame_hdr_t* keel_sl_udp_recv_bytes_init(keel_task_ctx_t* ctx, int64_t fd, void* data,
                                                   int64_t length, int64_t* out) {
    if (fd < 0 || length < 0 || (!data && length > 0)) { if (out) *out = -1; return NULL; }
    int64_t lim = length > 2147483647 ? 2147483647 : length;
    for (;;) {
        int64_t n = kova_udp_step_recv(fd, data, (int32_t)lim);
        if (n == -2) continue;
        if (n != -3) { if (out) *out = n; return NULL; }
        break;
    }
    sl_io_step_frame_t* f = io_frame_new(ctx, SL_IO_UDP_RECV, "keel.sl.udp_recv");
    if (!f) { if (out) *out = -1; return NULL; }
    f->fd = fd;
    f->buf_a = data;
    f->len_a = length;
    f->out_ptr = out;
    return &f->hdr;
}

keel_coro_frame_hdr_t* keel_sl_net_send_buffer_init(keel_task_ctx_t* ctx, int64_t fd, int64_t buffer,
                                                    int64_t* out) {
    if (fd < 0 || buffer == 0) { if (out) *out = -1; return NULL; }
    int64_t len = keel_bytes_len(buffer);
    if (len <= 0) { if (out) *out = 0; return NULL; }
    return keel_sl_tcp_send_bytes_init(ctx, fd, keel_bytes_data(buffer), len, out);
}

keel_coro_frame_hdr_t* keel_sl_net_recv_buffer_init(keel_task_ctx_t* ctx, int64_t fd, int64_t buffer,
                                                    int64_t* out) {
    if (fd < 0 || buffer == 0) { if (out) *out = -1; return NULL; }
    void* dst = keel_bytes_data(buffer);
    int64_t cap = keel_bytes_capacity(buffer);
    if (cap <= 0) { if (out) *out = 0; return NULL; }
    return sl_tcp_start(ctx, (sl_io_step_frame_t){.op = SL_IO_NET_RECV_BUF, .fd = fd,
        .handle = buffer, .buf_a = dst, .len_a = cap, .out_ptr = out}, "keel.sl.net_recv_buf");
}

keel_coro_frame_hdr_t* keel_sl_http_wire_send_parts_init(keel_task_ctx_t* ctx, int64_t handle,
                                                         const void* head, int64_t head_size,
                                                         const void* body, int64_t body_size,
                                                         int64_t* out) {
    int64_t sent = 0, wfd = -1;
    uint32_t wev = 0;
    uint64_t wdl = 0;
    int64_t r = kova_http_step_send_parts(handle, head, head_size, body, body_size, &sent, 0, &wfd, &wev, &wdl);
    if (r != -2) { if (out) *out = r; return NULL; }
    sl_io_step_frame_t* f = io_frame_new(ctx, SL_IO_HTTP_SEND_PARTS, "keel.sl.http_send");
    if (!f) { if (out) *out = -5; return NULL; }
    f->handle = handle;
    f->buf_a = head;
    f->len_a = head_size;
    f->buf_b = body;
    f->len_b = body_size;
    f->progress = sent;
    f->send_deadline = wdl;
    f->out_ptr = out;
    return &f->hdr;
}

keel_coro_frame_hdr_t* keel_sl_http_wire_wait_readable_init(keel_task_ctx_t* ctx, int64_t handle,
                                                            int32_t* out) {
    int64_t wfd = -1;
    uint64_t wdl = 0;
    int32_t r = kova_http_step_wait_readable(handle, &wfd, &wdl);
    if (r != -8) { if (out) *out = r; return NULL; }
    sl_io_step_frame_t* f = io_frame_new(ctx, SL_IO_HTTP_WAIT_READABLE, "keel.sl.http_wait_readable");
    if (!f) { if (out) *out = -5; return NULL; }
    f->handle = handle;
    f->fd = wfd;
    f->out_ptr = out;
    int32_t imm = 0;
    if (sl_io_register_fd(f, ctx, wfd, SL_IO_READ, NULL, wdl, &imm) != KEEL_POLL_PENDING) {
        int32_t res = kova_http_step_wait_readable_finish(handle, imm);
        keel_async_frame_hdr_t* p = f->hdr.async_hdr.parent;
        ctx->active_frame = frame_parent(&f->hdr);
        ctx->frame_head = p;
        keel_task_frame_free(ctx, f, sizeof(*f), f->hdr.flags);
        if (out) *out = res;
        return NULL;
    }
    return &f->hdr;
}

keel_coro_frame_hdr_t* keel_sl_http_wire_scan_begin_init(keel_task_ctx_t* ctx, int64_t handle,
                                                         int32_t track_progress, int64_t limit,
                                                         int64_t* out) {
    int64_t wfd = -1;
    uint32_t wev = 0;
    uint64_t wdl = 0;
    int64_t r = kova_http_step_scan_begin(handle, track_progress & 1, limit, &wfd, &wev, &wdl);
    if (r != -8 && r != -9) { if (out) *out = r; return NULL; }
    sl_io_step_frame_t* f = io_frame_new(ctx, SL_IO_HTTP_SCAN_BEGIN, "keel.sl.http_scan_begin");
    if (!f) { if (out) *out = -5; return NULL; }
    f->handle = handle;
    f->flag_a = track_progress & 1;
    f->len_a = limit;
    f->out_ptr = out;
    return &f->hdr;
}

keel_coro_frame_hdr_t* keel_sl_http_wire_scan_next_init(keel_task_ctx_t* ctx, int64_t handle,
                                                        int32_t header, int64_t limit, int64_t* out) {
    int64_t wfd = -1;
    uint32_t wev = 0;
    uint64_t wdl = 0;
    int64_t r = kova_http_step_scan_next(handle, header, limit, &wfd, &wev, &wdl);
    if (r != -8 && r != -9) { if (out) *out = r; return NULL; }
    sl_io_step_frame_t* f = io_frame_new(ctx, SL_IO_HTTP_SCAN_NEXT, "keel.sl.http_scan_next");
    if (!f) { if (out) *out = -5; return NULL; }
    f->handle = handle;
    f->flag_a = header;
    f->len_a = limit;
    f->out_ptr = out;
    return &f->hdr;
}

keel_coro_frame_hdr_t* keel_sl_http_shutdown_accept_init(keel_task_ctx_t* ctx, void* stop,
                                                         int64_t listener, int64_t* out) {
    void* stop_cancel = NULL;
    int64_t peer = kova_http_step_shutdown_accept_try(stop, listener, SL_IO_OK, &stop_cancel);
    if (peer != -2) { if (out) *out = peer; return NULL; }
    sl_io_step_frame_t* f = io_frame_new(ctx, SL_IO_HTTP_SHUTDOWN_ACCEPT, "keel.sl.http_accept");
    if (!f) { if (out) *out = -5; return NULL; }
    f->extra_ptr = stop;
    f->fd = listener;
    f->out_ptr = out;
    return &f->hdr;
}

keel_coro_frame_hdr_t* keel_sl_http_shutdown_wait_init(keel_task_ctx_t* ctx, void* stop, int32_t* out) {
    void* completion = NULL;
    int64_t deadline = 0;
    int32_t ok = kova_http_shutdown_wait_parts(stop, &completion, &deadline);
    if (ok != 0) { if (out) *out = ok; return NULL; }
    uint32_t flags = 0;
    sl_waitop_frame_t* f = waitop_frame_alloc(ctx, &flags);
    if (!f) { if (out) *out = -5; return NULL; }
    f->kind = SL_WAITOP_HTTP_SHUTDOWN;
    f->extra_ptr = stop;
    int32_t st = kova_sl_arm_completion(completion, keel_cancel_current(), deadline,
                                        &ctx->wait_op, ctx, f->state, &f->deadline_ns);
    if (st != SL_WAIT_PENDING) {
        keel_task_frame_free(ctx, f, sizeof(*f), flags);
        if (out) *out = kova_http_shutdown_wait_finish(stop, st);
        return NULL;
    }
    return waitop_finish_or_link(ctx, f, flags, st, out, "keel.sl.http_shutdown_wait");
}

/* ============================================================
 * 10. Offload Pool & Blocking DNS Connect Stackless Frames
 * ============================================================ */

enum {
    SL_CONNECT_REQ_CALLER_DONE = 1u << 0,
    SL_CONNECT_REQ_WORKER_DONE = 1u << 1,
};

typedef struct {
    _Atomic uint32_t state;
    int64_t port;
    int64_t fd;
    char host[];
} sl_connect_addr_arg_t;

static int64_t sl_connect_addr_worker(void* raw) {
    sl_connect_addr_arg_t* req = (sl_connect_addr_arg_t*)raw;
    int64_t fd = keel_tcp_connect_addr(req->host, req->port);
    req->fd = fd;
    uint32_t prev = atomic_fetch_or_explicit(&req->state, SL_CONNECT_REQ_WORKER_DONE,
                                             memory_order_acq_rel);
    if ((prev & SL_CONNECT_REQ_CALLER_DONE) != 0u) {
        if (fd >= 0) keel_tcp_close(fd);
        free(req);
        return -1;
    }
    return fd;
}

static void sl_connect_addr_abandon(sl_connect_addr_arg_t* req, bool detached) {
    if (!req) return;
    if (!detached) {
        if (req->fd >= 0) keel_tcp_close(req->fd);
        free(req);
        return;
    }
    uint32_t prev = atomic_fetch_or_explicit(&req->state, SL_CONNECT_REQ_CALLER_DONE,
                                             memory_order_acq_rel);
    if ((prev & SL_CONNECT_REQ_WORKER_DONE) != 0u) {
        if (req->fd >= 0) keel_tcp_close(req->fd);
        free(req);
    }
}

typedef struct {
    keel_coro_frame_hdr_t hdr;
    sl_io_binding_t* binding;
    void* job;
    int64_t* result_out;
    int32_t* status_out;
    void* owned_arg;
    bool is_connect_addr;
    bool uninterruptible;
    bool shielded;
    bool park_unlinked;
} sl_offload_frame_t;

static void sl_offload_park_unlink(sl_offload_frame_t* f, keel_task_ctx_t* ctx) {
    if (!f || f->park_unlinked) return;
    f->park_unlinked = true;
    (void)ctx;
    sl_io_retire(&f->binding);
}

static void sl_offload_cancel_hook(void* arg) {
    sl_offload_frame_t* f = (sl_offload_frame_t*)arg;
    if (!f) return;
    bool detached = false;
    if (f->job) {
        void* job = f->job;
        f->job = NULL;
        detached = kova_offload_release_async_detached(job);
    }
    if (f->owned_arg) {
        void* owned = f->owned_arg;
        f->owned_arg = NULL;
        if (f->is_connect_addr) {
            sl_connect_addr_abandon((sl_connect_addr_arg_t*)owned, detached);
        } else {
            free(owned);
        }
    }
}

static int32_t sl_offload_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sl_offload_frame_t* f = (sl_offload_frame_t*)h;
    if (!f->uninterruptible && !f->shielded && sl_effective_canceled(ctx)) {
        if (f->is_connect_addr) {
            sl_offload_cancel_hook(f);
            keel_sl_park_clear(ctx);
            sl_offload_park_unlink(f, ctx);
            if (f->result_out) *f->result_out = -1;
            if (f->status_out) *f->status_out = (int32_t)KEEL_IO_CANCELED;
            h->resume_fn = NULL;
            h->state = 0xFFFFFFFFu;
            h->flags |= KEEL_CORO_HDR_COMPLETED;
            return KEEL_POLL_READY;
        }
        if (!f->job || kova_offload_cancel_async(f->job)) {
            int32_t st = (int32_t)KEEL_IO_CANCELED;
            int64_t val = 0;
            if (f->job) {
                /* P1 #6: Preserve DONE && IO_OK (and result) if completion beat cancel. */
                (void)kova_offload_poll_async(f->job, &st, &val);
            }
            sl_offload_cancel_hook(f);
            keel_sl_park_clear(ctx);
            sl_offload_park_unlink(f, ctx);
            if (f->result_out && st == SL_IO_OK) *f->result_out = val;
            if (f->status_out) *f->status_out = st;
            h->resume_fn = NULL;
            h->state = 0xFFFFFFFFu;
            h->flags |= KEEL_CORO_HDR_COMPLETED;
            return KEEL_POLL_READY;
        }
        /* The worker is actively RUNNING and still borrows caller arg. Keep the
         * frame parked until callback(arg) exits and signals completion. */
        h->state = 1;
        h->async_hdr.suspend_point = 1;
        return sl_io_commit(f->binding, ctx, KEEL_SL_PARK_OFFLOAD, sl_offload_cancel_hook, f);
    }
    int32_t st = 10;
    int64_t val = 0;
    if (f->job) {
        if (!kova_offload_poll_async(f->job, &st, &val)) {
            h->state = 1;
            h->async_hdr.suspend_point = 1;
            return sl_io_commit(f->binding, ctx, KEEL_SL_PARK_OFFLOAD, sl_offload_cancel_hook, f);
        }
        keel_sl_park_clear(ctx);
        void* job = f->job;
        f->job = NULL;
        (void)kova_offload_release_async_detached(job);
    }
    sl_offload_park_unlink(f, ctx);
    if (f->is_connect_addr) {
        sl_connect_addr_arg_t* req = (sl_connect_addr_arg_t*)f->owned_arg;
        f->owned_arg = NULL;
        if (st == SL_IO_OK && f->result_out) {
            *f->result_out = val;
        } else {
            if (req && req->fd >= 0) keel_tcp_close(req->fd);
            if (f->result_out) *f->result_out = -1;
        }
        free(req);
    } else {
        if (f->owned_arg) {
            free(f->owned_arg);
            f->owned_arg = NULL;
        }
        if (f->result_out && st == SL_IO_OK) *f->result_out = val;
    }
    if (f->status_out) *f->status_out = st;
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sl_offload_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sl_offload_frame_t* f = (sl_offload_frame_t*)h;
    if (ctx && ctx->park_cancel_arg == f) keel_sl_park_clear(ctx);
    sl_offload_cancel_hook(f);
    sl_offload_park_unlink(f, ctx);
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* sl_offload_init_impl(keel_task_ctx_t* ctx, void* pool,
                                                   int64_t (*callback)(void*), void* arg,
                                                   void* cancel, bool wait_admission,
                                                   void* owned_arg, bool is_connect_addr,
                                                   bool uninterruptible,
                                                   int64_t* result_out, int32_t* status_out,
                                                   const char* name) {
    if (!pool || !callback) {
        free(owned_arg);
        if (status_out) *status_out = 10;
        if (result_out) *result_out = is_connect_addr ? -1 : 0;
        return NULL;
    }
    uint32_t flags = 0;
    sl_offload_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    if (!f) {
        free(owned_arg);
        if (status_out) *status_out = 10;
        if (result_out) *result_out = is_connect_addr ? -1 : 0;
        return NULL;
    }
    f->job = NULL;
    f->result_out = result_out;
    f->status_out = status_out;
    f->owned_arg = owned_arg;
    f->is_connect_addr = is_connect_addr;
    f->uninterruptible = uninterruptible;
    f->shielded = cancel && ((const keel_cancel_state_t*)cancel)->shielded;
    f->park_unlinked = false;
    void* job = NULL;
    f->binding = sl_io_begin(ctx, KOVA_COMPLETION_OFFLOAD, f->shielded || uninterruptible);
    int32_t st = !f->binding ? KEEL_IO_OTHER : kova_offload_arm_async(pool, (void*)(uintptr_t)callback, arg, cancel,
                                        wait_admission, reactor_notify_cb, f->binding, &job);
    if (!job) {
        sl_io_retire(&f->binding);
        keel_task_frame_free(ctx, f, sizeof(*f), flags);
        free(owned_arg);
        if (status_out) *status_out = st;
        if (result_out) *result_out = is_connect_addr ? -1 : 0;
        return NULL;
    }
    f->job = job;
    if (!owned_arg && !f->binding->local.ctx) f->binding->borrowed_job = job;
    keel_coro_frame_link(ctx, &f->hdr, sl_offload_resume, sl_offload_destroy, name, sizeof(*f), flags);
    return &f->hdr;
}

keel_coro_frame_hdr_t* keel_sl_offload_run_init(keel_task_ctx_t* ctx, void* pool,
                                                int64_t (*callback)(void*), void* arg, void* cancel,
                                                int64_t* result_out, int32_t* out) {
    return sl_offload_init_impl(ctx, pool, callback, arg, cancel, false, NULL, false, false,
                                result_out, out, "keel.sl.offload_run");
}

keel_coro_frame_hdr_t* keel_sl_ffi_offload_blocking_init(keel_task_ctx_t* ctx, int64_t (*callback)(void*),
                                                         void* arg, int64_t* out) {
    if (!callback) { if (out) *out = 0; return NULL; }
    void* pool = kova_offload_default_pool();
    if (!pool) {
        if (out) *out = callback(arg);
        return NULL;
    }
    return sl_offload_init_impl(ctx, pool, callback, arg, NULL, true, NULL, false, true,
                                out, NULL, "keel.sl.ffi_offload");
}

keel_coro_frame_hdr_t* keel_sl_tcp_connect_addr_init(keel_task_ctx_t* ctx, const char* host,
                                                     int64_t port, int64_t* out) {
    void* pool = kova_offload_default_pool();
    if (!pool) {
        int64_t fd = keel_tcp_connect_addr(host, port);
        if (out) *out = fd;
        else if (fd >= 0) keel_tcp_close(fd);
        return NULL;
    }
    size_t host_len = host ? strlen(host) : 0;
    sl_connect_addr_arg_t* req = malloc(sizeof(*req) + host_len + 1);
    if (!req) { if (out) *out = -1; return NULL; }
    atomic_init(&req->state, 0u);
    req->port = port;
    req->fd = -1;
    if (host_len) memcpy(req->host, host, host_len);
    req->host[host_len] = '\0';
    return sl_offload_init_impl(ctx, pool, sl_connect_addr_worker, req, keel_cancel_current(),
                                true, req, true, false, out, NULL, "keel.sl.tcp_connect_addr");
}

/* ============================================================
 * 11. Structured TaskScope Stackless Child Wrapper
 * ============================================================ */

typedef struct {
    void* group;
    keel_sl_init_fn_t init_fn;
    void* arg;
    void* out;
    uintptr_t ledger;
} sl_scope_child_desc_t;

typedef keel_coro_frame_hdr_t* (*sl_scope_tramp_init_fn_t)(
    keel_task_ctx_t* ctx, int64_t cancel, void* arg, int64_t* out_err, int32_t* out_status);

extern void kova_vscope_child_context(void* group, uintptr_t* out_cancel, uint64_t* out_deadline, bool* out_detached);
extern void kova_vscope_finish_stackless_child(void* group, int32_t status);
extern void* kova_vscope_child_subscribe(uintptr_t cancel, void (*notify)(void*), void* arg);
extern void kova_vscope_child_unsubscribe(void* sub);

typedef struct {
    keel_coro_frame_hdr_t hdr;
    void* group;
    keel_sl_init_fn_t init_fn;
    void* arg;
    void* out;
    struct keel_vscope* prev_scope;
    struct keel_cancel_state* prev_cancel;
    uint64_t prev_deadline;
    void* prev_mem;
    void* prev_domain;
    uintptr_t prev_ledger;
    uintptr_t inherited_ledger;
    void* cancel_sub;
    int64_t err_out;
    int32_t status_out;
    bool is_trampoline;
    bool detached;
    bool released;
} sl_scope_child_frame_t;

static void sl_scope_child_cancel_cb(void* arg) {
    keel_task_ctx_t* ctx = (keel_task_ctx_t*)arg;
    if (!ctx) return;
    keel_task_ctx_notify_canceled(ctx);
    if (ctx->sched_task_view) {
        kova_sl_wait_wake(ctx->sched_task_view, SL_CANCEL_WAKE_STATUS);
        return;
    }
    keel_sl_sync_wait_t* sw = keel_sl_sync_wait_acquire(ctx);
    if (sw) {
        keel_os_mutex_lock(&sw->gate);
        sw->notified = true;
        if (sw->carrier.target) keel_waker_wake(sw->carrier);
        else keel_os_cond_signal(&sw->cond);
        keel_os_mutex_unlock(&sw->gate);
        keel_sl_sync_wait_release(sw);
    }
}

static void sl_scope_child_unsubscribe(sl_scope_child_frame_t* f) {
    if (!f || !f->cancel_sub) return;
    void* sub = f->cancel_sub;
    f->cancel_sub = NULL;
    kova_vscope_child_unsubscribe(sub);
}

static int32_t sl_scope_child_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sl_scope_child_frame_t* f = (sl_scope_child_frame_t*)h;
    if (h->state == 0) {
        h->state = 1;
        f->prev_scope = ctx->vthread_scope;
        ctx->vthread_scope = (struct keel_vscope*)f->group;
        uintptr_t cancel = 0;
        uint64_t deadline = 0;
        bool detached = false;
        kova_vscope_child_context(f->group, &cancel, &deadline, &detached);
        f->detached = detached;
        f->prev_cancel = ctx->ctx_frame.cancel_state;
        f->prev_deadline = ctx->ctx_frame.deadline_ns;
        f->prev_mem = ctx->ctx_frame.mem_mgr;
        f->prev_domain = ctx->ctx_frame.domain;
        f->prev_ledger = ctx->ctx_frame.mem_ledger;
        ctx->ctx_frame.cancel_state = (struct keel_cancel_state*)cancel;
        ctx->ctx_frame.deadline_ns = deadline;
        if (cancel != 0) {
            f->cancel_sub = kova_vscope_child_subscribe(cancel, sl_scope_child_cancel_cb, ctx);
        }
        if (detached) {
            ctx->ctx_frame.mem_mgr = NULL;
            ctx->ctx_frame.domain = NULL;
            ctx->ctx_frame.mem_ledger = 0;
        } else {
            ctx->ctx_frame.mem_ledger = f->inherited_ledger;
        }
        keel_coro_frame_hdr_t* child = NULL;
        if (f->is_trampoline) {
            sl_scope_tramp_init_fn_t tfn = (sl_scope_tramp_init_fn_t)(void*)f->init_fn;
            child = tfn ? tfn(ctx, (int64_t)cancel, f->arg, &f->err_out, &f->status_out) : NULL;
        } else {
            child = f->init_fn ? f->init_fn(ctx, f->arg, f->out) : NULL;
        }
        if (child) {
            ctx->active_frame = child;
            ctx->frame_head = &child->async_hdr;
            return KEEL_POLL_TAILCALL;
        }
    }
    sl_scope_child_unsubscribe(f);
    ctx->ctx_frame.cancel_state = f->prev_cancel;
    ctx->ctx_frame.deadline_ns = f->prev_deadline;
    ctx->ctx_frame.mem_mgr = f->prev_mem;
    ctx->ctx_frame.domain = f->prev_domain;
    ctx->ctx_frame.mem_ledger = f->prev_ledger;
    ctx->vthread_scope = f->prev_scope;
    if (f->inherited_ledger) {
        uintptr_t ledger = f->inherited_ledger;
        f->inherited_ledger = 0;
        keel_mem_ledger_release(ledger);
    }
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sl_scope_child_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sl_scope_child_frame_t* f = (sl_scope_child_frame_t*)h;
    sl_scope_child_unsubscribe(f);
    if (ctx && f->hdr.state != 0) {
        ctx->ctx_frame.cancel_state = f->prev_cancel;
        ctx->ctx_frame.deadline_ns = f->prev_deadline;
        ctx->ctx_frame.mem_mgr = f->prev_mem;
        ctx->ctx_frame.domain = f->prev_domain;
        ctx->ctx_frame.mem_ledger = f->prev_ledger;
        ctx->vthread_scope = f->prev_scope;
    }
    if (f->inherited_ledger) {
        uintptr_t ledger = f->inherited_ledger;
        f->inherited_ledger = 0;
        keel_mem_ledger_release(ledger);
    }
    if (!f->released) {
        f->released = true;
        if (f->is_trampoline) {
            kova_vscope_finish_stackless_child(f->group, f->status_out);
        } else {
            kova_vscope_release_stackless_child(f->group);
        }
    }
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* kova_sl_scope_child_init_common(
    keel_task_ctx_t* ctx, void* raw_desc, void* out, bool is_trampoline) {
    sl_scope_child_desc_t desc = *(sl_scope_child_desc_t*)raw_desc;
    free(raw_desc);
    uint32_t flags = 0;
    sl_scope_child_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    if (!f) {
        if (desc.ledger) keel_mem_ledger_release(desc.ledger);
        if (is_trampoline) kova_vscope_finish_stackless_child(desc.group, 0);
        else kova_vscope_release_stackless_child(desc.group);
        return NULL;
    }
    memset(f, 0, sizeof(*f));
    f->group = desc.group;
    f->init_fn = desc.init_fn;
    f->arg = desc.arg;
    f->out = out ? out : desc.out;
    f->inherited_ledger = desc.ledger;
    f->is_trampoline = is_trampoline;
    keel_coro_frame_link(ctx, &f->hdr, sl_scope_child_resume, sl_scope_child_destroy,
                         is_trampoline ? "keel.sl.vscope_trampoline" : "keel.sl.vscope_child",
                         sizeof(*f), flags);
    return &f->hdr;
}

static keel_coro_frame_hdr_t* kova_sl_scope_child_init(keel_task_ctx_t* ctx, void* raw_desc, void* out) {
    return kova_sl_scope_child_init_common(ctx, raw_desc, out, false);
}

static keel_coro_frame_hdr_t* kova_sl_scope_trampoline_init(keel_task_ctx_t* ctx, void* raw_desc, void* out) {
    return kova_sl_scope_child_init_common(ctx, raw_desc, out, true);
}

uintptr_t kova_sl_scope_child_init_addr(void) {
    return (uintptr_t)&kova_sl_scope_child_init;
}

uintptr_t kova_sl_scope_trampoline_init_addr(void) {
    return (uintptr_t)&kova_sl_scope_trampoline_init;
}

bool kova_sl_scope_child_abort_unstarted(keel_sl_init_fn_t init_fn, void* raw_desc) {
    if (!raw_desc) return false;
    bool is_trampoline = (init_fn == kova_sl_scope_trampoline_init);
    if (!is_trampoline && init_fn != kova_sl_scope_child_init) return false;
    sl_scope_child_desc_t desc = *(sl_scope_child_desc_t*)raw_desc;
    free(raw_desc);
    if (desc.ledger) keel_mem_ledger_release(desc.ledger);
    if (is_trampoline) {
        kova_vscope_finish_stackless_child(desc.group, 0);
    } else {
        kova_vscope_release_stackless_child(desc.group);
    }
    return true;
}

/* ============================================================
 * 9. Stdlib i64-Handle Stackless Adapters
 * ============================================================ */

typedef struct {
    keel_coro_frame_hdr_t hdr;
    int32_t tmp_out;
    int64_t* out;
} sl_widen_i32_frame_t;

static int32_t sl_widen_i32_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)ctx;
    sl_widen_i32_frame_t* f = (sl_widen_i32_frame_t*)h;
    if (f->out) *f->out = (int64_t)f->tmp_out;
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sl_widen_i32_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* sl_widen_finish(keel_task_ctx_t* ctx, sl_widen_i32_frame_t* wf,
                                              keel_coro_frame_hdr_t* child) {
    if (!child) {
        int32_t val = wf->tmp_out;
        int64_t* out = wf->out;
        keel_async_frame_hdr_t* parent_hdr = wf->hdr.async_hdr.parent;
        keel_coro_frame_hdr_t* parent = frame_parent(&wf->hdr);
        if (ctx) {
            ctx->active_frame = parent;
            ctx->frame_head = parent_hdr;
        }
        keel_task_frame_free(ctx, wf, wf->hdr.async_hdr.frame_size, wf->hdr.flags);
        if (out) *out = (int64_t)val;
        return NULL;
    }
    return child;
}

static sl_widen_i32_frame_t* sl_widen_alloc(keel_task_ctx_t* ctx, const char* name, int64_t* out) {
    uint32_t flags = 0;
    sl_widen_i32_frame_t* wf = keel_task_frame_alloc(ctx, sizeof(*wf), &flags);
    if (!wf) return NULL;
    wf->tmp_out = 0;
    wf->out = out;
    keel_coro_frame_link(ctx, &wf->hdr, sl_widen_i32_resume, sl_widen_i32_destroy, name, sizeof(*wf), flags);
    return wf;
}

keel_coro_frame_hdr_t* keel_sl_io_reactor_sleep_init(keel_task_ctx_t* ctx, int64_t reactor,
                                                     int64_t ns, int64_t* out) {
    if (ns <= 0) { if (out) *out = 0; return NULL; }
    sl_widen_i32_frame_t* wf = sl_widen_alloc(ctx, "keel.sl.io_reactor_sleep", out);
    if (!wf) { if (out) *out = -1; return NULL; }
    void* r = reactor ? (void*)(uintptr_t)reactor : sl_default_reactor();
    keel_coro_frame_hdr_t* child = keel_sl_reactor_sleep_init(ctx, r, (uint64_t)ns, keel_task_ambient_cancel(), &wf->tmp_out);
    return sl_widen_finish(ctx, wf, child);
}

keel_coro_frame_hdr_t* keel_sl_chan_send_init(keel_task_ctx_t* ctx, int64_t channel,
                                              int64_t value, int64_t* out) {
    if (!channel) { if (out) *out = -1; return NULL; }
    return channel_wait(ctx, (void*)(uintptr_t)channel, value, NULL, true, false,
                        keel_task_ambient_cancel(), 0, NULL, out);
}

keel_coro_frame_hdr_t* keel_sl_chan_recv_init(keel_task_ctx_t* ctx, int64_t channel,
                                              int64_t slot, int64_t* out) {
    if (!channel || !slot) { if (out) *out = -1; return NULL; }
    return channel_wait(ctx, (void*)(uintptr_t)channel, 0, (int64_t*)(uintptr_t)slot, false, false,
                        keel_task_ambient_cancel(), 0, NULL, out);
}

keel_coro_frame_hdr_t* keel_sl_sync_mutex_lock_init(keel_task_ctx_t* ctx, int64_t mutex, int64_t* out) {
    if (!mutex) { if (out) *out = -1; return NULL; }
    sl_waitop_frame_t* f = single_wait(ctx);
    int32_t st = kova_sl_arm_comutex_uninterruptible((void*)(uintptr_t)mutex, &ctx->wait_op,
                                                    ctx, f->state, &f->deadline_ns);
    return single_finish(ctx, st, NULL, out, true, "keel.sl.sync_mutex_lock");
}

keel_coro_frame_hdr_t* keel_sl_sync_sem_acquire_init(keel_task_ctx_t* ctx, int64_t sem, int64_t* out) {
    if (!sem) { if (out) *out = -1; return NULL; }
    sl_widen_i32_frame_t* wf = sl_widen_alloc(ctx, "keel.sl.sync_sem_acquire", out);
    if (!wf) { if (out) *out = -1; return NULL; }
    keel_coro_frame_hdr_t* child = sl_semaphore_acquire_uninterruptible_init(ctx, (void*)(uintptr_t)sem, &wf->tmp_out);
    return sl_widen_finish(ctx, wf, child);
}

keel_coro_frame_hdr_t* keel_sl_sync_completion_wait_init(keel_task_ctx_t* ctx, int64_t comp, int64_t* out) {
    if (!comp) { if (out) *out = -1; return NULL; }
    sl_widen_i32_frame_t* wf = sl_widen_alloc(ctx, "keel.sl.sync_completion_wait", out);
    if (!wf) { if (out) *out = -1; return NULL; }
    keel_coro_frame_hdr_t* child = keel_sl_completion_wait_init(
        ctx, (void*)(uintptr_t)comp, keel_task_ambient_cancel(), 0, &wf->tmp_out);
    return sl_widen_finish(ctx, wf, child);
}

keel_coro_frame_hdr_t* keel_sl_vthread_join_i64_init(keel_task_ctx_t* ctx, int64_t manager,
                                                     int64_t deadline_ns, int64_t* out) {
    sl_widen_i32_frame_t* wf = sl_widen_alloc(ctx, "keel.sl.vthread_join_i64", out);
    if (!wf) { if (out) *out = -1; return NULL; }
    keel_coro_frame_hdr_t* child = keel_sl_vthread_join_init(ctx, manager, deadline_ns, &wf->tmp_out);
    return sl_widen_finish(ctx, wf, child);
}

keel_coro_frame_hdr_t* keel_sl_vscope_join_i64_init(keel_task_ctx_t* ctx, int64_t scope, int64_t* out) {
    sl_widen_i32_frame_t* wf = sl_widen_alloc(ctx, "keel.sl.vscope_join_i64", out);
    if (!wf) { if (out) *out = -1; return NULL; }
    keel_coro_frame_hdr_t* child = keel_sl_vscope_join_init(ctx, scope, &wf->tmp_out);
    return sl_widen_finish(ctx, wf, child);
}

/* ============================================================
 * KOV-2183A: Synchronous Task Sleep & Unbounded Cancel-Only Wait
 * ============================================================ */

#if defined(_WIN32)
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#else
#include <errno.h>
#include <time.h>
#endif

#define SL_SLEEP_NS_PER_SEC UINT64_C(1000000000)
#define SL_SLEEP_MAX_SLICE_NS (UINT64_C(3600) * SL_SLEEP_NS_PER_SEC)
#define SL_SLEEP_POLL_SLICE_NS UINT64_C(10000000)

typedef struct {
    keel_coro_frame_hdr_t hdr;
    sl_wake_ref_t wake;
    keel_cancel_subscription_t* sub;
    uint64_t shield_deadline_ns;
    bool park_unlinked;
    int32_t* out;
} sl_sleep_forever_frame_t;

static void sl_sleep_forever_unsub(sl_sleep_forever_frame_t* f) {
    if (!f || !f->sub) return;
    keel_cancel_subscription_t* sub = f->sub;
    f->sub = NULL;
    keel_cancel_unsubscribe(sub);
}

static void sl_sleep_forever_park_unlink(sl_sleep_forever_frame_t* f, keel_task_ctx_t* ctx) {
    if (!f || f->park_unlinked) return;
    f->park_unlinked = true;
    kova_sl_task_invalidate_wait_gen(ctx, f->wake.gen);
    keel_sl_wait_phase_reset(ctx);
    kova_sl_ctx_park_unlink(ctx);
}

static void sl_sleep_forever_cancel_cb(void* arg) {
    sl_wake_ref_t* ref = (sl_wake_ref_t*)arg;
    if (ref) sl_park_notify_gen(ref->ctx, (int64_t)KEEL_IO_CANCELED, 0, ref->gen);
}

static void sl_sleep_forever_cancel_hook(void* arg) {
    sl_sleep_forever_unsub((sl_sleep_forever_frame_t*)arg);
}

static int32_t sl_sleep_forever_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sl_sleep_forever_frame_t* f = (sl_sleep_forever_frame_t*)h;
    if (sl_effective_canceled(ctx) || sl_shield_expired(ctx, f->shield_deadline_ns)) {
        sl_sleep_forever_unsub(f);
        keel_sl_park_clear(ctx);
        sl_sleep_forever_park_unlink(f, ctx);
        if (f->out) *f->out = (int32_t)KEEL_IO_CANCELED;
        h->resume_fn = NULL;
        h->state = 0xFFFFFFFFu;
        h->flags |= KEEL_CORO_HDR_COMPLETED;
        return KEEL_POLL_READY;
    }
    h->state = 1;
    h->async_hdr.suspend_point = 1;
    /* Deadline is 0 when unshielded (cancellation-only, no timer entry),
     * or the bounded shield deadline so a finite shield always wakes. */
    return keel_sl_park_commit(ctx, KEEL_SL_PARK_WAIT_OP, f->shield_deadline_ns,
                               sl_sleep_forever_cancel_hook, f);
}

static int32_t sl_sleep_forever_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sl_sleep_forever_frame_t* f = (sl_sleep_forever_frame_t*)h;
    if (ctx && ctx->park_cancel_arg == f) keel_sl_park_clear(ctx);
    sl_sleep_forever_unsub(f);
    sl_sleep_forever_park_unlink(f, ctx);
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

keel_coro_frame_hdr_t* keel_sl_sleep_forever_init(keel_task_ctx_t* ctx, int32_t* out) {
    if (!ctx) {
        if (out) *out = (int32_t)KEEL_IO_OTHER;
        return NULL;
    }
    uint64_t shield_dl = sl_effective_shield_deadline_ns(ctx);
    if (sl_effective_canceled(ctx) || sl_shield_expired(ctx, shield_dl)) {
        if (out) *out = (int32_t)KEEL_IO_CANCELED;
        return NULL;
    }
    keel_cancel_state_t* cs = keel_task_io_cancel();
    if (!cs) {
        if (out) *out = (int32_t)KEEL_IO_OTHER;
        return NULL;
    }
    uint32_t flags = 0;
    sl_sleep_forever_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    if (!f) {
        if (out) *out = (int32_t)KEEL_IO_OTHER;
        return NULL;
    }
    f->wake = (sl_wake_ref_t){ctx, kova_sl_task_begin_wait_gen(ctx)};
    f->sub = NULL;
    f->shield_deadline_ns = shield_dl;
    f->park_unlinked = false;
    f->out = out;
    kova_sl_ctx_park_link(ctx);
    keel_sl_wait_phase_begin(ctx);
    keel_cancel_subscription_t* sub = keel_cancel_subscribe(cs, sl_sleep_forever_cancel_cb, &f->wake);
    if (!sub) {
        sl_sleep_forever_park_unlink(f, ctx);
        keel_task_frame_free(ctx, f, sizeof(*f), flags);
        if (out) {
            *out = (sl_effective_canceled(ctx) || sl_shield_expired(ctx, shield_dl))
                ? (int32_t)KEEL_IO_CANCELED
                : (int32_t)KEEL_IO_OTHER;
        }
        return NULL;
    }
    f->sub = sub;
    keel_coro_frame_link(ctx, &f->hdr, sl_sleep_forever_resume, sl_sleep_forever_destroy,
                         "keel.sl.sleep_forever", sizeof(*f), flags);
    return &f->hdr;
}

typedef struct {
    keel_os_mutex_t gate;
    keel_os_cond_t cond;
    bool canceled;
} sl_sync_sleep_waiter_t;

static void sl_sync_sleep_cancel_cb(void* arg) {
    sl_sync_sleep_waiter_t* w = (sl_sync_sleep_waiter_t*)arg;
    keel_os_mutex_lock(&w->gate);
    w->canceled = true;
    keel_os_cond_signal(&w->cond);
    keel_os_mutex_unlock(&w->gate);
}

static void sl_os_sleep_slice(uint64_t ns) {
    if (ns == 0) return;
#if defined(_WIN32)
    uint64_t ms = ns / UINT64_C(1000000) + (ns % UINT64_C(1000000) != 0);
    if (ms > UINT64_C(60000)) ms = UINT64_C(60000);
    Sleep((DWORD)ms);
#else
    if (ns > SL_SLEEP_MAX_SLICE_NS) ns = SL_SLEEP_MAX_SLICE_NS;
    struct timespec req;
    req.tv_sec = (time_t)(ns / SL_SLEEP_NS_PER_SEC);
    req.tv_nsec = (long)(ns % SL_SLEEP_NS_PER_SEC);
    (void)nanosleep(&req, NULL);
#endif
}

static int32_t sl_task_sleep_deadline_sync(keel_task_ctx_t* ctx, uint64_t deadline_ns, bool unbounded) {
    uint64_t shield_dl = sl_effective_shield_deadline_ns(ctx);
    if (shield_dl != 0) {
        if (unbounded || shield_dl < deadline_ns) {
            deadline_ns = shield_dl;
            unbounded = false;
        }
    }
    const keel_cancel_state_t* ambient = keel_task_ambient_cancel();
    if (ambient && ambient->deadline_ns > 0) {
        uint64_t adl = (uint64_t)ambient->deadline_ns;
        if (unbounded || adl < deadline_ns) {
            deadline_ns = adl;
            unbounded = false;
        }
    }
    keel_cancel_state_t* cs = keel_task_io_cancel();
    if (cs) {
        sl_sync_sleep_waiter_t w;
        w.canceled = false;
        if (keel_os_mutex_init(&w.gate)) {
            if (keel_os_cond_init(&w.cond)) {
                keel_cancel_subscription_t* sub = keel_cancel_subscribe(cs, sl_sync_sleep_cancel_cb, &w);
                if (sub || (!sl_effective_canceled(ctx) && !keel_cancel_is_canceled(cs) &&
                            !sl_shield_expired(ctx, shield_dl))) {
                    keel_os_mutex_lock(&w.gate);
                    while (!w.canceled && !sl_effective_canceled(ctx) &&
                           !sl_shield_expired(ctx, shield_dl)) {
                        if (!unbounded) {
                            uint64_t now = keel_monotonic_now_ns();
                            if (now >= deadline_ns) break;
                            uint64_t rem = deadline_ns - now;
                            uint64_t step = rem > SL_SLEEP_MAX_SLICE_NS ? SL_SLEEP_MAX_SLICE_NS : rem;
                            uint64_t step_dl = step > UINT64_MAX - now ? UINT64_MAX : now + step;
                            (void)keel_os_cond_wait(&w.cond, &w.gate, step_dl);
                        } else {
                            (void)keel_os_cond_wait(&w.cond, &w.gate, 0);
                        }
                    }
                    bool was_canceled = w.canceled;
                    keel_os_mutex_unlock(&w.gate);
                    if (sub) keel_cancel_unsubscribe(sub);
                    keel_os_cond_destroy(&w.cond);
                    keel_os_mutex_destroy(&w.gate);
                    return (was_canceled || sl_effective_canceled(ctx) ||
                            sl_shield_expired(ctx, shield_dl))
                        ? (int32_t)KEEL_IO_CANCELED
                        : 0;
                }
                keel_os_cond_destroy(&w.cond);
                keel_os_mutex_destroy(&w.gate);
                return (int32_t)KEEL_IO_CANCELED;
            }
            keel_os_mutex_destroy(&w.gate);
        }
        /* Fall through to bounded slice wait if mutex/cond initialization failed. */
    }
    for (;;) {
        if (sl_effective_canceled(ctx) || sl_shield_expired(ctx, shield_dl)) {
            return (int32_t)KEEL_IO_CANCELED;
        }
        if (!unbounded) {
            uint64_t now = keel_monotonic_now_ns();
            if (now >= deadline_ns) break;
            uint64_t rem = deadline_ns - now;
            if (ctx && rem > SL_SLEEP_POLL_SLICE_NS) rem = SL_SLEEP_POLL_SLICE_NS;
            sl_os_sleep_slice(rem);
        } else {
            sl_os_sleep_slice(SL_SLEEP_POLL_SLICE_NS);
        }
    }
    return (sl_effective_canceled(ctx) || sl_shield_expired(ctx, shield_dl))
        ? (int32_t)KEEL_IO_CANCELED
        : 0;
}

bool keel_task_sleep_supported(void) { return true; }

int32_t keel_task_sleep_ns(int64_t ns) {
    if (ns < 0) return (int32_t)KEEL_IO_OTHER;
    keel_task_ctx_t* ctx = keel_sl_current_ctx();
    uint64_t shield_dl = sl_effective_shield_deadline_ns(ctx);
    if (sl_effective_canceled(ctx) || sl_shield_expired(ctx, shield_dl)) {
        return (int32_t)KEEL_IO_CANCELED;
    }
    if (ns == 0) return 0;
    uint64_t now = keel_monotonic_now_ns();
    uint64_t dur = (uint64_t)ns;
    uint64_t dl = dur > UINT64_MAX - now ? UINT64_MAX : now + dur;
    return sl_task_sleep_deadline_sync(ctx, dl, false);
}

int32_t keel_task_sleep_forever(void) {
    keel_task_ctx_t* ctx = keel_sl_current_ctx();
    uint64_t shield_dl = sl_effective_shield_deadline_ns(ctx);
    if (sl_effective_canceled(ctx) || sl_shield_expired(ctx, shield_dl)) {
        return (int32_t)KEEL_IO_CANCELED;
    }
    return sl_task_sleep_deadline_sync(ctx, 0, true);
}
