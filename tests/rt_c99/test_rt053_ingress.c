#include "rt_sched_mail.h"
#include <stdlib.h>

#define CHECK(x) do { if (!(x)) abort(); } while (0)

typedef struct {
    atomic_bool preparing, published;
    atomic_uint seen;
    unsigned cursor;
    uint64_t limit;
} ingress_test_t;

static void record(ingress_test_t* test, unsigned source) {
    unsigned seen = atomic_fetch_or(&test->seen, 1u << source);
    CHECK(!(seen & (1u << source)));
    if (!seen) CHECK(source == test->cursor);
}

static void injected(void* arg) { record(arg, 0); }
static void cleanup(void* arg) { record(arg, 3); }
static void mail_poll(void* arg) {
    keel_sl_task_layout_t* task = arg;
    record((void*)task->arg, task->run.pin ? 2 : 1);
}

static void prepare(void* arg) {
    ingress_test_t* test = arg;
    ws_worker_t* w = kova_sched_active_worker();
    atomic_store(&test->preparing, true);
    while (!atomic_load(&test->published)) CHECK(keel_monotonic_now_ns() < test->limit);
    CHECK(w->sched->cleanup.has_tasks && w->sched->injection.has_tasks);
    CHECK(w->has_mail[0] && w->has_mail[1]);
    w->ingress_cursor = test->cursor;
    w->injection_age = w->stealable_mail_age = w->pinned_mail_age = 0;
    w->last_ingress_service_ns = keel_monotonic_now_ns() - 20000;
}

static void cleanup_pressure(unsigned cursor) {
    ingress_test_t test = {.cursor = cursor, .limit = keel_monotonic_now_ns()+5000000000ULL};
    keel_ws_sched_t* ws = keel_ws_sched_create(1, 8);
    CHECK(ws);
    ws->ready.poll = mail_poll;
    CHECK(keel_ws_sched_spawn(ws, prepare, &test) == KEEL_SPAWN_OK);
    while (!atomic_load(&test.preparing)) CHECK(keel_monotonic_now_ns() < test.limit);
    ws_worker_t* w = ws->ready.workers;
    keel_sl_task_layout_t movable = {.arg = (uintptr_t)&test}, pinned = movable;
    pinned.run.pin = (uintptr_t)w;
    CHECK(keel_ws_sched_spawn(ws, injected, &test) == KEEL_SPAWN_OK);
    keel_ws_sched_run_cleanup(ws, KEEL_CLEANUP_IO_DRAIN, cleanup, &test);
    kova_sched_mail_push(w, KEEL_MAIL_STEALABLE, &movable);
    kova_sched_mail_push(w, KEEL_MAIL_PINNED, &pinned);
    atomic_store(&test.published, true);
    while (atomic_load(&test.seen) != 15) CHECK(keel_monotonic_now_ns() < test.limit);
    CHECK(keel_ws_sched_wait_idle(ws, test.limit));
    keel_ws_sched_destroy(ws);
}

static void retire_last(void* arg) { kova_sched_obs_retire(arg); }

static void cursor_capacity(void) {
    keel_sched_obs_worker_t worker = {0};
    CHECK(kova_sched_obs_init(&worker, NULL, 0) && worker.cells);
    ready_task_t* tasks = calloc(OBS_CURSOR_CAPACITY + 1, sizeof(*tasks));
    CHECK(tasks);
    unsigned last = OBS_CURSOR_CAPACITY - 1;
    for (unsigned i = 0; i <= last; ++i) {
        kova_sched_obs_register(&worker, tasks + i);
        CHECK(tasks[i].obs_slot == worker.cells + i);
    }
    ready_task_t* extra = tasks + OBS_CURSOR_CAPACITY;
    kova_sched_obs_register(&worker, extra);
    CHECK(!extra->obs_slot && worker.missed_slots == 1);
    kova_sched_obs_retire(extra);
    uint64_t cutoff = worker.births;
    worker.cells[last].generation = UINT32_MAX - 1;
    keel_os_thread_t thread;
    CHECK(keel_os_thread_start(&thread, retire_last, tasks + last));
    keel_os_thread_join(thread);
    kova_sched_obs_register(&worker, extra);
    CHECK(extra->obs_slot == worker.cells + last && extra->progress.generation == UINT32_MAX);
    keel_obs_entity_snap_t snap;
    CHECK(!kova_sched_obs_read_cell(&worker, last, cutoff, 0, &snap));
    kova_sched_obs_retire(extra);
    kova_sched_obs_register(&worker, extra);
    CHECK(!extra->obs_slot && worker.missed_slots == 2);
    kova_sched_obs_retire(extra);
    for (unsigned i = 0; i < last; ++i) kova_sched_obs_retire(tasks + i);
    free(tasks);
    kova_sched_obs_destroy(&worker);
}

int main(void) {
    cursor_capacity();
    for (unsigned i = 0; i < 3; ++i) cleanup_pressure(i);
    ws_worker_t worker = {0};
    unsigned last[3] = {0};
    for (unsigned turn = 1; turn <= 100000; ++turn) {
        unsigned i = kova_ingress_select(&worker, 7, true, true, !(turn % 128), turn);
        if (i < 3) {
            CHECK(turn - last[i] <= 10);
            last[i] = turn;
            kova_ingress_served(&worker, i, turn);
        }
        for (unsigned j = 0; j < 3; ++j) CHECK(turn - last[j] < 10);
    }
    for (unsigned turn = 0; turn < 300; ++turn) {
        unsigned i = kova_ingress_select(&worker, 7, false, true, true, 110000 + turn);
        CHECK(i == 1 || i == 2);
        kova_ingress_served(&worker, i, 110000 + turn);
    }
    CHECK(worker.injection_age == 255);
    CHECK(kova_ingress_select(&worker, 7, true, true, false, 110301) == 0);
    worker = (ws_worker_t){0};
    CHECK(kova_ingress_select(&worker, 7, true, true, false, 19999) == 3);
    CHECK(kova_ingress_select(&worker, 7, true, true, false, 20000) == 0);
    kova_ingress_served(&worker, 0, 20000);
    CHECK(kova_ingress_select(&worker, 7, true, true, true, 20001) == 1);
    CHECK(kova_ingress_select(&worker, 5, true, false, true, 20001) == 2);
}
