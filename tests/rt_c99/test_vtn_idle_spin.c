#include "rt_sched_idle.h"

#include <stdlib.h>

static void probe(ws_worker_t* worker, bool notify) {
    uint32_t epoch = kova_sched_idle_prepare(worker);
    if (notify) kova_sched_idle_publish(worker->sched, worker, true);
    kova_sched_idle_wait(worker, epoch, keel_monotonic_now_ns() + 1000000);
    kova_sched_idle_cancel(worker);
}

int main(void) {
    ready_sched_t sched = {.num_workers = 1};
    ws_worker_t worker = {.sched = &sched};
    sched.workers = &worker;
    if (!kova_sched_idle_init(&worker)) abort();
    keel_sched_idle_t* idle = worker.idle;
    idle->spin_enabled = true;
    for (unsigned i = 0; i < 8; ++i) {
        probe(&worker, false);
        if (idle->misses != (i < 6 ? i + 1 : 6)) abort();
    }
    if (atomic_load(&idle->empty_spins) != 8 || !atomic_load(&idle->parks)) abort();
    probe(&worker, true);
    if (idle->misses || atomic_load(&idle->successful_spins) != 1 ||
        atomic_load(&idle->wake_calls)) abort();

    idle->spin_enabled = false;
    probe(&worker, true);
    if (atomic_load(&idle->successful_spins) != 1) abort();
    idle->spin_enabled = true;
    probe(&worker, false);
    probe(&worker, false);
    atomic_fetch_add(&worker.dispatch_count, 1);
    probe(&worker, false);
    if (idle->misses != 1) abort();
    kova_sched_idle_destroy(&worker);
}
