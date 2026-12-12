#ifndef KEEL_RT_SCHED_DEQUE_H
#define KEEL_RT_SCHED_DEQUE_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/* See runtime/sched/deque.kova. The backing ring stays live until all
 * worker threads have joined. Only the worker calls push and pop. */
typedef struct {
    uint64_t top;
    unsigned char padding[56];
    uint64_t bottom;
    uint64_t mask;
    uintptr_t* slots;
} kova_sched_deque_t;

_Static_assert(offsetof(kova_sched_deque_t, bottom) == 64, "deque bottom ABI");
_Static_assert(offsetof(kova_sched_deque_t, mask) == 72, "deque storage ABI");
_Static_assert(offsetof(kova_sched_deque_t, slots) == 80, "deque slots ABI");

bool kova_sched_deque_push(kova_sched_deque_t* deque, uintptr_t task);
uintptr_t kova_sched_deque_pop(kova_sched_deque_t* deque);
uintptr_t kova_sched_deque_steal(kova_sched_deque_t* deque);

#endif
