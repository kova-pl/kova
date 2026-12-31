#include "rt_completion.h"
#include "rt_latency.h"
#include "rt_sched_sysmon.h"
#include "rt053_hooks.h"
#include <stdlib.h>
#include "kova/runtime/rt_io.h"
#include "rt_stackless_internal.h"
#include "kova/runtime/rt_sync.h"
#include "rt_sched_sync_internal.h"

extern int32_t kova_sl_wait_wake_gen(void *, int32_t, uint32_t);

void completion_retain(kova_io_completion_t *c) {
    uint32_t refs = atomic_load_explicit(&c->refs, memory_order_relaxed);
    do {
        if (!refs || refs == UINT32_MAX) abort();
    } while (!atomic_compare_exchange_weak_explicit(&c->refs, &refs, refs + 1,
                memory_order_relaxed, memory_order_relaxed));
}

void completion_release(kova_io_completion_t *c) {
    uint32_t refs = atomic_load_explicit(&c->refs, memory_order_acquire);
    do {
        if (!refs) abort();
        // The last owner settles abandonment while it still has a reference.
        if (refs == 1 && atomic_load_explicit(&c->phase, memory_order_acquire) == KOVA_IO_REGISTERED) {
            kova_completion_detach(c);
            publish_completion(c, c->slot_generation, c->wait_generation, KEEL_IO_CANCELED, 0,
                               KOVA_COMPLETION_CANCEL);
        }
    } while (!atomic_compare_exchange_weak_explicit(&c->refs, &refs, refs - 1,
                memory_order_acq_rel, memory_order_acquire));
    if (refs == 1) kova_completion_retire(c);
}

void kova_completion_bind(kova_io_completion_t *c, void *task, void *scheduler,
                          uint32_t slot, const kova_completion_binding_t *binding) {
    if (!task || !binding || !binding->validate || !binding->drop || c->registration) abort();
    c->scheduler = (uintptr_t)scheduler;
    c->task_slot = slot;
    c->registration = (uintptr_t)binding;
    atomic_store_explicit(&c->task, (uintptr_t)task, memory_order_release);
}

static void finalize_detach(kova_io_completion_t *c) {
    void *task = (void *)atomic_exchange_explicit(&c->task, 0, memory_order_acq_rel);
    const kova_completion_binding_t *binding = (void *)c->registration;
    if (task) binding->drop(c, task);
}

void kova_completion_detach(kova_io_completion_t *c) {
    uint32_t old = atomic_fetch_or_explicit(&c->bindings, KOVA_BIND_CLOSED, memory_order_acq_rel);
    if (!old) finalize_detach(c);
}

void kova_completion_unpin(kova_io_completion_t *c) {
    uint32_t old = atomic_fetch_sub_explicit(&c->bindings, 1, memory_order_acq_rel);
    if (!(old & KOVA_BIND_MASK)) abort();
    if (old == (KOVA_BIND_CLOSED | 1)) finalize_detach(c);
}

/* Each pin is covered by the caller's producer reference. */
static void *try_pin(kova_io_completion_t *c, kova_publish_result_t *failure) {
    uint32_t pins = atomic_load_explicit(&c->bindings, memory_order_acquire);
    do {
        if (pins >= KOVA_BIND_MASK) return NULL;
    } while (!atomic_compare_exchange_weak_explicit(&c->bindings, &pins, pins + 1,
                                                    memory_order_acq_rel, memory_order_acquire));
    void *task = (void *)atomic_load_explicit(&c->task, memory_order_acquire);
    if (task) {
        const kova_completion_binding_t *binding = (void *)c->registration;
        if (binding->validate(c, task)) return task;
        *failure = KOVA_PUBLISH_STALE;
    }
    kova_completion_unpin(c);
    return NULL;
}

void *kova_completion_pin(kova_io_completion_t *c) {
    kova_publish_result_t failure;
    return try_pin(c, &failure);
}

