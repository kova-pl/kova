#include "rt_sched_internal.h"
#include <stdio.h>
#include <stdlib.h>

#define CHECK(x) do { if (!(x)) { fprintf(stderr, "line %d %s\n", __LINE__, #x); abort(); } } while (0)

enum { COUNT = 513 };
typedef struct {
    ws_worker_t* w;
    keel_sl_task_layout_t* tasks;
} publisher_t;

static void publish(void* arg) {
    publisher_t* p = arg;
    for (int i = 0; i < COUNT; ++i) {
        p->tasks[i].sched_deadline_ns = COUNT - i;
        CHECK(kova_sched_edf_enqueue(p->w, p->tasks + i));
    }
}

static void growth(void) {
    ready_sched_t sched = {.num_workers = 1};
    ws_worker_t worker = {.sched = &sched};
    CHECK(kova_sched_policy_init(&sched, &(keel_sched_options_t){.flags = 1}));
    publisher_t args[4];
    keel_os_thread_t threads[4];
    for (int i = 0; i < 4; ++i) {
        args[i] = (publisher_t){&worker, calloc(COUNT, sizeof(keel_sl_task_layout_t))};
        CHECK(args[i].tasks && keel_os_thread_start(&threads[i], publish, args + i));
    }
    for (int i = 0; i < 4; ++i) keel_os_thread_join(threads[i]);
    for (int i = 0; i < COUNT * 4; ++i) {
        keel_sl_task_layout_t* task = kova_sched_edf_try_steal(&worker);
        CHECK(task && task->sched_deadline_ns == (unsigned)i / 4 + 1);
    }
    CHECK(!kova_sched_edf_try_steal(&worker));
    for (int i = 0; i < 4; ++i) free(args[i].tasks);
    kova_sched_policy_destroy(&sched);
}

int main(void) {
    growth();
}
