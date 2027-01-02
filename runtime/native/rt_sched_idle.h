#pragma once

#include "rt_sched_internal.h"

/* One waiter per address. The low bits distinguish a final probe from
 * an OS waiter, so a publication during the probe costs no syscall. */
enum { KOVA_IDLE_ACTIVE, KOVA_IDLE_PROBING, KOVA_IDLE_PARKED, KOVA_IDLE_REDIRECT };
enum { KOVA_IDLE_MASK = 3 };

struct keel_sched_idle {
    _Alignas(64) _Atomic uint32_t word;
    uint32_t generation;
    bool waited, spin_enabled, woke, redirect_pending;
    bool is_searching, in_sleep_mask, was_last_searcher;
    unsigned misses;
    uint64_t dispatches;
    _Atomic uint64_t successful_spins, empty_spins, wake_calls, empty_wakeups, parks;
};

/* Only the physical owner can take pinned mail. A redirect belongs to
 * its first dispatch after waiting, even if it registers another probe. */
static inline void kova_sched_idle_took_pinned(ws_worker_t* worker) {
    keel_sched_idle_t* idle = worker->idle;
    if (!idle->redirect_pending) return;
    idle->redirect_pending = false;
    kova_sched_idle_stop_searching(worker);
    if (idle->dispatches == atomic_load_explicit(&worker->dispatch_count, memory_order_relaxed))
        kova_sched_idle_publish(worker->sched, NULL, false);
}

void kova_sched_worker_register(_Atomic uint32_t* word, uint32_t epoch);
bool kova_sched_worker_wait(_Atomic uint32_t* word, uint32_t epoch, uint64_t deadline_ns);