bool kova_completion_read(kova_io_completion_t *c, int32_t *status, int64_t *result) {
    if (atomic_load_explicit(&c->phase, memory_order_acquire) != KOVA_IO_RESULT_PUBLISHED)
        return false;
    if (status) *status = c->status;
    if (result) *result = c->result;
    return true;
}

typedef struct {
    uint64_t observed, settled;
} match_time_t;

static kova_publish_result_t publish_timed(kova_io_completion_t *c, uint64_t slot, uint64_t wait,
        int32_t status, int64_t result, kova_completion_source_t source, const match_time_t *match) {
    if (!slot || !wait || wait >> 48 || slot != c->slot_generation || wait != c->wait_generation)
        return KOVA_PUBLISH_STALE;
    kova_latency_sample_t* sample = (void*)c->sample;
    uint64_t observed = match ? match->observed : sample ? keel_monotonic_now_ns() : 0;
    uint32_t expected = KOVA_IO_REGISTERED;
    if (!atomic_compare_exchange_strong_explicit(&c->phase, &expected, KOVA_IO_COMPLETING,
                                                 memory_order_acq_rel, memory_order_acquire))
        return KOVA_PUBLISH_LOST;
    if (sample) {
        sample->source = source;
        kova_latency_stamp(sample, KOVA_T1_OBSERVED, observed);
        kova_latency_stamp(sample, KOVA_T2_SETTLED, match ? match->settled : keel_monotonic_now_ns());
    }
    c->status = status;
    c->result = result;
    c->source = source;
    c->completed_ns = keel_monotonic_now_ns();
    if (sample) kova_latency_stamp(sample, KOVA_T3_RESULT, c->completed_ns);
    atomic_store_explicit(&c->phase, KOVA_IO_RESULT_PUBLISHED, memory_order_release);

    kova_publish_result_t failure = KOVA_PUBLISH_DETACHED;
    void *task = try_pin(c, &failure);
    if (!task) return failure;
    const kova_completion_binding_t *binding = (void *)c->registration;
    if (binding->deliver) {
        bool delivered = binding->deliver(c, task);
        kova_completion_unpin(c);
        return delivered ? KOVA_PUBLISH_QUEUED : KOVA_PUBLISH_STALE;
    }
    int32_t wake = kova_sl_tc_wake_gen(task, wait);
    if (wake == KOVA_TC_WAKE_PUBLISH)
        kova_sl_ready_publish_atomic((void *)c->scheduler, task, true);
    kova_completion_unpin(c);
    if (wake == KOVA_TC_WAKE_PUBLISH) return KOVA_PUBLISH_QUEUED;
    if (wake == KOVA_TC_WAKE_EARLY) return KOVA_PUBLISH_EARLY;
    if (wake == KOVA_TC_WAKE_HELD) return KOVA_PUBLISH_HELD;
    return KOVA_PUBLISH_STALE;
}

kova_publish_result_t publish_completion(kova_io_completion_t *c, uint64_t slot, uint64_t wait,
        int32_t status, int64_t result, kova_completion_source_t source) {
    return publish_timed(c, slot, wait, status, result, source, NULL);
}

/* The gated scheduler still owns the deadline and cancellation hooks for
 * M23. Capture its cookie once. Only the winner holds a platform lease:
 * retaining it from arm until resume would deadlock pre-destruction drain. */
typedef struct {
    kova_completion_binding_t binding;
    keel_carrier_waker_t lease;
    kova_io_completion_t *record;
    _Atomic uint32_t refs;
    uint64_t incarnation;
    uint32_t cookie;
    int32_t status;
    int64_t value;
    match_time_t match;
} channel_wake_t;

static bool channel_valid(kova_io_completion_t *c, void *task) {
    channel_wake_t *w = (void *)c->registration;
    uint64_t active = kova_sl_task_get_active_gen(task);
    return w->record == c && w->incarnation == c->slot_generation &&
           kova_sl_task_wait_gen(task) == w->cookie &&
           (active ? active : w->cookie) == c->wait_generation;
}

static bool channel_deliver(kova_io_completion_t *c, void *task) {
    channel_wake_t *w = (void *)c->registration;
    return kova_sl_wait_wake_gen(task, c->status, w->cookie) != 0;
}

