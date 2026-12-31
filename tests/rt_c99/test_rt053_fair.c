#include "rt_sched_internal.h"
#include "rt_sched_credit.h"
#include "rt_sched_mail.h"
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

typedef struct {
    ready_sched_t sched;
    ws_worker_t w[3];
    kova_resource_group_t g[4];
    kova_group_shared_t shared[4];
} fixture_t;

static void setup(fixture_t* f) {
    f->sched.num_workers = 3;
    f->sched.workers = f->w;
    for (unsigned i = 0; i < 3; ++i) {
        f->w[i].sched = &f->sched;
        f->w[i].index = i;
        CHECK(kova_sched_mail_init(f->w+i));
    }
    for (unsigned i = 0; i < 4; ++i) {
        f->g[i] = (kova_resource_group_t){
            .parent = i ? f->g + (i == 3) : NULL, .id = i+1, .generation = 1,
            .weight = i == 2 ? 2048 : 1024, .max_parallelism = 3, .refs = 1,
            .cpu_rate_ns = UINT64_MAX, .deadline_rate_ns = UINT64_MAX
        };
        CHECK(kova_credit_init(f->g+i, f->shared+i, 0));
    }
}

static void teardown(fixture_t* f) {
    for (int i = 0; i < 3; ++i) kova_sched_mail_destroy(f->w+i);
    for (int i = 3; i >= 0; --i) {
        CHECK(f->g[i].refs == 1 && !f->shared[i].active_running);
        kova_credit_destroy(f->g+i);
    }
}

static void hierarchy(void) {
    fixture_t f = {0};
    setup(&f);
    ready_task_t a = {.group = &f.g[3]}, b = {.group = &f.g[2]}, c = a;
    CHECK(kova_fair_ingest(f.w, &a, 1));
    CHECK(kova_fair_ingest(f.w, &c, 1));
    CHECK(kova_fair_ingest(f.w+1, &b, 1));
    kova_run_lease_t x, y;
    CHECK(kova_fair_take(f.w, 1, &x) == &a);
    CHECK(kova_fair_take(f.w+2, 1, &y) == &b);
    CHECK(f.shared[0].active_running == 2);
    kova_fair_finish(f.w, &x, 50001, 50000);
    kova_fair_finish(f.w+2, &y, 50001, 50000);
    CHECK(kova_fair_ingest(f.w+1, &b, 2));
    unsigned left = 0;
    for (unsigned i = 0; i < 300; ++i) {
        ready_task_t* t = kova_fair_take(f.w, 2+i, &x);
        CHECK(t == &b || t == &c);
        left += t == &c;
        kova_fair_finish(f.w, &x, 10002+i, 10000);
        CHECK(kova_fair_ingest(f.w+(t == &b), t, 3+i));
    }
    CHECK(left >= 97 && left <= 101);
    for (unsigned i = 0; i < 2; ++i) {
        CHECK(kova_fair_take(f.w, 400, &x));
        kova_fair_finish(f.w, &x, 401, 1);
    }
    a.owner_only = true;
    CHECK(kova_fair_ingest(f.w, &a, 1));
    CHECK(!kova_fair_take(f.w+1, 1, &x));
    CHECK(kova_fair_take(f.w, 1, &x) == &a);
    kova_fair_finish(f.w, &x, 2, 1);
    teardown(&f);
}

typedef struct {
    ws_worker_t* w;
    atomic_uint* start;
    atomic_uint* wins;
} thief_t;

static void steal(void* arg) {
    thief_t* t = arg;
    ++*t->start;
    while (*t->start != 2) keel_wait_spin_yield();
    kova_run_lease_t x;
    if (kova_fair_take(t->w, 1, &x)) {
        ++*t->wins;
        kova_fair_finish(t->w, &x, 2, 1);
    }
}

static void simultaneous(void) {
    fixture_t f = {0};
    setup(&f);
    ready_task_t item = {.group = f.g};
    CHECK(kova_fair_ingest(f.w, &item, 1));
    atomic_uint start = 0, wins = 0;
    thief_t t[] = {{f.w+1, &start, &wins}, {f.w+2, &start, &wins}};
    keel_os_thread_t thread;
    CHECK(keel_os_thread_start(&thread, steal, t));
    steal(t+1);
    keel_os_thread_join(thread);
    CHECK(wins == 1 && f.shared[0].next_lease_id == 1 && item.group == f.g);
    teardown(&f);
}

int main(void) {
    simultaneous();
    hierarchy();
    growth();
}
