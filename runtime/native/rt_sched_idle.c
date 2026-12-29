#include "rt_sched_idle.h"

bool kova_sched_idle_init(ws_worker_t* worker) {
    keel_sched_idle_t* idle = keel_task_aligned_alloc(sizeof(*idle));
    if (!idle) return false;
    atomic_init(&idle->word, KOVA_IDLE_ACTIVE);
    atomic_init(&idle->wake_calls, 0);
    atomic_init(&idle->parks, 0);
    idle->generation = 0;
    worker->idle = idle;
    return true;
}

void kova_sched_idle_destroy(ws_worker_t* worker) {
    keel_task_aligned_free(worker->idle);
    worker->idle = NULL;
}

uint32_t kova_sched_idle_prepare(ws_worker_t* worker) {
    keel_sched_idle_t* idle = worker->idle;
    idle->generation += 4;
    idle->waited = false;
    uint32_t epoch = idle->generation | KOVA_IDLE_PROBING;
    kova_sched_worker_register(&idle->word, epoch);
    return epoch;
}

/* Only the publisher retiring a PARKED registration makes a wake call.
 * Changing a PROBING word also prevents its transition to PARKED. */
static bool notify(keel_sched_idle_t* idle, uint32_t signal) {
    uint32_t word = atomic_load_explicit(&idle->word, memory_order_acquire);
    while ((word & KOVA_IDLE_MASK) == KOVA_IDLE_PROBING ||
           (word & KOVA_IDLE_MASK) == KOVA_IDLE_PARKED) {
        if (atomic_compare_exchange_strong_explicit(&idle->word, &word, signal,
                                                     memory_order_acq_rel, memory_order_acquire)) {
            if ((word & KOVA_IDLE_MASK) == KOVA_IDLE_PARKED) {
                atomic_fetch_add_explicit(&idle->wake_calls, 1, memory_order_relaxed);
                kova_sched_os_wake(&idle->word, 1);
            }
            return true;
        }
    }
    return false;
}

void kova_sched_idle_publish(ready_sched_t* sched, ws_worker_t* target, bool broadcast) {
    /* Local schedulers and the pool startup rendezvous still wait on
     * the shared park. A targeted 'broadcast' is Step-0's pinned route. */
    if (!sched->workers || (!target && broadcast)) {
        kova_sched_park_publish(&sched->park, broadcast ? SIZE_MAX : 1);
        if (!sched->workers) return;
    }

    /* Work is already published. Pair with worker_register's Store-Load
     * fence so either the probe sees work or we see its registration. */
    atomic_thread_fence(memory_order_seq_cst);
    if (broadcast) {
        if (target) {
            notify(target->idle, KOVA_IDLE_ACTIVE);
        } else {
            for (size_t i = 0; i < sched->num_workers; ++i)
                notify(sched->workers[i].idle, KOVA_IDLE_ACTIVE);
        }
        return;
    }

    /* Stealable or undirected work (including an earlier timer). A busy
     * owner must not hide work from a sleeping thief. */
    size_t index = target ? target->index : 0;
    for (size_t i = 0; i < sched->num_workers; ++i) {
        if (notify(sched->workers[index].idle, KOVA_IDLE_REDIRECT)) return;
        if (++index == sched->num_workers) index = 0;
    }
}

void kova_sched_idle_wait(ws_worker_t* worker, uint32_t epoch, uint64_t deadline_ns) {
    keel_sched_idle_t* idle = worker->idle;
    idle->waited = true;
    uint32_t parked = idle->generation | KOVA_IDLE_PARKED;
    if (atomic_compare_exchange_strong_explicit(&idle->word, &epoch, parked,
                                                 memory_order_acq_rel, memory_order_acquire) &&
        kova_sched_worker_wait(&idle->word, parked, deadline_ns))
        atomic_fetch_add_explicit(&idle->parks, 1, memory_order_relaxed);
}

void kova_sched_idle_cancel(ws_worker_t* worker) {
    keel_sched_idle_t* idle = worker->idle;
    uint32_t word = atomic_exchange_explicit(&idle->word, KOVA_IDLE_ACTIVE, memory_order_acq_rel);
    /* The final probe found a task before we could wait. Pass a racing
     * undirected signal on before entering potentially blocking user code. */
    if (!idle->waited && word == KOVA_IDLE_REDIRECT)
        kova_sched_idle_publish(worker->sched, NULL, false);
}
