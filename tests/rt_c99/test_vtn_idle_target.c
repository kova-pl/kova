#include "rt_sched_idle.h"

#include <stdio.h>
#include <stdlib.h>

#define CHECK(c) do { if (!(c)) { fprintf(stderr, "%d: %s\n", __LINE__, #c); abort(); } } while (0)

extern void kova_ws_submit(keel_ws_sched_t* pool, keel_sl_task_layout_t* task, bool wake);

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

typedef struct {
    keel_sl_task_layout_t pinned;
    bool pin_after_cancel;
    atomic_bool registered, cancelled, submitted, waiting, done;
    uint64_t limit;
} competing_t;

static void await_flag(atomic_bool* flag, uint64_t limit) {
    while (!atomic_load(flag)) {
        CHECK(keel_monotonic_now_ns() < limit);
        keel_wait_spin_yield();
    }
}

static void stealable_callback(void* arg) {
    competing_t* race = arg;
    CHECK(kova_sched_active_worker()->index == 1);
    await_flag(&race->waiting, race->limit);
    atomic_store(&race->done, true);
}

static void pinned_callback(competing_t* race) {
    atomic_store(&race->waiting, true);
    await_flag(&race->done, race->limit);
}

/* Drive A's wait and pinned selection on its physical owner so we can
 * stop it on either side of cancel. B runs the normal worker loop. */
static void parked_owner(void* arg) {
    competing_t* race = arg;
    ws_worker_t* owner = kova_sched_active_worker();
    CHECK(owner->index == 0);
    uint32_t epoch = kova_sched_idle_prepare(owner);
    atomic_store(&race->registered, true);
    kova_sched_idle_wait(owner, epoch, 0);
    if (!race->pin_after_cancel) await_flag(&race->submitted, race->limit);
    kova_sched_idle_cancel(owner);
    if (race->pin_after_cancel) {
        atomic_store(&race->cancelled, true);
        await_flag(&race->submitted, race->limit);
    }
    CHECK(kova_sched_mail_try_pop(owner, KEEL_MAIL_PINNED) == &race->pinned);
    pinned_callback(race);
}

static void await_park(ws_worker_t* worker, uint64_t limit) {
    while ((atomic_load(&worker->idle->word) & KOVA_IDLE_MASK) != KOVA_IDLE_PARKED) {
        CHECK(keel_monotonic_now_ns() < limit);
        keel_wait_spin_yield();
    }
}

static void competing_submissions(bool pin_after_cancel) {
    keel_ws_sched_t* pool = keel_ws_sched_create(2, 2);
    CHECK(pool);
    ws_worker_t* owner = &pool->ready.workers[0];
    ws_worker_t* peer = &pool->ready.workers[1];
    competing_t race = {.pin_after_cancel = pin_after_cancel,
                        .limit = keel_monotonic_now_ns() + 5000000000ULL};
    await_park(owner, race.limit);
    await_park(peer, race.limit);
    CHECK(keel_ws_sched_spawn(pool, parked_owner, &race) == KEEL_SPAWN_OK);
    await_flag(&race.registered, race.limit);
    await_park(owner, race.limit);
    uint64_t wakes = atomic_load(&peer->idle->wake_calls);

    /* The undirected submission goes to A. Hold A before its next pop
     * until the pinned submission has also targeted it. */
    CHECK(keel_ws_sched_spawn(pool, stealable_callback, &race) == KEEL_SPAWN_OK);
    if (pin_after_cancel) {
        await_flag(&race.cancelled, race.limit);
    } else {
        CHECK(atomic_load(&owner->idle->word) == KOVA_IDLE_REDIRECT);
    }
    CHECK((atomic_load(&peer->idle->word) & KOVA_IDLE_MASK) == KOVA_IDLE_PARKED);
    race.pinned.run.pin = (uintptr_t)owner;
    kova_ws_submit(pool, &race.pinned, false);
    atomic_store(&race.submitted, true);
    CHECK(keel_ws_sched_wait_idle(pool, race.limit));
    CHECK(atomic_load(&race.done));
    CHECK(atomic_load(&peer->idle->wake_calls) == wakes + 1);
    keel_ws_sched_destroy(pool);
}

int main(void) {
    competing_submissions(false);
    competing_submissions(true);
    for (unsigned i = 0; i < WORKERS; ++i) {
        workers[i].index = i;
        workers[i].sched = &sched;
        CHECK(kova_sched_idle_init(&workers[i]));
    }
    pinned_burst();
    registration_race();
    for (unsigned i = 0; i < WORKERS; ++i) kova_sched_idle_destroy(&workers[i]);
}
