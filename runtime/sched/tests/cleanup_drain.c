// Link against keel_rt and kova_rt_core. Do not use NDEBUG.
#include "keel/runtime/rt_keel_abi.h"
#include <assert.h>
#include <stdint.h>
#include <sched.h>
#include <pthread.h>
#include <stdatomic.h>

extern uint64_t keel_monotonic_now_ns(void);

static void fail_at_exit(void *arg) {
    int64_t manager = *(int64_t *)arg;
    assert(keel_vthread_destroy_checked(manager) == -1);
    assert(!keel_vthread_report_cleanup_failure(manager, 0));
    assert(keel_vthread_report_cleanup_failure(manager, 42));
    assert(!keel_vthread_report_cleanup_failure(manager, 43));
}

static void checked_retirement(int workers) {
    int64_t manager = workers ? keel_vthread_isolated_create(workers, 1)
                              : keel_vthread_local_create(1);
    assert(manager > 0);
    assert(!keel_vthread_spawn_native(manager, fail_at_exit, &manager));
    // Local execution starts inside destruction, after ordinary lookup stops.
    assert(keel_vthread_destroy_checked(manager) == 42);
    assert(keel_vthread_destroy_checked(manager) == -1);
    assert(!keel_vthread_report_cleanup_failure(manager, 44));
}

typedef struct {
    int64_t manager;
    _Atomic int running, release;
} wait_row;

static void held_cleanup(void *arg) {
    wait_row *row = arg;
    assert(keel_vthread_join_cleanup(row->manager, 0) == -1);
    atomic_store(&row->running, 1);
    while (!atomic_load(&row->release)) sched_yield();
    assert(keel_vthread_report_cleanup_failure(row->manager, 87));
}

static void *held_stackless(void *arg) {
    held_cleanup(arg);
    return NULL;
}

static int64_t held_cpu(int64_t arg) {
    held_cleanup((void *)(intptr_t)arg);
    return 0;
}

static void *offload(void *arg) {
    wait_row *row = arg;
    assert(!keel_vthread_offload_cpu(row->manager, held_cpu, (int64_t)(intptr_t)row));
    return NULL;
}

static void *observe(void *arg) {
    wait_row *row = arg;
    keel_vthread_close(row->manager);
    assert(keel_vthread_join_cleanup(row->manager, 0) == 87);
    return NULL;
}

static void timeout_and_retry(int lane) {
    wait_row row = { .manager = keel_vthread_isolated_create(1, 2) };
    assert(row.manager > 0);
    pthread_t job, reader;
    if (lane == 0) assert(!keel_vthread_spawn_native(row.manager, held_cleanup, &row));
    if (lane == 1) assert(!keel_vthread_spawn_stackless(row.manager, held_stackless, &row));
    if (lane == 2) assert(!pthread_create(&job, NULL, offload, &row));
    while (!atomic_load(&row.running)) sched_yield();
    assert(keel_vthread_join_cleanup(row.manager, (int64_t)keel_monotonic_now_ns() + 2000000) == -2);
    assert(keel_vthread_spawn_native(row.manager, held_cleanup, &row) == 2);
    assert(keel_vthread_spawn_stackless(row.manager, held_stackless, &row) == 2);
    assert(keel_vthread_offload_cpu(row.manager, held_cpu, (int64_t)(intptr_t)&row) == 2);
    assert(!pthread_create(&reader, NULL, observe, &row));
    atomic_store(&row.release, 1);
    observe(&row);
    assert(!pthread_join(reader, NULL));
    if (lane == 2) assert(!pthread_join(job, NULL));
    // Terminal status is stable even for an expired observation deadline.
    assert(keel_vthread_join_cleanup(row.manager, 1) == 87);
    assert(!keel_vthread_report_cleanup_failure(row.manager, 88));
    keel_vthread_destroy(row.manager);
}

static void unresolved_permit(void) {
    int64_t manager = keel_vthread_isolated_create(1, 1);
    int64_t permit = keel_vthread_spawn_prepare(manager, 8, 8);
    assert(permit > 0);
    assert(keel_vthread_join_cleanup(manager, (int64_t)keel_monotonic_now_ns() + 2000000) == -2);
    keel_vthread_spawn_permit_abort(permit);
    assert(!keel_vthread_join_cleanup(manager, 0));
    assert(!keel_vthread_report_cleanup_failure(manager, 22));
    assert(!keel_vthread_destroy_checked(manager));
    assert(keel_vthread_join_cleanup(manager, 0) == -1);
}

int main(void) {
    for (int i = 0; i < 20; ++i) {
        checked_retirement(0);
        checked_retirement(2);
        for (int lane = 0; lane < 3; ++lane) timeout_and_retry(lane);
        unresolved_permit();
    }
}
