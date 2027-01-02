#include "rt053_fixture.h"
#include "rt_latency.h"
#include "rt_sched_mail.h"
#include "rt_sched_precise.h"
#include "rt_sched_tpc.h"
#undef NDEBUG
#include <assert.h>

enum { N = 64 };
static keel_ws_sched_t* pool;
static kova_tpc_group_t* tpc;
static atomic_uint ready, admitted, ran, deliveries, reclaimed, drops;
static atomic_bool go, retired;
static atomic_uint lane_admitted[KOVA_TPC_LANES], lane_done[KOVA_TPC_LANES];
static keel_sl_task_layout_t messages[N+1];
static kova_tw_entry_t timers[N], ordinary[N];
static _Atomic(kova_latency_sample_t*) transfer;
static kova_latency_snapshot_t totals;

static void barrier(void) {
    atomic_fetch_add(&ready, 1);
    while (!atomic_load(&go)) keel_wait_spin_yield();
}

static void child(void* arg) { atomic_fetch_add(&ran, 1); }

static void spawn(void* arg) {
    barrier();
    for (int i = 0; i < N; ++i) {
        int rc = keel_ws_sched_spawn(pool, child, NULL);
        if (!rc) atomic_fetch_add(&admitted, 1);
        else assert(rc == KEEL_SPAWN_SHUTTING_DOWN || rc == KEEL_SPAWN_OVERLOADED);
    }
}

static void receive(void* arg) {
    keel_sl_task_layout_t* task = arg;
    assert(!atomic_exchange(&task->run.state, 1));
    atomic_fetch_add(&deliveries, 1);
}

static void inbox(void* arg) {
    barrier();
    for (int i = 0; i < N; ++i) assert(kova_completion_route(&pool->ready, messages+i));
}

static void reclaim(kova_tw_entry_t* e, void* arg) {
    assert(atomic_load(&e->state) == KOVA_TW_STATE_CANCELED);
    atomic_fetch_add(&reclaimed, 1);
}

static void arm(void* arg) {
    barrier();
    for (int i = 0; i < N; ++i) {
        ws_worker_t* w = &pool->ready.workers[i % 2];
        timers[i].on_reclaim = reclaim;
        uint64_t now = keel_monotonic_now_ns();
        kova_precise_ticket_t t;
        uint64_t deadline = now + UINT64_C(60000000000);
        /* Exercise the ordinary drain on every host, including CI machines
         * with a nanosecond PAL. Rejected precise entries remain unowned. */
        ordinary[i].on_reclaim = reclaim;
        kova_ws_timer_wheel_schedule_remote(pool, w->index, ordinary+i, deadline);
        if (i % 3 == 0) assert(kova_timer_wheel_cancel(ordinary+i));
        int rc = kova_precise_arm(w, timers+i, deadline, now, true, &t);
        if (kova_pal_timer_capability() != KOVA_NANOSECOND_WAIT) {
            assert(rc == KEEL_IO_OTHER && !atomic_load(&timers[i].state));
            continue;
        }
        assert(rc == KEEL_IO_OK);
        if (i % 3 == 0) assert(kova_precise_cancel(w, t));
    }
}

static void consume_lane(void* arg) {
    atomic_fetch_add(&lane_done[(uintptr_t)arg], 1);
}

static void mail(void* arg) {
    barrier();
    for (unsigned i = 0; i < N; ++i) {
        for (uintptr_t lane = 0; lane < KOVA_TPC_LANES; ++lane) {
            int rc = kova_tpc_send_lane(tpc, 0, lane, consume_lane, consume_lane, (void*)lane);
            if (!rc) atomic_fetch_add(&lane_admitted[lane], 1);
            else assert(rc == KOVA_TPC_FULL || rc == KOVA_TPC_CLOSED);
        }
    }
}

static int64_t blocking(void* arg) {
    barrier();
    assert(kova_completion_route(&pool->ready, messages+N));
    return 42;
}

static void drop(void* arg) { atomic_fetch_add(&drops, 1); }

static void send_sample(void* arg) {
    kova_worker_diag_t* d = kova_worker_latency(kova_sched_active_worker());
    kova_latency_sample_t* s = kova_latency_begin(d, KOVA_COMPLETION_FD, 42, 33);
    assert(s);
    kova_latency_stamp(s, KOVA_T0_ARRIVAL, 1);
    kova_latency_stamp(s, KOVA_T1_OBSERVED, 3);
    atomic_store_explicit(&transfer, s, memory_order_release);
}

static void finish_sample(void* arg) {
    kova_latency_sample_t* s;
    while (!(s = atomic_load_explicit(&transfer, memory_order_acquire))) keel_wait_spin_yield();
    assert(s->generation == 33 && s->task_id == 42 && s->t[1] == 3);
    while (!atomic_load(&retired)) keel_wait_spin_yield();
    kova_latency_stamp(s, KOVA_T7_RESUMED, 17);
    kova_latency_finish(s, true);
}