static void channel_drop(kova_io_completion_t *c, void *task) {
    /* The retained winner drops the platform lease after its last unpin. */
    (void)c;
    (void)task;
}

static void channel_retain(keel_wake_target_t *target) {
    channel_wake_t *w = (void *)target;
    keel_waker_retain(w->lease);
    atomic_fetch_add_explicit(&w->refs, 1, memory_order_relaxed);
}

static void channel_unref(channel_wake_t *w) {
    if (atomic_fetch_sub_explicit(&w->refs, 1, memory_order_acq_rel) == 1) {
        completion_release(w->record);
        free(w);
    }
}

static void channel_release(keel_wake_target_t *target) {
    channel_wake_t *w = (void *)target;
    keel_waker_release(w->lease);
    channel_unref(w);
}

static void channel_publish(keel_wake_target_t *target) {
    channel_wake_t *w = (void *)target;
    kova_io_completion_t *c = w->record;
    kova_completion_source_t source = w->status == KEEL_WAIT_CANCELED ? KOVA_COMPLETION_CANCEL :
        w->status == KEEL_WAIT_TIMED_OUT ? KOVA_COMPLETION_DEADLINE :
        w->status == KEEL_WAIT_CLOSED ? KOVA_COMPLETION_CLOSED : KOVA_COMPLETION_CHANNEL;
    RT053_HOOK(RT053_H_CHANNEL_DELIVER, w, c->wait_generation);
    publish_timed(c, c->slot_generation, c->wait_generation, w->status, w->value, source, &w->match);
}

static const keel_wake_ops_t channel_ops = {channel_retain, channel_release, channel_publish};

/* Compatibility schedulers have no worker-owned completion pool yet. */
static keel_lightlock_t pool_gate = KEEL_LIGHTLOCK_INIT;
static kova_completion_pool_t *shared_pool;

/* Each binding owns a fresh slot until its final producer unpins. The pool
 * gate serializes incarnations independently of the Wait Core token. */
static kova_io_completion_t *channel_record(channel_wake_t *w, uint64_t generation) {
    static uint64_t incarnation;
    keel_lightlock_lock(&pool_gate);
    if (!shared_pool) shared_pool = kova_completion_pool_create(KOVA_WORKER_INVALID, 1);
    w->incarnation = incarnation == UINT64_MAX ? 0 : ++incarnation;
    kova_io_completion_t *c = kova_completion_alloc(shared_pool, w->incarnation, generation, false);
    keel_lightlock_unlock(&pool_gate);
    return c;
}

bool kova_channel_completion_arm(keel_wait_op_t *op, keel_task_ctx_t *ctx) {
    void *task = ctx->sched_task_view;
    if (!task) return true; /* independent synchronous waker */
    channel_wake_t *w = calloc(1, sizeof(*w));
    if (!w) return false;
    /* kova_sl_ctx_waker already armed the gated path's nonzero cookie. */
    w->cookie = kova_sl_task_wait_gen(task);
    uint64_t active = kova_sl_task_get_active_gen(task);
    w->record = channel_record(w, active ? active : w->cookie);
    if (!w->record) {
        free(w);
        return false;
    }
    atomic_init(&w->refs, 1);
    w->binding = (kova_completion_binding_t){channel_valid, channel_drop, channel_deliver};
    w->lease = op->waker;
    kova_completion_bind(w->record, task, NULL, 0, &w->binding);
    op->waker = (keel_carrier_waker_t){(void *)w, &channel_ops};
    return true;
}

uint64_t kova_channel_completion_observe(keel_carrier_waker_t wake) {
    if (wake.ops != &channel_ops) return 0;
    channel_wake_t *w = (void *)wake.target;
    return w->record->sample ? keel_monotonic_now_ns() : 0;
}

void kova_channel_completion_claim(keel_carrier_waker_t wake, int32_t status, int64_t value,
                                   uint64_t observed) {
    if (wake.ops != &channel_ops) return;
    channel_wake_t *w = (void *)wake.target;
    if (w->record->sample) w->match = (match_time_t){observed, keel_monotonic_now_ns()};
    w->status = status;
    w->value = value;
}

