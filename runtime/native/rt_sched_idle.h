#pragma once

#include "rt_sched_internal.h"

/* One waiter per address. The low bits distinguish a final probe from
 * an OS waiter, so a publication during the probe costs no syscall. */
enum { KOVA_IDLE_ACTIVE, KOVA_IDLE_PROBING, KOVA_IDLE_PARKED, KOVA_IDLE_REDIRECT };
enum { KOVA_IDLE_MASK = 3 };

struct keel_sched_idle {
    _Alignas(64) _Atomic uint32_t word;
    uint32_t generation;
    bool waited, spin_enabled, woke;
    unsigned misses;
    uint64_t dispatches;
    _Atomic uint64_t successful_spins, empty_spins, wake_calls, empty_wakeups, parks;
};

void kova_sched_worker_register(_Atomic uint32_t* word, uint32_t epoch);
bool kova_sched_worker_wait(_Atomic uint32_t* word, uint32_t epoch, uint64_t deadline_ns);
