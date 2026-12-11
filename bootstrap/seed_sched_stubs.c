#include "../runtime/native/rt_sched_deque.h"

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
