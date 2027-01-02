#include "rt_sched_sysmon.h"

#include <stdio.h>
#include <stdlib.h>
#if !defined(_WIN32)
#include <unistd.h>
#endif

#define CHECK(x) do { if (!(x)) { fprintf(stderr, "failed line %d\n", __LINE__); abort(); } } while (0)
void kova_ws_submit(keel_ws_sched_t*, keel_sl_task_layout_t*, bool);

static keel_ws_sched_t* pool;
static atomic_bool blocked, released;
static atomic_uint seen[5], batches;

static uint32_t batch_limit(void* ctx, const keel_sched_batch_view_t* view) {
    (void)ctx;
    CHECK(view->worker_count == 1 && view->worker == 0 && view->available == 1);
    atomic_fetch_add(&batches, 1);
    return 1;
}
static keel_sl_task_layout_t direct, mail, pinned;
#if !defined(_WIN32)
static int channel[2];
#endif

static void mark(unsigned index) {
    CHECK(atomic_fetch_add(&seen[index], 1) == 0);
}

static void poll_task(void* arg) {
    if (arg == &pinned) {
        CHECK(kova_sched_active_worker() == &pool->ready.workers[0]);
        CHECK(atomic_load(&released));
        mark(4);
    } else {
        CHECK(kova_running_spare);
        CHECK(arg == &direct || arg == &mail);
        mark(arg == &direct ? 0 : 1);
    }
}

static void sentinel(void* arg) {
    CHECK(kova_running_spare);
    kova_carrier_progress_t* progress = &kova_running_spare->progress;
    CHECK(atomic_load(&progress->generation) && atomic_load(&progress->dispatch_started_ns));
    CHECK(atomic_load(&progress->execution_state) == KOVA_CARRIER_RUNNING);
    CHECK(atomic_load(&pool->ready.sysmon->carriers[0].execution_state) == KOVA_CARRIER_RUNNING);
    mark((unsigned)(uintptr_t)arg);
}

static void block(void* arg) {
    (void)arg;
    kova_ws_submit(pool, &direct, true);
    CHECK(keel_ws_sched_spawn(pool, sentinel, (void*)2) == KEEL_SPAWN_OK);
    pinned.run.pin = (uintptr_t)kova_sched_active_worker();
    kova_ws_submit(pool, &pinned, false);
    atomic_store(&blocked, true);
#if !defined(_WIN32)
    char byte;
    CHECK(read(channel[0], &byte, 1) == 1);
#else
    while (!atomic_load(&released)) Sleep(1);
#endif
}

int main(void) {
#if !defined(_WIN32)
    CHECK(pipe(channel) == 0);
#endif
    keel_sched_policy_t policy = {.abi_version = 1, .struct_size = sizeof(policy),
                                  .batch_limit = batch_limit};
    pool = kova_ws_create_with_options(1, 8, &(keel_sched_options_t){
        .compensation_limit = 4, .policy = &policy});
    CHECK(pool);
    pool->ready.poll = poll_task;
    CHECK(keel_ws_sched_spawn(pool, block, NULL) == KEEL_SPAWN_OK);
    uint64_t start = keel_monotonic_now_ns();
    while (!atomic_load(&blocked)) CHECK(keel_monotonic_now_ns() - start < 1000000000);
    kova_ws_submit(pool, &mail, false);
    CHECK(keel_ws_sched_spawn(pool, sentinel, (void*)3) == KEEL_SPAWN_OK);
    for (unsigned i = 0; i < 4; ++i)
        while (!atomic_load(&seen[i])) CHECK(keel_monotonic_now_ns() - start < 1000000000);
    fprintf(stderr, "evacuation ns %llu\n", (unsigned long long)(keel_monotonic_now_ns() - start));
    CHECK(!atomic_load(&seen[4]) && atomic_load(&batches) == 1);
    CHECK(atomic_load(&pool->ready.sysmon->suspected));
    atomic_store(&released, true);
#if !defined(_WIN32)
    CHECK(write(channel[1], "x", 1) == 1);
#endif
    while (!atomic_load(&seen[4]) || atomic_load(&pool->ready.sysmon->active))
        CHECK(keel_monotonic_now_ns() - start < 2000000000);
    CHECK(atomic_load(&pool->ready.sysmon->peak) == 1);
    keel_ws_sched_destroy(pool);
#if !defined(_WIN32)
    close(channel[0]);
    close(channel[1]);
#endif
    return 0;
}
