#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_keel_abi.h"
#include "keel/runtime/rt_sync.h"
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

int main(void) {
    test_backlog(8);
    test_backlog(2048);
    return 0;
}
