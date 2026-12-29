#include "rt_sched_mail.h"
#include "rt_sched_idle.h"

#include <stdio.h>
#include <stdlib.h>

#define CHECK(c) do { if (!(c)) { fprintf(stderr, "%d: %s\n", __LINE__, #c); abort(); } } while (0)

enum { THIEVES = 4, SLOTS = 8, ROUNDS = 4096 };

typedef struct {
    keel_sl_task_layout_t task;
    atomic_uint retired;
} slot_t;

typedef struct {
    ws_worker_t* worker;
    unsigned producers, slots;
    atomic_uint finished;
    atomic_bool start;
} race_t;

typedef struct {
    race_t* race;
    slot_t ring[SLOTS];
} producer_t;

static void publish(void* arg) {
    producer_t* producer = arg;
    race_t* race = producer->race;
    while (!atomic_load(&race->start)) keel_wait_spin_yield();
    for (unsigned i = 0; i < ROUNDS; ++i) {
        slot_t* slot = &producer->ring[i % race->slots];
        unsigned generation = i / race->slots;
        /* At 32 producers most rings can be full simultaneously. Give
         * consumers CPU time while this producer has no reusable node. */
        while (atomic_load_explicit(&slot->retired, memory_order_acquire) != generation)
            keel_wait_spin_yield();
        slot->task.run.next_ready = generation + 1;
        kova_sched_mail_push(race->worker, KEEL_MAIL_STEALABLE, &slot->task);
    }
}

static void consume(void* arg) {
    race_t* race = arg;
    while (!atomic_load(&race->start)) keel_wait_spin_yield();
    while (atomic_load(&race->finished) < race->producers * ROUNDS) {
        if (kova_sched_active_worker() != race->worker)
            CHECK(!kova_sched_mail_try_pop(race->worker, KEEL_MAIL_PINNED));
        keel_sl_task_layout_t* tasks[4];
        size_t n = kova_sched_mail_drain(race->worker, KEEL_MAIL_STEALABLE, tasks, 4);
        if (!n) keel_wait_spin_yield();
        for (size_t i = 0; i < n; ++i) {
            slot_t* slot = (slot_t*)tasks[i];
            CHECK(!atomic_load(&slot->task.mail_next));
            unsigned generation = (unsigned)slot->task.run.next_ready;
            CHECK(atomic_fetch_add(&slot->retired, 1) == generation - 1);
            atomic_fetch_add(&race->finished, 1);
        }
    }
}

/* Run on the actual physical owner. With a single slot each exchange
 * forces an owner/thief race for the last node, immediately reused. */
static void race_owner(void* arg) {
    race_t* race = arg;
    race->worker = kova_sched_active_worker();
    CHECK(race->worker);
    keel_sl_task_layout_t pinned = {0};
    kova_sched_mail_push(race->worker, KEEL_MAIL_PINNED, &pinned);
    producer_t* producers = calloc(race->producers, sizeof(*producers));
    keel_os_thread_t threads[32], thieves[THIEVES];
    CHECK(producers);
    for (unsigned i = 0; i < race->producers; ++i) {
        producers[i].race = race;
        for (unsigned j = 0; j < race->slots; ++j) {
            atomic_init(&producers[i].ring[j].retired, 0);
            atomic_init(&producers[i].ring[j].task.mail_next, 0);
        }
        CHECK(keel_os_thread_start(&threads[i], publish, &producers[i]));
    }
    for (unsigned i = 0; i < THIEVES; ++i) CHECK(keel_os_thread_start(&thieves[i], consume, race));
    atomic_store(&race->start, true);
    consume(race);
    for (unsigned i = 0; i < THIEVES; ++i) keel_os_thread_join(thieves[i]);
    for (unsigned i = 0; i < race->producers; ++i) {
        keel_os_thread_join(threads[i]);
        for (unsigned j = 0; j < race->slots; ++j)
            CHECK(atomic_load(&producers[i].ring[j].retired) == ROUNDS / race->slots);
    }
    CHECK(!kova_sched_mail_try_pop(race->worker, KEEL_MAIL_STEALABLE));
    CHECK(kova_sched_mail_try_pop(race->worker, KEEL_MAIL_PINNED) == &pinned);
    CHECK(!kova_sched_mail_try_pop(race->worker, KEEL_MAIL_PINNED));
    free(producers);
}

