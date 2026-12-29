#include "rt_sched_sysmon.h"
#include <stdlib.h>

#define CHECK(x) do { if (!(x)) abort(); } while (0)

static void check_depth(void* arg) {
    kova_carrier_progress_t* p = arg;
    uint64_t gen = atomic_load(&p->generation);
    CHECK(gen && !(gen & 1) && atomic_load(&p->dispatch_started_ns));
    CHECK(atomic_load(&p->execution_state) == KOVA_CARRIER_RUNNING);
    kova_sched_blocking_enter();
    kova_sched_blocking_enter();
    CHECK(atomic_load(&p->blocking_depth) == 2);
    kova_sched_blocking_leave();
    CHECK(atomic_load(&p->execution_state) == KOVA_CARRIER_BLOCKED);
    kova_sched_blocking_leave();
    CHECK(!atomic_load(&p->blocking_depth) && atomic_load(&p->generation) == gen + 8);
}

int main(void) {
    keel_ws_sched_t* pool = kova_ws_create_with_options(1, 2,
        &(keel_sched_options_t){.compensation_limit = UINT32_MAX});
    CHECK(pool && pool->ready.sysmon->limit == 1);
    kova_carrier_progress_t* p = pool->ready.sysmon->carriers;
    CHECK(keel_ws_sched_spawn(pool, check_depth, p) == KEEL_SPAWN_OK);
    CHECK(keel_ws_sched_wait_idle(pool, keel_monotonic_now_ns() + 1000000000));
    uint64_t until = keel_monotonic_now_ns() + 1000000000;
    while (atomic_load(&p->execution_state) != KOVA_CARRIER_IDLE) CHECK(keel_monotonic_now_ns() < until);
    keel_ws_sched_destroy(pool);
    pool = keel_ws_sched_create(1, 2);
    CHECK(pool && !pool->ready.sysmon);
    keel_ws_sched_destroy(pool);
    return 0;
}
