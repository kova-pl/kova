#include "rt_sched_internal.h"
#include <assert.h>

static void* child(void* arg) {
    return arg;
}

static void* sample(void* arg) {
    // The sole worker cannot run the queued child until this callback returns.
    int64_t mgr = *(int64_t*)arg;
    assert(keel_vthread_spawn_stackless(mgr, child, NULL) == KEEL_SPAWN_OK);
    ws_worker_t* worker = kova_sched_active_worker();
    assert(worker && worker->sched->stackless);
    keel_ws_sched_t* ws = (keel_ws_sched_t*)worker->sched;
    KovaRuntimePressureRawV1 raw;
    KovaPressureMetaV1 meta;
    assert(keel_ws_sched_pressure_v1(ws, &raw, &meta));
    assert(raw.active_tasks == 2 || (meta.unknown_flags & KOVA_PRESSURE_ACTIVE_TASKS));
    assert(raw.runqueue_depth == 1 || (meta.unknown_flags & KOVA_PRESSURE_RUNQUEUE_DEPTH));
    assert(!(meta.coverage_flags & meta.unknown_flags));
    assert((meta.coverage_flags | meta.unknown_flags) == KOVA_PRESSURE_ALL);
    return NULL;
}

int main(void) {
    int64_t mgr = keel_vthread_isolated_create(1, 2);
    assert(mgr && keel_vthread_spawn_stackless(mgr, sample, &mgr) == KEEL_SPAWN_OK);
    assert(keel_vthread_join(mgr, 0) == 1);
    assert(keel_vthread_completed(mgr) == 2);
    keel_vthread_destroy(mgr);
}
