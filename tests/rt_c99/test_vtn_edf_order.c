#include "rt_sched_internal.h"
#include <stdlib.h>
#include <stdio.h>

#define CHECK(x) do { if (!(x)) { fprintf(stderr, "line %d\n", __LINE__); abort(); } } while (0)

int main(void) {
    ready_sched_t sched = {.num_workers = 2};
    ws_worker_t workers[2] = {{.sched = &sched}, {.sched = &sched, .index = 1}};
    sched.workers = workers;
    CHECK(kova_sched_idle_init(workers) && kova_sched_idle_init(workers + 1));
    ws_worker_t* w = workers;
    CHECK(kova_sched_policy_init(&sched, NULL) && !sched.edf);
    CHECK(kova_sched_policy_init(&sched, &(keel_sched_options_t){.flags = 1}));
    keel_sl_task_layout_t tasks[128] = {0};
    for (unsigned i = 0; i < 128; ++i) {
        tasks[i].sched_deadline_ns = 7 - i % 7;
        CHECK(kova_sched_edf_enqueue(w, &tasks[i]));
    }
    CHECK(!kova_sched_edf_try_take(w + 1));
    CHECK(kova_sched_edf_remove(w, &tasks[31]));
    CHECK(!kova_sched_edf_remove(w, &tasks[31]));
    for (int rem = 6; rem >= 0; --rem) {
        for (int i = rem; i < 128; i += 7) {
            if (i != 31) CHECK(kova_sched_edf_try_take(w) == &tasks[i]);
        }
    }
    CHECK(!kova_sched_edf_try_take(w));
    keel_sl_task_layout_t normal = {0}, high = {.sched_priority = 1}, bg = {.sched_priority = 2};
    keel_sl_task_layout_t urgent = {.sched_deadline_ns = 1}, cleanup = {.run.destroying = 1};
    CHECK(kova_sched_edf_enqueue(w, &normal));
    CHECK(kova_sched_edf_enqueue(w, &bg));
    CHECK(kova_sched_edf_enqueue(w, &urgent));
    CHECK(kova_sched_edf_enqueue(w, &cleanup));
    CHECK(kova_sched_edf_try_take(w) == &cleanup);
    unsigned streak = 0, age = 0, normal_count = 0;
    for (unsigned i = 0; i < 1024; ++i) {
        keel_sl_task_layout_t* task = kova_sched_edf_try_take(w);
        CHECK(task);
        if (task == &normal) normal_count++;
        streak = task == &urgent ? streak + 1 : 0;
        age = task == &bg ? 0 : age + 1;
        CHECK(streak <= 8 && age < 64);
        CHECK(kova_sched_edf_enqueue(w, task));
    }
    CHECK(normal_count > 90 && kova_sched_edf_remove(w, &urgent));
    CHECK(kova_sched_edf_remove(w, &bg) && kova_sched_edf_enqueue(w, &high));
    for (unsigned i = 0; i < 32; ++i) {
        keel_sl_task_layout_t* task = kova_sched_edf_try_take(w);
        CHECK(task == (i % 4 == 3 ? &normal : &high));
        CHECK(kova_sched_edf_enqueue(w, task));
    }
    CHECK(kova_sched_edf_remove(w, &normal) && kova_sched_edf_remove(w, &high));
    CHECK(kova_sched_edf_enqueue(w, &urgent) && kova_sched_edf_enqueue(w, &bg));
    streak = 0;
    for (unsigned i = 0; i < 128; ++i) {
        keel_sl_task_layout_t* task = kova_sched_edf_try_take(w);
        CHECK(task == &urgent || task == &bg);
        streak = task == &urgent ? streak + 1 : 0;
        CHECK(streak <= 8);
        CHECK(kova_sched_edf_enqueue(w, task));
    }
    CHECK(kova_sched_edf_remove(w, &urgent) && kova_sched_edf_remove(w, &bg));
    urgent.run.pin = (uintptr_t)w;
    CHECK(!kova_sched_edf_enqueue(w, &urgent));
    kova_sched_policy_destroy(&sched);
    kova_sched_idle_destroy(workers + 1);
    kova_sched_idle_destroy(workers);
    return 0;
}
