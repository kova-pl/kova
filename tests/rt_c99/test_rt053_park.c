#include "rt053_fixture.h"
#include "rt_execution_facts.h"
#include "rt_stackless_internal.h"
#include <stdio.h>
#include <stdlib.h>
#include <time.h>

#define CHECK(x) do { if (!(x)) { fprintf(stderr, "park:%d %s\n", __LINE__, #x); abort(); } } while (0)

#ifdef KOVA_RT_TEST_HOOKS
#include <pthread.h>

static pthread_mutex_t gate = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t changed = PTHREAD_COND_INITIALIZER;
static rt053_hook_t stop;
static bool reached, proceed, departed;
static _Atomic unsigned published;
static void* owner;
static uint64_t generation;

static void await_flag(bool* flag) {
    struct timespec until;
    timespec_get(&until, TIME_UTC);
    until.tv_sec += 5;
    while (!*flag) CHECK(pthread_cond_timedwait(&changed, &gate, &until) == 0);
}

static void hook(rt053_hook_t point, void* task, uint64_t gen) {
    if (point == RT053_H_PRE_PUBLISH) atomic_fetch_add(&published, 1);
    if (point != stop) return;
    pthread_mutex_lock(&gate);
    owner = task;
    generation = gen;
    reached = true;
    pthread_cond_broadcast(&changed);
    await_flag(&proceed);
    departed = true;
    pthread_cond_broadcast(&changed);
    pthread_mutex_unlock(&gate);
}

typedef struct {
    keel_coro_frame_hdr_t hdr;
    void* channel;
    int op;
    int32_t status;
    int64_t value;
    _Atomic int polling, results;
} Probe;

static int32_t poll_wait(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    Probe* p = (Probe*)h;
    CHECK(atomic_fetch_add(&p->polling, 1) == 0);
    if (!h->state++) {
        CHECK(kova_chan1_sl_wait(ctx, p->channel, 42, &p->value, p->op != 0,
                                 p->op == 2, NULL, 0, &p->status, NULL));
        atomic_fetch_sub(&p->polling, 1);
        return KEEL_POLL_TAILCALL;
    }
    atomic_fetch_add(&p->results, 1);
    atomic_fetch_sub(&p->polling, 1);
    return KEEL_POLL_READY;
}

static int32_t drop(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)h; (void)ctx;
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    Probe* p = arg;
    keel_coro_frame_link(ctx, &p->hdr, poll_wait, drop, "rt053", sizeof(*p), 0);
    return &p->hdr;
}

static void exercise(int op, rt053_hook_t point) {
    Probe p = {.channel = kova_chan1_create(true), .op = op};
    CHECK(p.channel);
    if (op) CHECK(kova_chan1_try_op(p.channel, true, false, 17, NULL) == 1);
    void* sched = keel_sl_sched_create(2, 8);
    CHECK(sched);
    stop = point;
    published = 0;
    reached = proceed = departed = false;
    rt053_set_hook(hook);
    kova_sl_wave2_stats_reset();
#ifdef RT053_METER_ATTACHED
    KovaExecutionMeter meter;
    kova_meter_init(&meter, 42, 100, 100);
    CHECK(!kova_sl_spawn_metered(sched, (uintptr_t)init, &p, NULL, true, &meter));
#else
    CHECK(!keel_sl_sched_spawn_frame(sched, init, &p, NULL));
#endif
    pthread_mutex_lock(&gate);
    await_flag(&reached);
    pthread_mutex_unlock(&gate);
    bool early = point == RT053_H_PRE_COMMIT;
    CHECK(kova_tc_phase(kova_sl_tc_load(owner)) == (early ? KOVA_TC_ARMING : KOVA_TC_PARKED));
    CHECK(atomic_load(&((keel_sl_task_layout_t*)owner)->run.state) == (early ? 2 : 0));
    int64_t val = 0;
    CHECK(kova_chan1_try_op(p.channel, !op, false, 42, &val) == 1);
    if (op) CHECK(val == 17);
    if (early) CHECK(kova_tc_phase(kova_sl_tc_load(owner)) == KOVA_TC_EARLY_NOTIFIED);
    pthread_mutex_lock(&gate);
    proceed = true;
    pthread_cond_broadcast(&changed);
    await_flag(&departed);
    pthread_mutex_unlock(&gate);
    CHECK(keel_sl_sched_wait_idle(sched, 0) == 1);
    rt053_set_hook(NULL);
    CHECK(generation && published == 2 && p.results == 1 && p.status == 1);
    if (!op) CHECK(p.value == 42);
    if (op == 2) kova_chan1_finish_permit(p.channel, false, 0);
    kova_sl_wave2_stats_t stats;
    kova_sl_wave2_stats_read(&stats);
    CHECK(!stats.sched_gate_park && !stats.sched_gate_wake && stats.tc_park_atomic == 1);
#ifdef RT053_METER_ATTACHED
    CHECK(meter.phase == KOVA_FINISHED && meter.view.parked_ns > 0);
#endif
    keel_sl_sched_destroy(sched);
    kova_chan1_destroy(p.channel);
}
#endif

int main(void) {
    uint64_t word = kova_tc_pack(KOVA_TC_ARMING, true, 1, KOVA_TC_GEN_MAX);
    CHECK(kova_tc_gen(word) == KOVA_TC_GEN_MAX && kova_tc_inflight(word) == 1);
#ifdef KOVA_RT_TEST_HOOKS
    kova_sl_wave2_stats_enable(true);
    for (int op = 0; op < 3; ++op) {
        exercise(op, RT053_H_PRE_COMMIT);
        exercise(op, RT053_H_POST_COMMIT);
    }
#endif
    return 0;
}
