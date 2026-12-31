#include "rt_sched_tpc.h"
#undef NDEBUG
#include <assert.h>
#include <stdio.h>

static kova_tpc_group_t* group;
static atomic_bool stalled, resume;
static atomic_uint seen[KOVA_TPC_LANES];

static void run(void* arg) {
    assert(kova_tpc_current_id() == 0);
    atomic_fetch_add(&seen[(uintptr_t)arg], 1);
}

#ifdef KOVA_RT_TEST_HOOKS
static void after_reserve(uint32_t lane) {
    assert(lane == KOVA_TPC_NORMAL);
    atomic_store(&stalled, true);
    while (!atomic_load(&resume)) keel_wait_spin_yield();
}

static void producer(void* unused) {
    kova_tpc_on_reserve(after_reserve);
    assert(kova_tpc_send(group, 0, run, NULL, (void*)KOVA_TPC_NORMAL) == KOVA_TPC_ACCEPTED);
}
#endif

static int send_lane(uint32_t lane) {
    return kova_tpc_send_lane(group, 0, lane, run, NULL, (void*)(uintptr_t)lane);
}

int main(void) {
    group = kova_tpc_start(1, 3, false);
    assert(group);
    assert(send_lane(KOVA_TPC_LANES) == KOVA_TPC_INVALID);
#ifdef KOVA_RT_TEST_HOOKS
    keel_os_thread_t thread;
    assert(keel_os_thread_start(&thread, producer, NULL));
    while (!atomic_load(&stalled)) keel_wait_spin_yield();
    assert(send_lane(KOVA_TPC_NORMAL) == KOVA_TPC_ACCEPTED);
    assert(send_lane(KOVA_TPC_NORMAL) == KOVA_TPC_ACCEPTED);
    assert(send_lane(KOVA_TPC_BACKGROUND) == KOVA_TPC_FULL);
    assert(send_lane(KOVA_TPC_CONTROL) == KOVA_TPC_ACCEPTED);
    assert(send_lane(KOVA_TPC_COMPLETION) == KOVA_TPC_ACCEPTED);
    while (!atomic_load(&seen[KOVA_TPC_CONTROL]) || !atomic_load(&seen[KOVA_TPC_COMPLETION]))
        keel_wait_spin_yield();
    assert(!atomic_load(&seen[KOVA_TPC_NORMAL]));
    kova_tpc_shutdown(group);
    assert(send_lane(KOVA_TPC_CONTROL) == KOVA_TPC_CLOSED);
    atomic_store(&resume, true);
    keel_os_thread_join(thread);
    assert(kova_tpc_join(group));
    assert(atomic_load(&seen[KOVA_TPC_NORMAL]) == 3);
    kova_tpc_destroy(group);
    group = kova_tpc_start(1, 1, false);
    assert(group);
#endif
    assert(send_lane(KOVA_TPC_BACKGROUND) == KOVA_TPC_ACCEPTED);
    assert(kova_tpc_join(group));
    assert(atomic_load(&seen[KOVA_TPC_BACKGROUND]) == 1);
    kova_tpc_destroy(group);
    puts("independent progress, shared capacity, pinned close and background passed");
}