static keel_sl_task_layout_t first, second;
static atomic_bool cleared, completed;

static void await_park(ws_worker_t* thief) {
    uint64_t limit = keel_monotonic_now_ns() + 5000000000ULL;
    while ((atomic_load(&thief->idle->word) & KOVA_IDLE_MASK) != KOVA_IDLE_PARKED) {
        CHECK(keel_monotonic_now_ns() < limit);
        keel_wait_spin_yield();
    }
}

static void missed_probe(void* arg) {
    ws_worker_t* thief = arg;
    ws_worker_t* owner = thief->sched->workers;
    uint32_t epoch = kova_sched_idle_prepare(thief);
    kova_sched_idle_wait(thief, epoch, 0);
    kova_sched_idle_cancel(thief);
    while (!atomic_load(&cleared)) keel_wait_spin_yield();

    /* Both the fast and final probes miss the hint and bypass the claim. */
    CHECK(!atomic_load(&owner->has_mail[KEEL_MAIL_STEALABLE]));
    CHECK(!kova_sched_mail_try_pop(owner, KEEL_MAIL_STEALABLE));
    epoch = kova_sched_idle_prepare(thief);
    CHECK(!kova_sched_mail_try_pop(owner, KEEL_MAIL_STEALABLE));
    kova_sched_idle_wait(thief, epoch, 0);
    kova_sched_idle_cancel(thief);
    CHECK(kova_sched_mail_try_pop(owner, KEEL_MAIL_STEALABLE) == &second);
    atomic_store(&completed, true);
}

static void race_clear(ws_worker_t* owner, bool after_clear) {
    if (!after_clear) {
        kova_sched_mail_push(owner, KEEL_MAIL_STEALABLE, &first);
        kova_sched_idle_publish(owner->sched, owner, false);
        kova_sched_mail_push(owner, KEEL_MAIL_STEALABLE, &second);
        kova_sched_idle_publish(owner->sched, owner, false);
    } else {
        atomic_store(&cleared, true);
        await_park(&owner->sched->workers[1]);
    }
}

static void last_notification(void) {
    ws_worker_t workers[2] = {0};
    ready_sched_t sched = {.workers = workers, .num_workers = 2};
    ws_worker_t *owner = &workers[0], *thief = &workers[1];
    owner->sched = thief->sched = &sched;
    thief->index = 1;
    CHECK(kova_sched_idle_init(owner) && kova_sched_idle_init(thief));
    CHECK(kova_sched_mail_init(owner));

    /* A limit-one pop leaves the hint set on an empty queue. */
    keel_sl_task_layout_t seed = {0};
    kova_sched_mail_push(owner, KEEL_MAIL_STEALABLE, &seed);
    CHECK(kova_sched_mail_try_pop(owner, KEEL_MAIL_STEALABLE) == &seed);
    keel_os_thread_t thread;
    CHECK(keel_os_thread_start(&thread, missed_probe, thief));
    await_park(thief);
    CHECK(kova_sched_mail_pop_for_test(owner, race_clear) == &first);
    /* The first task waits for the second. No more submissions can help. */
    CHECK(atomic_load(&thief->idle->wake_calls) == 2);
    keel_os_thread_join(thread);
    CHECK(atomic_load(&completed));
    CHECK(!kova_sched_mail_try_pop(owner, KEEL_MAIL_STEALABLE));
    kova_sched_mail_destroy(owner);
    kova_sched_idle_destroy(thief);
    kova_sched_idle_destroy(owner);
}

int main(void) {
    last_notification();
    keel_ws_sched_t* pool = keel_ws_sched_create(1, 1);
    CHECK(pool);
    for (unsigned n = 1; n <= 32; n = n == 16 ? 32 : n + 1) {
        race_t race = {.producers = n, .slots = n == 1 ? 1 : SLOTS};
        CHECK(keel_ws_sched_spawn(pool, race_owner, &race) == KEEL_SPAWN_OK);
        CHECK(keel_ws_sched_wait_idle(pool, keel_monotonic_now_ns() + 15000000000ULL));
    }
    keel_ws_sched_destroy(pool);
}