void kova_channel_completion_finish(keel_wait_op_t *op) {
    if (op->waker.ops != &channel_ops) return;
    channel_wake_t *w = (void *)op->waker.target;
    op->waker = (keel_carrier_waker_t){0};
    kova_completion_detach(w->record);
    channel_unref(w);
}

/* The registration owns a producer reference and therefore observes the
 * original immutable generations even after the consumer has gone away. */
void kova_completion_publish_io(kova_io_completion_t *c, int32_t status,
                                int64_t value, int32_t source) {
    if (status == KEEL_IO_CANCELED) source = KOVA_COMPLETION_CANCEL;
    else if (status == KEEL_IO_CLOSED) source = KOVA_COMPLETION_CLOSED;
    else if (status == KEEL_IO_WOULD_BLOCK) source = KOVA_COMPLETION_DEADLINE;
    publish_completion(c, c->slot_generation, c->wait_generation, status, value,
                       (kova_completion_source_t)source);
}

/* Generated channels keep both the wait operation and the receive slot
 * outside the frame. The dispatch owner alone copies back the acquired
 * result. A cancel lease protects park_cancel_arg until the owner retires it. */
typedef struct {
    channel_wake_t wake;
    keel_wait_op_t op;
    keel_carrier_wait_node_t node;
    keel_mpmc_chan_t *channel;
    int64_t received;
    int64_t *destination;
    bool send;
    _Atomic bool registered;
    _Atomic bool canceled;
} generated_wait_t;

static bool generated_valid(kova_io_completion_t *c, void *task) {
    generated_wait_t *g = (void *)c->registration;
    return g->wake.record == c && g->wake.incarnation == c->slot_generation &&
           kova_sl_task_get_active_gen(task) == c->wait_generation;
}

static void generated_cancel(void *arg) {
    generated_wait_t *g = arg;
    atomic_store_explicit(&g->canceled, true, memory_order_seq_cst);
    if (atomic_load_explicit(&g->registered, memory_order_seq_cst))
        keel_mpmc_chan_wait_op_cancel_recv(g->channel, &g->op, &g->node);
}

bool kova_sl_channel_pending(keel_task_ctx_t *ctx) {
    return ctx->park_cancel_fn == generated_cancel;
}

