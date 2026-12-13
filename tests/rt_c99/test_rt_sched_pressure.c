#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_keel_abi.h"
#include "keel/runtime/rt_sync.h"
#include "keel/runtime/rt_io.h"
#include <stdio.h>
#include <stdlib.h>

#define CHECK(expr) do { if (!(expr)) { \
    fprintf(stderr, "%s:%d: %s\n", __FILE__, __LINE__, #expr); abort(); \
} } while (0)

typedef struct {
    atomic_bool started, release;
    unsigned normal, cleanup;
} backlog_t;

static void hold_worker(void* arg) {
    backlog_t* b = arg;
    atomic_store(&b->started, true);
    while (!atomic_load(&b->release)) keel_wait_spin_yield();
}

static void normal(void* arg) { ++((backlog_t*)arg)->normal; }

static void cleanup(void* arg) {
    backlog_t* b = arg;
    CHECK(keel_vthread_worker_index() == 0); /* No inline fallback. */
    CHECK(!b->normal);
    keel_coro_yield();
    CHECK(!b->normal);
    ++b->cleanup;
}

/* Measure latency in dispatches, independent of host timer resolution. */
static void test_backlog(unsigned depth) {
    backlog_t b = {0};
    keel_ws_sched_t* ws = keel_ws_sched_create(1, depth + 1);
    CHECK(ws);
    keel_ws_sched_set_freeze(ws, true);
    CHECK(keel_ws_sched_spawn(ws, hold_worker, &b) == KEEL_SPAWN_OK);
    while (!atomic_load(&b.started)) keel_wait_spin_yield();
    for (unsigned i = 0; i < depth; ++i)
        CHECK(keel_ws_sched_spawn(ws, normal, &b) == KEEL_SPAWN_OK);
    CHECK(keel_ws_sched_spawn(ws, normal, &b) == KEEL_SPAWN_OVERLOADED);
    for (uint8_t lane = 1; lane < KEEL_ADMISSION_LANES; ++lane)
        keel_ws_sched_run_cleanup(ws, lane, cleanup, &b);
    CHECK(keel_ws_sched_stats(ws).active_tasks == depth + 4);
    atomic_store(&b.release, true);
    CHECK(keel_ws_sched_wait_idle(ws, 0));
    CHECK(b.cleanup == 3 && b.normal == depth);
    CHECK(keel_ws_sched_spawn(ws, normal, &b) == KEEL_SPAWN_OK);
    keel_ws_sched_destroy(ws);
}

enum operation { CHANNEL, SPAWN, IO };
typedef struct {
    backlog_t barrier;
    keel_ws_sched_t* ws;
    enum operation op;
    unsigned iterations, peer_at;
} hot_t;

static void peer(void* arg) {
    hot_t* hot = arg;
    hot->peer_at = hot->iterations;
}

static void busy(void* arg) {
    hot_t* hot = arg;
    hold_worker(&hot->barrier);
    keel_mpmc_chan_t* ch = keel_mpmc_chan_create(2);
    keel_io_loop_t* loop = keel_io_loop_create_simulated();
    keel_iobuf_t* buf = keel_iobuf_alloc(4);
    CHECK(ch && loop && buf);
    for (; hot->iterations < 512; ++hot->iterations) {
        if (hot->op == CHANNEL) {
            int64_t value;
            CHECK(keel_mpmc_chan_send_wait(ch, 42, NULL, 0) == KEEL_WAIT_OK);
            CHECK(keel_mpmc_chan_recv_wait(ch, &value, NULL, 0) == KEEL_WAIT_OK && value == 42);
        } else if (hot->op == SPAWN) {
            /* Admission stays full until the peer gets CPU time. */
            keel_spawn_err_t status = keel_ws_sched_spawn(hot->ws, normal, &hot->barrier);
            CHECK(status == KEEL_SPAWN_OVERLOADED || (hot->peer_at && status == KEEL_SPAWN_OK));
        } else {
            keel_inflight_io_t* io = keel_io_submit_read(loop, -1, &buf, 0);
            keel_io_result_t result = {1, KEEL_IO_OK};
            CHECK(io && keel_io_sim_post_cqe(loop, keel_io_inflight_id(io), result));
            CHECK(keel_io_reap_orphans(loop) == 0); /* Pump the simulated CQ. */
            CHECK(keel_io_await_inflight(io, &result, &buf) == KEEL_IO_OK);
        }
    }
    CHECK(keel_iobuf_free(buf) && keel_io_loop_destroy(loop));
    keel_mpmc_chan_destroy(ch);
}

static void test_budget(enum operation op, bool freeze) {
    hot_t hot = {.ws = keel_ws_sched_create(1, 2), .op = op};
    CHECK(hot.ws);
    keel_ws_sched_set_freeze(hot.ws, freeze);
    CHECK(keel_ws_sched_spawn(hot.ws, busy, &hot) == KEEL_SPAWN_OK);
    while (!atomic_load(&hot.barrier.started)) keel_wait_spin_yield();
    CHECK(keel_ws_sched_spawn(hot.ws, peer, &hot) == KEEL_SPAWN_OK);
    atomic_store(&hot.barrier.release, true);
    CHECK(keel_ws_sched_wait_idle(hot.ws, 0));
    CHECK(hot.peer_at > 0 && hot.peer_at < 128);
    keel_ws_sched_destroy(hot.ws);
}

int main(void) {
    test_budget(CHANNEL, false);
    test_budget(CHANNEL, true);
    test_budget(SPAWN, false);
    test_budget(IO, false);
    test_backlog(8);
    test_backlog(2048);
    return 0;
}
