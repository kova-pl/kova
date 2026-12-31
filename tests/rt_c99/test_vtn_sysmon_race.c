#include "rt_sched_sysmon.h"
#include <stdio.h>
#include <stdlib.h>

#define CHECK(x) do { if (!(x)) { fprintf(stderr, "line %d\n", __LINE__); abort(); } } while (0)
enum { WORKERS = 6, TASKS = 256 };

void kova_ws_submit(keel_ws_sched_t*, keel_sl_task_layout_t*, bool);

static atomic_uint entered, spare_entered, drops;
static atomic_bool release_workers, release_spares, destroying;
static uint64_t until;
static atomic_uint claims[TASKS];
static keel_ws_sched_t* pool;

static void wait_for(atomic_bool* flag) {
    while (!atomic_load(flag)) CHECK(keel_monotonic_now_ns() < until);
}

static void stall(void* arg) {
    keel_sl_task_layout_t* task = arg;
    CHECK((uintptr_t)kova_sched_active_worker() == task->run.pin);
    kova_sched_blocking_enter();
    atomic_fetch_add(&entered, 1);
    wait_for(&release_workers);
    kova_sched_blocking_leave();
}

static void occupy(void* arg) {
    (void)arg;
    if (!kova_running_spare) return;
    atomic_fetch_add(&spare_entered, 1);
    wait_for(&release_spares);
}

static void drop(void* arg) {
    ready_sched_t* sched = *(ready_sched_t**)arg;
    CHECK(sched->stopped && !sched->sysmon && atomic_load(&release_spares));
    CHECK(atomic_fetch_add(&drops, 1) == 0);
}

static void destroy(void* arg) {
    atomic_store(&destroying, true);
    keel_ws_sched_destroy(arg);
}

static void cap(unsigned requested, unsigned expected) {
    atomic_store(&entered, 0);
    atomic_store(&spare_entered, 0);
    atomic_store(&release_workers, false);
    atomic_store(&release_spares, false);
    atomic_store(&drops, 0);
    atomic_store(&destroying, false);
    ready_sched_t* sched = NULL;
    keel_sched_policy_t policy = {.abi_version = 1, .struct_size = sizeof(policy),
                                  .context = &sched, .destroy_context = drop};
    keel_sched_options_t options = {.policy = &policy, .compensation_limit = requested};
    pool = kova_ws_create_with_options(WORKERS, 32, &options);
    CHECK(pool);
    sched = &pool->ready;
    until = keel_monotonic_now_ns() + 4000000000;
    /* Ordinary injected blockers could themselves be taken by a spare
     * before the final owner starts. Occupy each physical owner explicitly. */
    keel_sl_task_layout_t tasks[WORKERS] = {0};
    sched->poll = stall;
    for (unsigned i = 0; i < WORKERS; ++i) {
        tasks[i].run.pin = (uintptr_t)&sched->workers[i];
        kova_ws_submit(pool, &tasks[i], false);
    }
    while (atomic_load(&entered) < WORKERS) CHECK(keel_monotonic_now_ns() < until);
    for (unsigned i = 0; i < WORKERS; ++i)
        CHECK(!keel_ws_sched_spawn(pool, occupy, NULL));
    while (atomic_load(&spare_entered) < expected || atomic_load(&sched->sysmon->peak) < expected)
        CHECK(keel_monotonic_now_ns() < until);
    CHECK(sched->sysmon->limit == expected && atomic_load(&sched->sysmon->peak) == expected);
    CHECK(atomic_load(&sched->sysmon->marked));
    keel_os_thread_t closer;
    CHECK(keel_os_thread_start(&closer, destroy, pool));
    wait_for(&destroying);
    atomic_store(&release_workers, true);
    CHECK(!atomic_load(&drops));
    atomic_store(&release_spares, true);
    keel_os_thread_join(closer);
    CHECK(atomic_load(&drops) == 1);
}

static void once(void* arg) {
    atomic_uint* claim = arg;
    CHECK(!atomic_fetch_add(claim, 1));
}

static void produce(void* arg) {
    (void)arg;
    for (unsigned i = 0; i < TASKS; ++i)
        CHECK(!keel_ws_sched_spawn(pool, once, &claims[i]));
    kova_sched_blocking_enter();
    while (!atomic_load(&claims[0])) CHECK(keel_monotonic_now_ns() < until);
    kova_sched_blocking_leave();
}

static void unmarked(void* arg) {
    (void)arg;
    atomic_store(&entered, 1);
    wait_for(&release_workers);
}

static void threshold_race(unsigned delay_us, unsigned limit) {
    atomic_store(&entered, 0);
    atomic_store(&release_workers, false);
    until = keel_monotonic_now_ns() + 3000000000;
    pool = kova_ws_create_with_options(1, 2, &(keel_sched_options_t){.compensation_limit = limit});
    CHECK(pool && !keel_ws_sched_spawn(pool, unmarked, NULL));
    while (!atomic_load(&entered)) CHECK(keel_monotonic_now_ns() < until);
    CHECK(!keel_ws_sched_spawn(pool, once, claims));
    uint64_t resume = keel_monotonic_now_ns() + delay_us * 1000;
    while (keel_monotonic_now_ns() < resume) {}
    if (!limit) CHECK(!atomic_load(&claims[0]));
    atomic_store(&release_workers, true);
    keel_ws_sched_destroy(pool);
    CHECK(atomic_exchange(&claims[0], 0) == 1);
}

int main(void) {
    threshold_race(20000, 0);
    for (unsigned i = 0; i < 15; ++i) threshold_race(4500 + 150 * i, 1);
    cap(2, 2);
    cap(UINT32_MAX, 4);
    for (unsigned n = 0; n < 30; ++n) {
        until = keel_monotonic_now_ns() + 3000000000;
        pool = kova_ws_create_with_options(1, TASKS + 1, &(keel_sched_options_t){.compensation_limit = 1});
        CHECK(pool && !keel_ws_sched_spawn(pool, produce, NULL));
        CHECK(keel_ws_sched_wait_idle(pool, until));
        keel_ws_sched_destroy(pool);
        for (unsigned i = 0; i < TASKS; ++i) CHECK(atomic_exchange(&claims[i], 0) == 1);
    }
    return 0;
}