int main(void) {
    pool = keel_ws_sched_create(2, 8);
    tpc = kova_tpc_start(1, 16, false);
    assert(pool && tpc);
    pool->ready.poll = receive;
    kova_worker_diag_t* diagnostics[2];
    for (int i = 0; i < 2; ++i) {
        diagnostics[i] = kova_worker_latency(pool->ready.workers+i);
        kova_latency_retain(diagnostics[i]);
        assert(kova_latency_configure(diagnostics[i], 0));
    }
    for (uintptr_t lane = 0; lane < KOVA_TPC_LANES; ++lane) {
        assert(!kova_tpc_send_lane(tpc, 0, lane, consume_lane, consume_lane, (void*)lane));
        atomic_fetch_add(&lane_admitted[lane], 1);
    }
    assert(!keel_ws_sched_spawn(pool, send_sample, NULL));
    assert(!keel_ws_sched_spawn(pool, spawn, NULL));
    keel_os_thread_t threads[5];
    keel_coro_fn_t entries[] = {spawn, arm, inbox, mail, finish_sample};
    for (int i = 0; i < 5; ++i) assert(keel_os_thread_start(threads+i, entries[i], NULL));

    kova_offload_limits_t limits = {1, 1, 1, 4096, UINT64_C(30000000000)};
    keel_offload_pool_t* jobs = kova_offload_pool_create_with_limits(&limits);
    kova_io_completion_t c;
    rt053_completion_init(&c, 1, 7, 2);
    void* job;
    assert(jobs && kova_offload_submit_sized(jobs, blocking, &c, NULL, true, UINT64_MAX, 0,
                                             drop, NULL, &c, &job) == KEEL_IO_LIMIT_EXCEEDED && !job);
    assert(!kova_offload_submit_sized(jobs, blocking, &c, NULL, true, 3500, 0,
                                             drop, NULL, &c, &job));
    uint64_t deadline = keel_monotonic_now_ns() + UINT64_C(10000000000);
    while (atomic_load(&ready) != 6 || !atomic_load(&transfer)) {
        assert(keel_monotonic_now_ns() < deadline);
        keel_wait_spin_yield();
    }
    // Race admission close with both spawners and already accepted deliveries.
    // Destruction follows the last borrow, as required by the pool APIs.
    atomic_store(&go, true);
    keel_ws_sched_begin_drain(pool);
    kova_tpc_cancel_pending(tpc);
    assert(keel_ws_sched_spawn(pool, child, NULL) == KEEL_SPAWN_SHUTTING_DOWN);
    for (int i = 0; i < 4; ++i) keel_os_thread_join(threads[i]);
    assert(kova_tpc_join(tpc));
    for (uintptr_t lane = 0; lane < KOVA_TPC_LANES; ++lane) {
        assert(lane_admitted[lane] == lane_done[lane]);
        assert(kova_tpc_send_lane(tpc, 0, lane, consume_lane, NULL, NULL) == KOVA_TPC_CLOSED);
    }
    kova_tpc_destroy(tpc);
    int32_t status;
    int64_t result;
    while (!kova_offload_poll_async(job, &status, &result)) {
        assert(keel_monotonic_now_ns() < deadline);
        keel_wait_spin_yield();
    }
    assert(!status && result == 42);
    kova_offload_release_async(job);
    keel_offload_pool_destroy(jobs);
    assert(drops == 1 && c.refs == 1);
    completion_release(&c);
    assert(!c.refs && c.phase == KOVA_IO_RETIRED);

    while (atomic_load(&deliveries) != N+1) {
        assert(keel_monotonic_now_ns() < deadline);
        keel_wait_spin_yield();
    }
    assert(keel_ws_sched_wait_idle(pool, deadline));
    keel_quiescence_t q = keel_ws_sched_why_not_quiescent(pool, NULL, 0);
    assert(q.state == KEEL_SCHED_QUIESCENT && !q.active_tasks && !q.in_flight_wakes);
    keel_task_stats_t stats = keel_ws_sched_stats(pool);
    assert(admitted == ran && stats.completed_total == 2 + ran && stats.spawned_total == stats.completed_total);
    for (int i = 0; i < 2; ++i) assert(!pool->ready.workers[i].completion_inbox.depth);
    keel_ws_sched_destroy(pool);
    assert(reclaimed == (kova_pal_timer_capability() == KOVA_NANOSECOND_WAIT ? 2*N : N));
    atomic_store(&retired, true);
    keel_os_thread_join(threads[4]);
    for (int i = 0; i < 2; ++i) {
        assert(kova_latency_snapshot(diagnostics[i], &totals, true));
        kova_latency_release(diagnostics[i]);
    }
    assert(totals.samples == 1 && !totals.dropped && !totals.clock_errors);
    assert(totals.bins[KOVA_COMPLETION_FD-1][KOVA_LAT_INTERNAL][kova_latency_bin(14)] == 1);
    return 0;
}
