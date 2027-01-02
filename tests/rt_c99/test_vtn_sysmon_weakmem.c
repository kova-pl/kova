#include "rt_sched_sysmon.h"
#include "rt_sched_mail.h"
#include "rt_sched_idle.h"

#include <stdio.h>
#include <stdlib.h>

#define CHECK(c) do { if (!(c)) { fprintf(stderr, "%s:%d: %s\n", __FILE__, __LINE__, #c); abort(); } } while (0)

keel_sl_sched_t* kova_sl_attach(keel_ws_sched_t* pool, size_t max_tasks);

typedef struct {
    void (*resume)(void*);
    void (*destroy)(void*);
    keel_ws_sched_t* pool;
    ws_worker_t* spare_phys;
    keel_sl_task_layout_t* task_layout;
    atomic_bool pin_tested;
    atomic_bool self_guard_ok;
    atomic_bool pinned_woke;
    unsigned polls;
} sl_probe_t;

static atomic_bool blocked, release;
static uint64_t until;

static void block_owner(void* arg) {
    (void)arg;
    atomic_store_explicit(&blocked, true, memory_order_release);
    while (!atomic_load_explicit(&release, memory_order_acquire)) {
        CHECK(keel_monotonic_now_ns() < until);
    }
}

static void* sl_entry(void* arg) { return arg; }

static void probe_step(void* arg) {
    sl_probe_t* p = arg;
    CHECK(kova_running_spare != NULL);
    CHECK(kova_sched_active_worker() == NULL);

    if (++p->polls == 1) {
        /* 4a: stackless task running on a spare must trip self-join guards. */
        CHECK(kova_ws_runs_here(p->pool));
        CHECK(!keel_ws_sched_wait_idle(p->pool, keel_monotonic_now_ns() + 10000000ULL));
        atomic_store_explicit(&p->self_guard_ok, true, memory_order_release);

        /* Pin once on the spare so spare->pin_count becomes 1. */
        p->spare_phys = kova_running_spare->physical;
        p->task_layout = keel_sl_current_ctx()->sched_task_view;
        keel_sl_pin_current();
        CHECK(keel_sl_yield_arm() == 1);
        return;
    }

    if (p->polls == 2) {
        CHECK(kova_running_spare->pin_count == 1u);
        CHECK(p->task_layout->run.pin == (uintptr_t)p->spare_phys);

        /* 4b: simulate unpin before envelope swap and verify pin_count drops to 0. */
        keel_sl_current_ctx()->pin_worker_tls = 0;
        atomic_store_explicit(&p->pin_tested, true, memory_order_release);
        CHECK(keel_sl_yield_arm() == 1);
        return;
    }

    CHECK(kova_running_spare->pin_count == 0u);
    CHECK(p->task_layout->run.pin == 0u);
    p->resume = NULL;
}

static void wait_for_retirement(keel_ws_sched_t* pool) {
    keel_sched_sysmon_t* monitor = pool->ready.sysmon;
    while (!atomic_load_explicit(&monitor->peak, memory_order_acquire) ||
           atomic_load_explicit(&monitor->active, memory_order_acquire)) {
        CHECK(keel_monotonic_now_ns() < until);
        keel_wait_spin_yield();
    }
}

static void test_spare_guards_and_unpin(void) {
    until = keel_monotonic_now_ns() + 3000000000ULL;
    atomic_store_explicit(&blocked, false, memory_order_release);
    atomic_store_explicit(&release, false, memory_order_release);

    keel_sched_options_t options = {.compensation_limit = 1};
    keel_ws_sched_t* pool = kova_ws_create_with_options(1, 8, &options);
    CHECK(pool);
    keel_sl_sched_t* sl = kova_sl_attach(pool, 8);
    CHECK(sl);

    CHECK(keel_ws_sched_spawn(pool, block_owner, NULL) == KEEL_SPAWN_OK);
    while (!atomic_load_explicit(&blocked, memory_order_acquire)) {
        CHECK(keel_monotonic_now_ns() < until);
        keel_wait_spin_yield();
    }

    sl_probe_t probe = {.resume = probe_step, .pool = pool};
    CHECK(keel_sl_sched_spawn(sl, sl_entry, &probe) == KEEL_SPAWN_OK);
    while (keel_sl_sched_stats(sl).completed != 1) {
        CHECK(keel_monotonic_now_ns() < until);
        keel_wait_spin_yield();
    }
    CHECK(atomic_load_explicit(&probe.self_guard_ok, memory_order_acquire));
    CHECK(atomic_load_explicit(&probe.pin_tested, memory_order_acquire));
    wait_for_retirement(pool);

    atomic_store_explicit(&release, true, memory_order_release);
    keel_sl_sched_destroy(sl);
    keel_ws_sched_destroy(pool);
}

/* 4c: Verify publishing pinned mail to a non-pool spare wakes sysmon->park. */
static void test_spare_pinned_mail_wakes_sysmon_park(void) {
    keel_sched_options_t options = {.compensation_limit = 1};
    keel_ws_sched_t* pool = kova_ws_create_with_options(1, 4, &options);
    CHECK(pool && pool->ready.sysmon);

    ws_worker_t fake_spare = {0};
    fake_spare.sched = &pool->ready;
    fake_spare.index = 0; /* Reuses pool worker index 0, but pointer is non-pool! */
    CHECK(kova_sched_idle_init(&fake_spare));

    keel_sched_sysmon_t* m = pool->ready.sysmon;
    uint32_t before = atomic_load_explicit(&m->park.epoch, memory_order_acquire);
    kova_sched_idle_publish(&pool->ready, &fake_spare, true);
    uint32_t after = atomic_load_explicit(&m->park.epoch, memory_order_acquire);
    CHECK(after != before);

    kova_sched_idle_destroy(&fake_spare);
    keel_ws_sched_destroy(pool);
}

int main(void) {
    test_spare_guards_and_unpin();
    test_spare_pinned_mail_wakes_sysmon_park();
    return 0;
}
