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

static keel_coro_frame_hdr_t *count_frame_init(keel_task_ctx_t *ctx, void *arg, void *out) {
    (void)ctx;
    (void)out;
    _Atomic int *started = arg;
    atomic_fetch_add(started, 1);
    return NULL;
}

static void frame_closed_manager(void) {
    int64_t manager = keel_vthread_isolated_create(1, 2);
    assert(manager > 0);
    _Atomic int started = 0;
    keel_vthread_close(manager);
    assert(keel_vthread_spawn_stackless_frame(manager, count_frame_init, &started, NULL) ==
           KEEL_SPAWN_SHUTTING_DOWN);
    assert(keel_vthread_spawn_stackless_frame(manager, NULL, &started, NULL) ==
           KEEL_SPAWN_SHUTTING_DOWN);
    assert(keel_vthread_join_cleanup(manager, 0) == 0);
    assert(atomic_load(&started) == 0);
    assert(keel_vthread_active(manager) == 0);
    assert(keel_vthread_destroy_checked(manager) == 0);
}

typedef struct {
    int64_t manager;
    _Atomic int ready;
    _Atomic int go;
    _Atomic int submitted;
    _Atomic int started;
} frame_race_ctx;

static keel_coro_frame_hdr_t *race_frame_init(keel_task_ctx_t *ctx, void *arg, void *out) {
    (void)ctx;
    (void)out;
    frame_race_ctx *rc = arg;
    atomic_fetch_add(&rc->started, 1);
    return NULL;
}

static void *frame_submitter(void *arg) {
    frame_race_ctx *rc = arg;
    atomic_fetch_add(&rc->ready, 1);
    while (!atomic_load(&rc->go)) sched_yield();
    for (int i = 0; i < 64; ++i) {
        int32_t st = keel_vthread_spawn_stackless_frame(rc->manager, race_frame_init, rc, NULL);
        if (st == KEEL_SPAWN_OK) {
            atomic_fetch_add(&rc->submitted, 1);
        } else {
            assert(st == KEEL_SPAWN_SHUTTING_DOWN);
            break;
        }
        if ((i & 3) == 3) sched_yield();
    }
    return NULL;
}

static void frame_close_race(int round) {
    frame_race_ctx rc = { .manager = keel_vthread_isolated_create(2, 0) };
    assert(rc.manager > 0);
    pthread_t t1, t2;
    assert(!pthread_create(&t1, NULL, frame_submitter, &rc));
    assert(!pthread_create(&t2, NULL, frame_submitter, &rc));
    while (atomic_load(&rc.ready) < 2) sched_yield();
    atomic_store(&rc.go, 1);
    for (int y = 0; y < (round & 7); ++y) sched_yield();
    if ((round & 1) == 0) keel_vthread_close(rc.manager);
    assert(keel_vthread_join_cleanup(rc.manager, 0) == 0);
    // Every admitted frame must already be drained before join_cleanup returns.
    int started_at_drain = atomic_load(&rc.started);
    assert(keel_vthread_active(rc.manager) == 0);
    assert(!pthread_join(t1, NULL));
    assert(!pthread_join(t2, NULL));
    int submitted = atomic_load(&rc.submitted);
    int started_after = atomic_load(&rc.started);
    assert(started_at_drain == submitted);
    assert(started_after == started_at_drain);
    assert(keel_vthread_active(rc.manager) == 0);
    assert(keel_vthread_join_cleanup(rc.manager, 1) == 0);
    assert(keel_vthread_destroy_checked(rc.manager) == 0);
}

#ifdef R21_WRAP_ALLOC
extern void *__real_kova_sl_sched_alloc(size_t bytes, size_t workers);
static _Atomic int g_fail_next_sl_sched_alloc = 0;

void *__wrap_kova_sl_sched_alloc(size_t bytes, size_t workers) {
    if (atomic_exchange(&g_fail_next_sl_sched_alloc, 0)) {
        return NULL;
    }
    return __real_kova_sl_sched_alloc(bytes, workers);
}

static void frame_sched_alloc_oom(void) {
    int64_t manager = keel_vthread_isolated_create(1, 2);
    assert(manager > 0);
    _Atomic int started = 0;
    atomic_store(&g_fail_next_sl_sched_alloc, 1);
    assert(keel_vthread_spawn_stackless_frame(manager, count_frame_init, &started, NULL) ==
           KEEL_SPAWN_OVERLOADED);
    assert(atomic_load(&g_fail_next_sl_sched_alloc) == 0);
    assert(atomic_load(&started) == 0);
    // Clearing the injected fault leaves the manager usable.
    assert(keel_vthread_spawn_stackless_frame(manager, count_frame_init, &started, NULL) ==
           KEEL_SPAWN_OK);
    assert(keel_vthread_join_cleanup(manager, 0) == 0);
    assert(atomic_load(&started) == 1);
    assert(keel_vthread_active(manager) == 0);
    assert(keel_vthread_destroy_checked(manager) == 0);
}
#endif

int main(void) {
    for (int i = 0; i < 20; ++i) {
        checked_retirement(0);
        checked_retirement(2);
        for (int lane = 0; lane < 3; ++lane) timeout_and_retry(lane);
        unresolved_permit();
        frame_closed_manager();
        frame_close_race(i);
    }
#ifdef R21_WRAP_ALLOC
    frame_sched_alloc_oom();
#endif
    return 0;
}
