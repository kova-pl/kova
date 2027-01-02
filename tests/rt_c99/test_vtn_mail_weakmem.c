#include "rt_sched_mail.h"
#include "rt_sched_idle.h"

#include <stdio.h>
#include <stdlib.h>

#define CHECK(c) do { if (!(c)) { fprintf(stderr, "%s:%d: %s\n", __FILE__, __LINE__, #c); abort(); } } while (0)

enum { PRODUCERS = 6, PER_PRODUCER = 2048 };

typedef struct {
    keel_sl_task_layout_t task;
    atomic_uint done;
} item_t;

typedef struct {
    ws_worker_t* owner;
    atomic_bool start;
    atomic_uint consumed;
    item_t* items;
} ctx_t;

typedef struct {
    ctx_t* ctx;
    unsigned id;
} prod_t;

static void producer_fn(void* arg) {
    prod_t* p = arg;
    ctx_t* c = p->ctx;
    while (!atomic_load_explicit(&c->start, memory_order_acquire)) keel_wait_spin_yield();
    for (unsigned i = 0; i < PER_PRODUCER; ++i) {
        item_t* it = &c->items[p->id * PER_PRODUCER + i];
        atomic_init(&it->task.mail_next, 0);
        it->task.run.next_ready = (uintptr_t)(p->id * PER_PRODUCER + i + 1);
        kova_sched_mail_push(c->owner, KEEL_MAIL_STEALABLE, &it->task);
        kova_sched_idle_publish(c->owner->sched, c->owner, false);
    }
}

static void consumer_fn(void* arg) {
    ctx_t* c = arg;
    const unsigned total = PRODUCERS * PER_PRODUCER;
    while (atomic_load_explicit(&c->consumed, memory_order_acquire) < total) {
        keel_sl_task_layout_t* out[8];
        size_t n = kova_sched_mail_drain(c->owner, KEEL_MAIL_STEALABLE, out, 8);
        if (!n) {
            keel_wait_spin_yield();
            continue;
        }
        for (size_t i = 0; i < n; ++i) {
            size_t idx = (size_t)out[i]->run.next_ready - 1u;
            CHECK(idx < total);
            CHECK(atomic_fetch_add_explicit(&c->items[idx].done, 1u, memory_order_acq_rel) == 0u);
            atomic_fetch_add_explicit(&c->consumed, 1u, memory_order_acq_rel);
        }
    }
}

static keel_sl_task_layout_t g_late;
static void inject_after_clear(ws_worker_t* owner, bool after_clear) {
    if (after_clear) {
        /* Publish right after hint is cleared by exchange(false, acq_rel) + seq_cst fence. */
        kova_sched_mail_push(owner, KEEL_MAIL_STEALABLE, &g_late);
    }
}

int main(void) {
    /* Verify the RC11 clear+fence+repoll window catches a late producer push. */
    ws_worker_t workers[2] = {0};
    ready_sched_t sched = {.workers = workers, .num_workers = 2};
    ws_worker_t* owner = &workers[0];
    owner->sched = workers[1].sched = &sched;
    workers[1].index = 1;
    CHECK(kova_sched_idle_init(owner) && kova_sched_idle_init(&workers[1]));
    CHECK(kova_sched_mail_init(owner));

    keel_sl_task_layout_t seed = {0};
    atomic_init(&seed.mail_next, 0);
    atomic_init(&g_late.mail_next, 0);
    kova_sched_mail_push(owner, KEEL_MAIL_STEALABLE, &seed);
    CHECK(kova_sched_mail_try_pop(owner, KEEL_MAIL_STEALABLE) == &seed);
    CHECK(atomic_load_explicit(&owner->has_mail[KEEL_MAIL_STEALABLE], memory_order_acquire));
    CHECK(kova_sched_mail_pop_for_test(owner, inject_after_clear) == &g_late);
    CHECK(atomic_load_explicit(&owner->has_mail[KEEL_MAIL_STEALABLE], memory_order_acquire));
    CHECK(!kova_sched_mail_try_pop(owner, KEEL_MAIL_STEALABLE));
    CHECK(!atomic_load_explicit(&owner->has_mail[KEEL_MAIL_STEALABLE], memory_order_acquire));

    /* Stress multi-producer RC11 push + concurrent drain. */
    item_t* items = calloc(PRODUCERS * PER_PRODUCER, sizeof(*items));
    CHECK(items);
    ctx_t ctx = {.owner = owner, .items = items};
    atomic_init(&ctx.start, false);
    atomic_init(&ctx.consumed, 0u);
    prod_t prods[PRODUCERS];
    keel_os_thread_t pthreads[PRODUCERS];
    for (unsigned i = 0; i < PRODUCERS; ++i) {
        prods[i].ctx = &ctx;
        prods[i].id = i;
        CHECK(keel_os_thread_start(&pthreads[i], producer_fn, &prods[i]));
    }
    atomic_store_explicit(&ctx.start, true, memory_order_release);
    consumer_fn(&ctx);
    for (unsigned i = 0; i < PRODUCERS; ++i) keel_os_thread_join(pthreads[i]);
    for (unsigned i = 0; i < PRODUCERS * PER_PRODUCER; ++i) {
        CHECK(atomic_load_explicit(&items[i].done, memory_order_acquire) == 1u);
    }
    CHECK(!kova_sched_mail_try_pop(owner, KEEL_MAIL_STEALABLE));
    free(items);

    kova_sched_mail_destroy(owner);
    kova_sched_idle_destroy(&workers[1]);
    kova_sched_idle_destroy(owner);
    return 0;
}
