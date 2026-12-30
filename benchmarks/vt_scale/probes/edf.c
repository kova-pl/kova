// E1 exercises the EDF queue on its sole owner, with no concurrent dispatch
// of synthetic task records. Deadlines are independent of cancellation.
#include "rt_sched_internal.h"
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>

typedef struct {
    keel_sl_task_layout_t *items;
    uint64_t *late;
    size_t n, completed, background, missed;
    uint64_t sum, elapsed;
    int status;
} load;

static void saturate(void *arg) {
    load *run = arg;
    ws_worker_t *owner = kova_sched_active_worker();
    if (!owner) return;
    uint64_t start = keel_monotonic_now_ns();
    for (size_t i = 0; i < run->n; ++i) {
        keel_sl_task_layout_t *job = &run->items[i];
        job->sched_priority = i % 4;
        job->sched_deadline_ns = start + (1 + (i * 17) % 32) * 100000;
        if (!kova_sched_edf_enqueue(owner, job)) {
            if (!i) run->status = 77;
            return;
        }
    }
    while (run->completed < run->n) {
        keel_sl_task_layout_t *job = kova_sched_edf_try_take(owner);
        if (!job) return;
        size_t i = job - run->items;
        if (i >= run->n || !job->sched_deadline_ns) return;
        uint64_t now = keel_monotonic_now_ns();
        if (now > job->sched_deadline_ns) {
            ++run->missed;
            run->late[run->completed] = now - job->sched_deadline_ns;
        }
        if (!job->sched_priority) ++run->background;
        job->sched_deadline_ns = 0;
        run->sum += i + 1;
        ++run->completed;
    }
    run->elapsed = keel_monotonic_now_ns() - start;
    run->status = 0;
}

int main(void) {
    size_t n = strtoul(getenv("VT_N"), NULL, 10);
    load run = {.n = n, .items = calloc(n, sizeof(keel_sl_task_layout_t)),
                .late = calloc(n, sizeof(uint64_t)), .status = 2};
    keel_sched_options_t options = {.flags = 1};
    keel_ws_sched_t *pool = kova_ws_create_with_options(1, 0, &options);
    if (!pool || !run.items || !run.late) return 1;
    if (keel_ws_sched_spawn(pool, saturate, &run) != KEEL_SPAWN_OK ||
        !keel_ws_sched_wait_idle(pool, keel_monotonic_now_ns() + 200000000000ULL)) return 3;
    if (run.status) return run.status;
    keel_ws_sched_destroy(pool);
    printf("result %" PRIu64 " %zu %" PRIu64 " %zu %zu\n",
           run.elapsed, run.completed, run.sum, run.missed, run.background);
    for (size_t i = 0; i < n; ++i) printf("%" PRIu64 "\n", run.late[i]);
    free(run.items);
    free(run.late);
    return 0;
}