int32_t kova_sl_channel_arm_atomic(void *task, int64_t channel, int64_t argument,
                                   bool send, int32_t *status) {
    keel_task_ctx_t *ctx = keel_sl_current_ctx();
    if (!task || !ctx || ctx->sched_task_view != task || kova_running_spare ||
        ctx->park_cancel_fn || ctx->cancel_shield_depth || ctx->cleanup_depth || ctx->draining_frames) return 3;
    keel_sl_task_layout_t *t = task;
    keel_sl_sched_layout_t *sched = (void *)(uintptr_t)t->sched;
    if (!sched || sched->local || !sched->pool) return 3;
    if (!channel || (!send && !argument) || !status) return 2;
    if (kova_sl_tc_is_cancel_requested(task) || atomic_load_explicit(&ctx->canceled, memory_order_acquire)) {
        *status = KEEL_WAIT_CANCELED;
        return 0;
    }
    keel_mpmc_chan_t *ch = (void *)(uintptr_t)channel;
    keel_wait_status_t st;
    if (send ? keel_mpmc_chan_try_send_status(ch, argument, &st)
             : keel_mpmc_chan_try_recv_status(ch, (void *)(uintptr_t)argument, &st)) {
        *status = st;
        return 0;
    }
    generated_wait_t *g = calloc(1, sizeof(*g));
    if (!g) return 2;
    keel_wait_op_reset(&g->op);
    g->send = send;
    if (!send) g->destination = (void *)(uintptr_t)argument;
    g->channel = ch;
    atomic_init(&g->registered, false);
    atomic_init(&g->canceled, false);
    atomic_init(&g->wake.refs, 1);
    g->wake.lease = kova_sl_ctx_waker(ctx);
    g->wake.binding = (kova_completion_binding_t){generated_valid, channel_drop, NULL};
    g->op.waker = (keel_carrier_waker_t){(void *)g, &channel_ops};
    uint64_t next = kova_tc_gen(kova_sl_tc_load(task)) + 1;
    g->wake.record = channel_record(&g->wake, next);
    if (!g->wake.record) {
        free(g);
        return 2;
    }
    ctx->park_cancel_arg = g;
    ctx->park_cancel_fn = generated_cancel;
    bool canceled;
    uint64_t gen = kova_sl_tc_begin_arm(task, &canceled);
    if (!gen) {
        ctx->park_cancel_fn = NULL;
        ctx->park_cancel_arg = NULL;
        channel_unref(&g->wake);
        return 2;
    }
    if (gen != next) abort(); /* only the running owner can advance the generation */
    kova_latency_sample_t* sample = kova_sl_sample_begin(task, KOVA_COMPLETION_CHANNEL, gen);
    if (sample) {
        kova_latency_now(sample, KOVA_T0_ARRIVAL);
        g->wake.record->sample = (uintptr_t)sample;
    }
    kova_completion_bind(g->wake.record, task, sched, 0, &g->wake.binding);
    kova_sl_task_set_wait_mode(task, KOVA_WAIT_MODE_ATOMIC, gen);
    if (canceled || kova_sl_tc_is_cancel_requested(task)) {
        keel_wait_op_try_complete(&g->op, KEEL_WAIT_CANCELED, KEEL_WAIT_NO_ARM, 0);
    } else {
        bool ready = send ? keel_mpmc_chan_wait_op_arm_send(ch, argument, &g->op, &g->node, &st)
                          : keel_mpmc_chan_wait_op_arm_recv(ch, &g->op, &g->node, &g->received, &st);
        if (ready) {
            keel_wait_op_try_complete(&g->op, (keel_wait_outcome_t)st, KEEL_WAIT_NO_ARM, 0);
        } else {
            atomic_store_explicit(&g->registered, true, memory_order_seq_cst);
            if (atomic_load_explicit(&g->canceled, memory_order_seq_cst))
                generated_cancel(g);
        }
    }
    kova_sl_registration(task, true);
    keel_wait_op_begin_park(&g->op);
    ctx->park_kind = KEEL_SL_PARK_WAIT_OP;
    ctx->park_deadline_ns = 0;
    RT053_HOOK(RT053_H_CHANNEL_LINKED, task, gen);
    return 1;
}

bool kova_sl_channel_finish_atomic(void *task, int64_t *out) {
    keel_task_ctx_t *ctx = keel_sl_current_ctx();
    if (!ctx || ctx->sched_task_view != task || ctx->park_cancel_fn != generated_cancel) return false;
    generated_wait_t *g = ctx->park_cancel_arg;
    kova_io_completion_t *c = g->wake.record;
    int32_t status;
    if (!kova_completion_read(c, &status, NULL)) return false;
    uint64_t ctrl = kova_sl_tc_load(task);
    if (kova_tc_gen(ctrl) != c->wait_generation || kova_tc_inflight(ctrl)) return false;
    if (kova_tc_phase(ctrl) != KOVA_TC_RUNNING &&
        kova_sl_tc_abort_arm(task, c->wait_generation) != KOVA_TC_ABORT_OK) return false;
    if (!g->send && status == KEEL_WAIT_COMPLETED)
        *(out ? out : g->destination) = g->received;
    kova_sl_registration(task, false);
    atomic_store_explicit(&((keel_sl_task_layout_t *)task)->status, status, memory_order_release);
    ctx->park_cancel_fn = NULL;
    ctx->park_cancel_arg = NULL;
    ctx->park_kind = KEEL_SL_PARK_NONE;
    kova_sl_task_set_wait_mode(task, KOVA_WAIT_MODE_LEGACY, 0);
    if (c->sample) kova_sl_sample_end(task, true);
    kova_channel_completion_finish(&g->op);
    return true;
}
