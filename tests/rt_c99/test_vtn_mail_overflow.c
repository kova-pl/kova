#include "rt_sched_mail.h"

#include <stdlib.h>

extern void kova_ws_submit(keel_ws_sched_t* pool, keel_sl_task_layout_t* task, bool wake);

/* Hold the only worker inside a callback while filling its real deque.
 * Drain every synthetic record before returning control to dispatch. */
static void overflow(void* arg) {
    keel_ws_sched_t* pool = arg;
    ws_worker_t* worker = kova_sched_active_worker();
    enum { CAPACITY = 32, EXTRA = 64 };
    keel_sl_task_layout_t tasks[CAPACITY + EXTRA] = {0};
    if (!worker || worker->deque.mask != CAPACITY - 1) abort();
    for (unsigned i = 0; i < CAPACITY + EXTRA; ++i)
        kova_ws_submit(pool, &tasks[i], false);
    for (unsigned i = CAPACITY; i; --i)
        if (kova_sched_deque_pop(&worker->deque) != (uintptr_t)sl_item(&tasks[i - 1])) abort();
    for (unsigned i = CAPACITY; i < CAPACITY + EXTRA; i += 8) {
        keel_sl_task_layout_t* batch[8];
        if (kova_sched_mail_drain(worker, KEEL_MAIL_STEALABLE, batch, 8) != 8) abort();
        for (unsigned j = 0; j < 8; ++j)
            if (batch[j] != &tasks[i + j] || atomic_load(&batch[j]->mail_next)) abort();
    }
    if (kova_sched_mail_try_pop(worker, KEEL_MAIL_STEALABLE)) abort();
}

int main(void) {
    keel_ws_sched_t* pool = keel_ws_sched_create(1, 1);
    if (!pool || keel_ws_sched_spawn(pool, overflow, pool) != KEEL_SPAWN_OK) abort();
    if (!keel_ws_sched_wait_idle(pool, keel_monotonic_now_ns() + 5000000000ULL)) abort();
    keel_ws_sched_destroy(pool);
}
