#include "rt_sched_idle.h"

#include <stdlib.h>

extern void kova_ws_attach(keel_ws_sched_t*, void*, void (*)(void*), uint64_t (*)(void*, uint64_t));
extern void kova_ws_timer_changed(keel_ws_sched_t*);
extern void kova_ws_detach(keel_ws_sched_t*);

typedef struct {
    _Atomic uint64_t deadline, observed;
    atomic_uint fired;
} timer_tst;

static uint64_t tick(void* arg, uint64_t now) {
    timer_tst* timer = arg;
    uint64_t deadline = atomic_load(&timer->deadline);
    if (deadline && deadline <= now &&
        atomic_compare_exchange_strong(&timer->deadline, &deadline, 0)) {
        atomic_fetch_add(&timer->fired, 1);
        deadline = 0;
    }
    atomic_store(&timer->observed, deadline);
    return deadline;
}

static void await_park(keel_ws_sched_t* pool, timer_tst* timer, uint64_t deadline) {
    uint64_t limit = keel_monotonic_now_ns() + 2000000000ULL;
    for (;;) {
        bool parked = true;
        for (size_t i = 0; i < pool->ready.num_workers; ++i) {
            uint32_t word = atomic_load(&pool->ready.workers[i].idle->word);
            if ((word & KOVA_IDLE_MASK) != KOVA_IDLE_PARKED) parked = false;
        }
        if (parked && atomic_load(&timer->observed) == deadline) return;
        if (keel_monotonic_now_ns() >= limit) abort();
        keel_wait_spin_yield();
    }
}

int main(void) {
    for (unsigned round = 0; round < 32; ++round) {
        keel_ws_sched_t* pool = keel_ws_sched_create(4, 8);
        if (!pool) abort();
        timer_tst timer = {0};
        kova_ws_attach(pool, &timer, NULL, tick);
        uint64_t late = keel_monotonic_now_ns() + 30000000000ULL;
        atomic_store(&timer.deadline, late);
        kova_sched_idle_publish(&pool->ready, NULL, true);
        await_park(pool, &timer, late);

        /* Cancel and replace while the workers are waiting on the old
         * deadline. No further notification can rescue a missed wake. */
        atomic_store(&timer.deadline, 0);
        kova_ws_timer_changed(pool);
        atomic_store(&timer.deadline, keel_monotonic_now_ns() + 500000);
        kova_ws_timer_changed(pool);
        uint64_t limit = keel_monotonic_now_ns() + 2000000000ULL;
        while (!atomic_load(&timer.fired)) {
            if (keel_monotonic_now_ns() >= limit) abort();
            keel_wait_spin_yield();
        }
        await_park(pool, &timer, 0);
        kova_ws_detach(pool);
        keel_ws_sched_destroy(pool);
        if (atomic_load(&timer.fired) != 1) abort();
    }
}
