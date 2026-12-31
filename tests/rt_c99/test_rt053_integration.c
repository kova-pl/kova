#include "rt053_fixture.h"
#include "rt_latency.h"
#include "rt_sched_mail.h"
#include "rt_sched_precise.h"
#undef NDEBUG
#include <assert.h>

extern keel_sl_sched_t* kova_sl_attach(keel_ws_sched_t*, size_t);
extern void* kova_sl_sched_reg_acquire(uintptr_t, void**);
extern void kova_sl_sched_reg_release(void*);
extern bool kova_rg_bind_current(uint64_t, uint64_t);
extern bool kova_rg_set_limit(uint64_t, uint64_t, uint32_t, uint64_t);
extern uint64_t kova_sl_pressure_depth(void*, uint64_t*, uint64_t*);

enum { TASKS = 12 };
static kova_resource_group_handle_t group;
static keel_offload_pool_t* offload;
static kova_latency_snapshot_t stats;
static atomic_uint finished, observed;

static void capture(void* frame, const kova_latency_sample_t* s) {
    if (s->source != KOVA_COMPLETION_CHANNEL && s->source != KOVA_COMPLETION_TIMER) return;
    assert(frame && (s->valid_mask & 0xc3) == 0xc3);
    assert(s->t[7] >= s->t[1] && s->t[1] >= s->t[0]);
    if (s->source == KOVA_COMPLETION_CHANNEL) assert(s->t[7] >= s->t[2] && s->t[2] >= s->t[1]);
    atomic_fetch_add(&observed, 1);
}

typedef struct {
    keel_coro_frame_hdr_t frame;
    keel_mpmc_chan_t* channel;
    _Atomic(void*) task;
    uint64_t deadline;
    int64_t message, result;
    int32_t status;
    unsigned step;
} request_t;

static int64_t compute(void* arg) {
    request_t* r = arg;
    return r->message + 1;
}

static int32_t poll_request(keel_coro_frame_hdr_t* frame, keel_task_ctx_t* ctx) {
    request_t* r = (void*)frame;
    switch (r->step++) {
    case 0:
        assert(kova_rg_bind_current(group.id, group.generation));
        assert(keel_sl_chan_recv_arm((intptr_t)r->channel, (intptr_t)&r->message) == KEEL_SL_PENDING);
        atomic_store(&r->task, ctx->sched_task_view);
        return KEEL_POLL_PENDING;
    case 1: {
        kova_task_sched_sidecar_t* hot = kova_sched_sidecar(ctx->sched_task_view);
        assert(hot && hot->group->id == group.id && hot->last_worker == kova_sched_active_worker()->index);
        assert(keel_sl_last_status() == KEEL_WAIT_OK && r->message == 41);
        r->deadline = keel_monotonic_now_ns() + 5000000;
        return keel_sl_park_commit(ctx, KEEL_SL_PARK_TIMER, r->deadline, NULL, NULL);
    }
    case 2:
        assert(keel_monotonic_now_ns() >= r->deadline);
        assert(keel_sl_offload_run_init(ctx, offload, compute, r, NULL, &r->result, &r->status));
        return KEEL_POLL_TAILCALL;
    default:
        assert(r->step == 4 && r->status == KEEL_IO_OK && r->result == 42);
        atomic_fetch_add(&finished, 1);
        return KEEL_POLL_READY;
    }
}

static keel_coro_frame_hdr_t* init(keel_task_ctx_t* ctx, void* arg, void* out) {
    request_t* r = arg;
    keel_coro_frame_link(ctx, &r->frame, poll_request, NULL, "rt053.mixed", sizeof(*r), 0);
    return &r->frame;
}

static uint64_t count(unsigned source, unsigned metric) {
    uint64_t n = 0;
    for (unsigned i = 0; i < KOVA_LATENCY_BINS; ++i) n += stats.bins[source-1][metric][i];
    return n;
}

typedef struct {
    keel_coro_frame_hdr_t frame;
    keel_cancel_state_t cancel;
    int32_t result;
} sleep_probe_t;

