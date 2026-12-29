#include "rt_sched_idle.h"

#include <stdio.h>
#include <stdlib.h>

#define CHECK(c) do { if (!(c)) { fprintf(stderr, "%d: %s\n", __LINE__, #c); abort(); } } while (0)

enum { WORKERS = 4, BURST = 64, ROUNDS = 20000 };
static ws_worker_t workers[WORKERS];
static ready_sched_t sched = {.workers = workers, .num_workers = WORKERS};
static atomic_uint ready, published;

static void sleeper(void* arg) {
    ws_worker_t* worker = arg;
    for (unsigned i = 1; i <= ROUNDS; ++i) {
        if (i & 1) atomic_store(&ready, i);
        uint32_t epoch = kova_sched_idle_prepare(worker);
        if (!(i & 1)) atomic_store(&ready, i);
        while (atomic_load_explicit(&published, memory_order_relaxed) < i) {
            kova_sched_idle_wait(worker, epoch, 0);
            kova_sched_idle_cancel(worker);
            epoch = kova_sched_idle_prepare(worker);
        }
        kova_sched_idle_cancel(worker);
    }
}

static void registration_race(void) {
    keel_os_thread_t thread;
    ws_worker_t* target = &workers[2];
    CHECK(keel_os_thread_start(&thread, sleeper, target));
    for (unsigned i = 1; i <= ROUNDS; ++i) {
        while (atomic_load(&ready) != i) keel_wait_spin_pause();
        atomic_store_explicit(&published, i, memory_order_relaxed);
        kova_sched_idle_publish(&sched, target, true);
    }
    keel_os_thread_join(thread);
}

static void wait_once(void* arg) {
    ws_worker_t* worker = arg;
    uint32_t epoch = kova_sched_idle_prepare(worker);
    kova_sched_idle_wait(worker, epoch, 0);
    kova_sched_idle_cancel(worker);
}

static void pinned_burst(void) {
    keel_os_thread_t threads[WORKERS];
    kova_sched_park_t shared = {0};
    for (unsigned i = 0; i < WORKERS; ++i) {
        kova_sched_park_begin(&shared);
        CHECK(keel_os_thread_start(&threads[i], wait_once, &workers[i]));
    }
    for (unsigned i = 0; i < WORKERS; ++i)
        while ((atomic_load(&workers[i].idle->word) & KOVA_IDLE_MASK) != KOVA_IDLE_PARKED)
            keel_wait_spin_pause();

    /* Hold registrations across the entire burst. Step-0 calls the OS
     * once per publish whenever the shared sleeper count is nonzero. */
    for (unsigned i = 0; i < BURST; ++i) {
        kova_sched_park_publish(&shared, SIZE_MAX);
        kova_sched_idle_publish(&sched, &workers[1], true);
    }
    keel_os_thread_join(threads[1]);
    uint64_t calls = 0;
    for (unsigned i = 0; i < WORKERS; ++i) {
        uint64_t n = atomic_load(&workers[i].idle->wake_calls);
        CHECK(n == (i == 1));
        calls += n;
        kova_sched_park_end(&shared);
    }
    CHECK(calls * 2 <= BURST);
    printf("pinned burst: %d shared wake calls, %llu targeted\n", BURST, (unsigned long long)calls);

    /* An earlier timer is undirected. A busy target needs a thief. */
    kova_sched_idle_publish(&sched, NULL, false);
    keel_os_thread_join(threads[0]);
    kova_sched_idle_publish(&sched, &workers[1], false);
    keel_os_thread_join(threads[2]);
    /* Observation/shutdown must wake every remaining worker and startup. */
    uint32_t startup = kova_sched_park_begin(&sched.park);
    kova_sched_idle_publish(&sched, NULL, true);
    CHECK(atomic_load(&sched.park.epoch) != startup);
    kova_sched_park_end(&sched.park);
    keel_os_thread_join(threads[3]);
    for (unsigned i = 0; i < WORKERS; ++i) CHECK(atomic_load(&workers[i].idle->wake_calls) == 1);
}

int main(void) {
    for (unsigned i = 0; i < WORKERS; ++i) {
        workers[i].index = i;
        workers[i].sched = &sched;
        CHECK(kova_sched_idle_init(&workers[i]));
    }
    pinned_burst();
    registration_race();
    for (unsigned i = 0; i < WORKERS; ++i) kova_sched_idle_destroy(&workers[i]);
}
