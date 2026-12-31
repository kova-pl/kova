#include "rt_sched_tpc.h"
#undef NDEBUG
#include <assert.h>
#include <stdio.h>

static unsigned calls;
static uint64_t now;
static uint64_t clock_ns(void) { return now; }
static void record(void* payload) {
    ++calls;
    now += (uintptr_t)payload;
}

int main(void) {
    int64_t manager = keel_vthread_local_create(4);
    assert(manager && kova_vthread_next_deadline(manager) == UINT64_MAX);
    assert(!keel_vthread_spawn_native(manager, record, NULL));
    assert(kova_vthread_next_deadline(manager) == 0);
    assert(kova_vthread_pump_until(manager, 32, keel_monotonic_now_ns()) == 0);
    assert(!calls);
    assert(keel_vthread_pump(manager, 1) == 1 && calls == 1);
    assert(kova_vthread_next_deadline(manager) == UINT64_MAX);
    keel_vthread_destroy(manager);

    keel_local_sched_t* owner = keel_local_sched_create(4);
    keel_sched_tpc_t* shard = kova_sched_shard_create(owner, 0);
    assert(shard);
#ifdef KOVA_RT_TEST_HOOKS
    kova_tpc_set_clock(clock_ns);
#endif
    calls = 0;
    now = 1;
    for (unsigned i = 0; i < 70; ++i)
        assert(kova_sched_shard_submit(shard, record, (void*)(uintptr_t)(i < 2 ? 11000 : 0)));
    assert(kova_sched_shard_drive(shard, 1) == 1);
#ifdef KOVA_RT_TEST_HOOKS
    assert(calls == 2);
    assert(kova_sched_shard_drive(shard, 1) == 1);
    assert(calls == 34);
    kova_tpc_set_clock(NULL);
#else
    assert(calls <= 32);
#endif
    kova_sched_shard_close(shard);
    assert(calls == 70);
    kova_tpc_release_endpoint(shard);
    keel_local_sched_destroy(owner);
    puts("manager deadline, legacy pump and bounded mail turns passed");
}