static int32_t sleep_poll(keel_coro_frame_hdr_t* frame, keel_task_ctx_t* ctx) {
    sleep_probe_t* p = (void*)frame;
    if (!frame->state++) {
        keel_cancel_init(&p->cancel, NULL, keel_monotonic_now_ns()+50000000);
        assert(keel_sl_reactor_sleep_init(ctx, NULL, 60000000000ULL, &p->cancel, &p->result));
        return KEEL_POLL_TAILCALL;
    }
    if (frame->state == 2) {
        assert(p->result == KEEL_IO_WOULD_BLOCK);
        assert(keel_sl_reactor_sleep_init(ctx, NULL, 2000000, NULL, &p->result));
        return KEEL_POLL_TAILCALL;
    }
    assert(p->result == KEEL_IO_OK);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* sleep_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    keel_coro_frame_link(ctx, arg, sleep_poll, NULL, "rt053.deadline", sizeof(sleep_probe_t), 0);
    return arg;
}

static kova_tw_entry_t blockers[KOVA_PRECISE_DEFAULT_CAPACITY];

static int32_t fallback_poll(keel_coro_frame_hdr_t* frame, keel_task_ctx_t* ctx) {
    ws_worker_t* w = kova_sched_active_worker();
    bool precise = kova_pal_timer_capability() == KOVA_NANOSECOND_WAIT;
    if (!frame->state++) {
        if (precise) {
            uint64_t now = keel_monotonic_now_ns();
            assert(w->precise.capacity == KOVA_PRECISE_DEFAULT_CAPACITY);
            for (unsigned i = 0; i < w->precise.capacity; ++i) {
                kova_precise_ticket_t ticket;
                assert(!kova_precise_arm(w, blockers+i, now+60000000000ULL, now, false, &ticket));
            }
        }
        return keel_sl_park_commit(ctx, KEEL_SL_PARK_TIMER, keel_monotonic_now_ns()+2000000,
                                   NULL, NULL);
    }
    if (precise) assert(w->precise.rejected == 1);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* fallback_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    keel_coro_frame_link(ctx, arg, fallback_poll, NULL, "rt053.fallback",
                         sizeof(keel_coro_frame_hdr_t), 0);
    return arg;
}

static void wheel_fallback(void) {
    keel_ws_sched_t* pool = keel_ws_sched_create(1, 8);
    assert(pool);
    keel_sl_sched_t* sl = kova_sl_attach(pool, 8);
    kova_worker_diag_t* diag = kova_worker_latency(pool->ready.workers);
    keel_coro_frame_hdr_t frame = {0};
    assert(sl && kova_latency_configure(diag, 0));
    assert(!keel_sl_sched_spawn_frame(sl, fallback_init, &frame, NULL));
    assert(keel_sl_sched_wait_idle(sl, keel_monotonic_now_ns()+5000000000ULL));
    assert(kova_latency_snapshot(diag, &stats, true));
    assert(stats.samples == 1 && !stats.dropped && !stats.clock_errors);
    assert(count(KOVA_COMPLETION_TIMER, KOVA_LAT_DETECTION) == 1);
    /* Atomic sleeps have no separate settlement or result. */
    for (unsigned m = KOVA_LAT_QUEUE; m < KOVA_LAT_METRICS; ++m)
        assert(count(KOVA_COMPLETION_TIMER, m) == 1);
    stats = (kova_latency_snapshot_t){0};
    sleep_probe_t probe = {0};
    assert(!keel_sl_sched_spawn_frame(sl, sleep_init, &probe, NULL));
    assert(keel_sl_sched_wait_idle(sl, keel_monotonic_now_ns()+5000000000ULL));
    assert(kova_latency_snapshot(diag, &stats, true));
    assert(stats.samples == 2 && !stats.dropped && !stats.clock_errors);
    assert(count(KOVA_COMPLETION_DEADLINE, KOVA_LAT_INTERNAL) == 1);
    assert(!count(KOVA_COMPLETION_DEADLINE, KOVA_LAT_END_TO_END));
    assert(count(KOVA_COMPLETION_TIMER, KOVA_LAT_END_TO_END) == 1);
    assert(count(KOVA_COMPLETION_TIMER, KOVA_LAT_DETECTION) == 1);
    keel_sl_sched_destroy(sl);
    keel_ws_sched_destroy(pool);
}

#ifdef KOVA_RT_TEST_HOOKS
static void delay_delivery(rt053_hook_t point, void* target, uint64_t generation) {
    if (point != RT053_H_CHANNEL_DELIVER) return;
    uint64_t until = keel_monotonic_now_ns() + 1000000;
    while (keel_monotonic_now_ns() < until) keel_wait_spin_yield();
}
#endif

