#include "rt_sched_internal.h"
#include <stdlib.h>

#define CHECK(x) do { if (!(x)) abort(); } while (0)
extern keel_sl_sched_t* kova_sl_attach(keel_ws_sched_t*, size_t);
extern int32_t kova_sl_wait_wake_gen(void*, int32_t, uint32_t);
extern void kova_sl_pressure_snapshot(void*, int64_t*);

static unsigned calls;
static uint32_t choose(void* context, const keel_sched_submit_view_t* view) {
    (void)context;
    const KovaExecutionFactsViewV1* facts = kova_sched_policy_facts();
    CHECK(facts && facts->task_id == 123);
    if (!calls++) {
        CHECK(facts->fuel == 8 && !facts->capabilities);
    } else {
        CHECK(facts->fuel == 5 && facts->capabilities == KOVA_CAP_POLL);
        CHECK(facts->cpu_ns || (facts->unknown_flags & KOVA_FACT_CPU));
        CHECK(facts->parked_ns || (facts->unknown_flags & KOVA_FACT_PARKED));
    }
    return view->worker_count; /* invalid, runtime must fall back */
}

typedef struct {
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    void* task;
} Probe;

static void resume(void* raw) {
    Probe* p = raw;
    CHECK(!kova_sched_policy_facts());
    if (p->task) {
        p->resume = NULL;
        return;
    }
    p->task = keel_sl_current_ctx()->sched_task_view;
    CHECK(!kova_sl_meter_checkpoint(3, 0, KOVA_CAP_POLL));
    for (volatile int i = 0; i < 100000; ++i) {}
    keel_sl_park_commit(keel_sl_current_ctx(), KEEL_SL_PARK_WAIT_OP, 0, NULL, NULL);
}

static void* entry(void* arg) { return arg; }

int main(void) {
    for (unsigned edf = 0; edf <= 1; ++edf) {
        calls = 0;
        keel_sched_policy_t policy = {.abi_version = 1, .struct_size = sizeof(policy),
                                       .choose_target = choose};
        keel_sched_options_t options = {.flags = edf, .policy = &policy};
        keel_ws_sched_t* pool = kova_ws_create_with_options(2, 2, &options);
        CHECK(pool);
        keel_sl_sched_t* s = kova_sl_attach(pool, 2);
        Probe p = {resume, NULL, NULL};
        KovaExecutionMeter m;
        kova_meter_init(&m, 123, 8, 0);
        CHECK(s && !kova_sl_spawn_metered(s, (uintptr_t)entry, &p, NULL, false, &m));
        CHECK(!kova_sched_policy_facts());
        uint64_t until = keel_monotonic_now_ns() + 3000000000;
        int64_t snapshot[7];
        do {
            kova_sl_pressure_snapshot(s, snapshot);
            CHECK(keel_monotonic_now_ns() < until);
        } while (snapshot[3] != 1);
        for (volatile int i = 0; i < 100000; ++i) {}
        kova_sl_wait_wake_gen(p.task, 0, kova_sl_task_wait_gen(p.task));
        CHECK(!kova_sched_policy_facts());
        CHECK(keel_sl_sched_wait_idle(s, (int64_t)until));
        keel_sl_sched_destroy(s);
        keel_ws_sched_destroy(pool);
        CHECK(calls == 2 && m.phase == KOVA_FINISHED);
    }
}
