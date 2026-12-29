#include "rt_sched_mail.h"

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

int main(void) {
    keel_ws_sched_t* pool = keel_ws_sched_create(1, 1);
    CHECK(pool);
    for (unsigned n = 1; n <= 32; n = n == 16 ? 32 : n + 1) {
        race_t race = {.producers = n, .slots = n == 1 ? 1 : SLOTS};
        CHECK(keel_ws_sched_spawn(pool, race_owner, &race) == KEEL_SPAWN_OK);
        CHECK(keel_ws_sched_wait_idle(pool, keel_monotonic_now_ns() + 15000000000ULL));
    }
    keel_ws_sched_destroy(pool);
}
