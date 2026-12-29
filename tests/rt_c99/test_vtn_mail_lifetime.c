#include "rt_sched_mail.h"

#include <stdlib.h>

typedef struct {
    kova_mail_queue_t queue;
    keel_sl_task_layout_t task;
    atomic_bool paused, resume;
} gap_t;

static void paused_push(void* arg) {
    gap_t* gap = arg;
    uintptr_t link = (uintptr_t)&gap->task.mail_next;
    uintptr_t prev = kova_mail_exchange(&gap->queue, link);
    atomic_store(&gap->paused, true);
    while (!atomic_load(&gap->resume)) {}
    kova_mail_link(prev, link);
}

static void expect(kova_mail_queue_t* queue, keel_sl_task_layout_t* task) {
    uintptr_t link = kova_mail_poll(queue);
    if (link <= KOVA_MAIL_GAP || kova_mail_task(link) != task || atomic_load(&task->mail_next)) abort();
}

static void publication_gap(bool behind_real_task) {
    gap_t gap = {0};
    kova_mail_queue_init(&gap.queue);
    keel_sl_task_layout_t first = {0}, last = {0};
    if (behind_real_task) kova_mail_enqueue(&gap.queue, &first);
    keel_os_thread_t producer;
    if (!keel_os_thread_start(&producer, paused_push, &gap)) abort();
    while (!atomic_load(&gap.paused)) {}
    if (kova_mail_poll(&gap.queue) != KOVA_MAIL_GAP) abort();
    kova_mail_enqueue(&gap.queue, &last);
    if (kova_mail_poll(&gap.queue) != KOVA_MAIL_GAP) abort();
    atomic_store(&gap.resume, true);
    keel_os_thread_join(producer);
    if (behind_real_task) expect(&gap.queue, &first);
    expect(&gap.queue, &gap.task);
    expect(&gap.queue, &last);
    if (kova_mail_poll(&gap.queue) != KOVA_MAIL_EMPTY) abort();
}

int main(void) {
    publication_gap(false);
    publication_gap(true);
    kova_mail_queue_t queue;
    kova_mail_queue_init(&queue);
    keel_sl_task_layout_t task = {0};
    task.run.next_ready = 42;
    for (unsigned i = 0; i < 100000; ++i) {
        kova_mail_enqueue(&queue, &task);
        expect(&queue, &task);
        if (queue.tail != (uintptr_t)&queue.stub || task.run.next_ready != 42) abort();
    }
}
