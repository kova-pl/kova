#include "../runtime/native/rt_sched_deque.h"
#include "../runtime/native/rt_sched_park.h"
#include "keel/runtime/rt_coro.h"

/* The bootstrap compiler can fall back to the scheduler injection queue
 * before it has compiled the Kova runtime archive. */
bool kova_sched_deque_push(kova_sched_deque_t* deque, uintptr_t task) {
    (void)deque;
    (void)task;
    return false;
}

uintptr_t kova_sched_deque_pop(kova_sched_deque_t* deque) {
    (void)deque;
    return 0;
}

uintptr_t kova_sched_deque_steal(kova_sched_deque_t* deque) {
    (void)deque;
    return 0;
}

uint32_t kova_sched_park_begin(kova_sched_park_t* park) {
    uint32_t epoch = atomic_load(&park->epoch);
    atomic_fetch_add(&park->sleepers, 1);
    return epoch;
}

void kova_sched_park_end(kova_sched_park_t* park) {
    atomic_fetch_sub(&park->sleepers, 1);
}

void kova_sched_park_wait(kova_sched_park_t* park, uint32_t epoch, uint64_t deadline_ns) {
    kova_sched_os_wait(&park->epoch, epoch, deadline_ns);
}

void kova_sched_park_publish(kova_sched_park_t* park, size_t count) {
    atomic_fetch_add(&park->epoch, 1);
    uint32_t sleepers = atomic_load(&park->sleepers);
    if (sleepers) kova_sched_os_wake(&park->epoch, count < sleepers ? (uint32_t)count : sleepers);
}

/* Stage-1 uses these three scalar operations while emitting kova_rt_core. */
static memory_order seed_order(keel_mem_order_t order) {
    switch (order) {
        case KEEL_MEM_RELAXED: return memory_order_relaxed;
        case KEEL_MEM_ACQUIRE: return memory_order_acquire;
        case KEEL_MEM_RELEASE: return memory_order_release;
        case KEEL_MEM_ACQ_REL: return memory_order_acq_rel;
        default: return memory_order_seq_cst;
    }
}

int64_t keel_atomic_i64_load(const keel_atomic_i64_t* cell, keel_mem_order_t order) {
    return atomic_load_explicit((const _Atomic int64_t*)&cell->value, seed_order(order));
}

void keel_atomic_i64_store(keel_atomic_i64_t* cell, int64_t value, keel_mem_order_t order) {
    atomic_store_explicit((_Atomic int64_t*)&cell->value, value, seed_order(order));
}

int64_t keel_atomic_i64_fetch_add(keel_atomic_i64_t* cell, int64_t delta, keel_mem_order_t order) {
    return atomic_fetch_add_explicit((_Atomic int64_t*)&cell->value, delta, seed_order(order));
}