int main(void) {
#ifdef KOVA_RT_TEST_HOOKS
    rt053_set_hook(delay_delivery);
#endif
    request_t requests[TASKS] = {0};
    keel_ws_sched_t* pool = keel_ws_sched_create(2, TASKS);
    assert(pool);
    keel_sl_sched_t* sl = kova_sl_attach(pool, TASKS);
    kova_offload_limits_t limits = {2, TASKS, TASKS, 65536, 5000000000};
    offload = kova_offload_pool_create_with_limits(&limits);
    assert(sl && offload);
    kova_resource_group_config_t cfg = {.weight = 1024, .max_parallelism = 2,
        .cpu_rate_ns = UINT64_MAX, .deadline_rate_ns = UINT64_MAX};
    void* raw;
    void* pin = kova_sl_sched_reg_acquire((uintptr_t)sl, &raw);
    assert(pin && raw);
    assert(!kova_rg_create(raw, 0, 0, &cfg, &group));
    assert(kova_rg_set_limit(group.id, group.generation, KOVA_RES_LIVE_TASK, TASKS));
    for (unsigned i = 0; i < 2; ++i) {
        kova_worker_diag_t* diag = kova_worker_latency(pool->ready.workers + i);
        kova_latency_observe(diag, capture);
        assert(kova_latency_configure(diag, 0));
    }
    uint64_t limit = keel_monotonic_now_ns() + UINT64_C(10000000000);
    for (unsigned i = 0; i < TASKS; ++i) {
        requests[i].channel = keel_mpmc_chan_create(1);
        assert(requests[i].channel && !keel_sl_sched_spawn_frame(sl, init, requests+i, NULL));
    }
    uint64_t held, registered;
    while (kova_sl_pressure_depth(raw, &held, &registered) != TASKS) {
        assert(keel_monotonic_now_ns() < limit);
        keel_wait_spin_yield();
    }
    assert(!held && registered == TASKS);
    assert(!kova_rg_set_limit(group.id, group.generation, KOVA_RES_LIVE_TASK, TASKS - 1));
    for (unsigned i = 0; i < TASKS; ++i) {
        assert(atomic_load(&requests[i].task));
        assert(keel_mpmc_chan_try_send(requests[i].channel, 41));
    }
    assert(keel_sl_sched_wait_idle(sl, limit) && atomic_load(&finished) == TASKS);
    assert(!kova_sl_pressure_depth(raw, &held, &registered) && !held && !registered);
    kova_sl_sched_reg_release(pin);
    keel_sl_sched_destroy(sl);
    keel_offload_pool_destroy(offload);
    for (unsigned i = 0; i < TASKS; ++i) {
        keel_mpmc_chan_close(requests[i].channel);
        keel_mpmc_chan_destroy(requests[i].channel);
    }
    uint64_t published = 0;
    for (unsigned i = 0; i < 2; ++i) {
        ws_worker_t* w = pool->ready.workers + i;
        assert(!atomic_load(&w->completion_inbox.depth));
        assert(w->completion_inbox.published == w->completion_inbox.consumed);
        published += w->completion_inbox.published;
        assert(kova_latency_snapshot(kova_worker_latency(w), &stats, true));
    }
    assert(published >= TASKS && !stats.clock_errors && !stats.dropped);
    assert(stats.samples == 3 * TASKS && observed == 2 * TASKS);
#ifdef KOVA_RT_TEST_HOOKS
    rt053_set_hook(NULL);
    for (unsigned i = 0; i < kova_latency_bin(1000000); ++i)
        assert(!stats.bins[KOVA_COMPLETION_CHANNEL-1][KOVA_LAT_PUBLICATION][i]);
#endif
    for (unsigned m = 0; m < KOVA_LAT_METRICS; ++m) assert(count(KOVA_COMPLETION_CHANNEL, m) == TASKS);
    assert(count(KOVA_COMPLETION_TIMER, KOVA_LAT_END_TO_END) == TASKS);
    assert(count(KOVA_COMPLETION_OFFLOAD, KOVA_LAT_END_TO_END) == TASKS);
    keel_ws_sched_destroy(pool);
    kova_resource_group_snapshot_t snapshot;
    assert(kova_rg_snapshot(group.id, group.generation, &snapshot));
    assert(!snapshot.running && !snapshot.runnable && !snapshot.parked && !snapshot.frame_bytes_live);
    assert(!snapshot.inflight_io && !snapshot.pending_reclaim);
    assert(kova_rg_set_limit(group.id, group.generation, KOVA_RES_LIVE_TASK, 0));
    kova_rg_release(group.id, group.generation);
    stats = (kova_latency_snapshot_t){0};
    wheel_fallback();
    return 0;
}
