#include "rt053_fixture.h"
#include "rt_execution_facts.h"
#include "rt_stackless_internal.h"
#include <stdio.h>
#include <stdlib.h>
#include <time.h>

#define CHECK(x) do { if (!(x)) { fprintf(stderr, "park:%d %s\n", __LINE__, #x); abort(); } } while (0)

#ifdef KOVA_RT_TEST_HOOKS
#include <pthread.h>

extern uint64_t kova_sl_pressure_depth(void*, uint64_t*, uint64_t*);
extern uint64_t kova_sl_pressure_frames(void*);

static pthread_mutex_t gate = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t changed = PTHREAD_COND_INITIALIZER;
static rt053_hook_t stop;
static bool reached, proceed, departed, committed;
static void* delay_until_idle;
static _Atomic unsigned recycled;
static _Atomic unsigned published;
static void* owner;
static uint64_t generation;
enum { NORMAL, EXHAUST, BEFORE_LINK, CLOSE_FIRST, CANCEL_FIRST, MATCH_FIRST, SHUTDOWN };
static int scenario;
extern void kova_sl_mark_canceled(void*);

static void await_flag(bool* flag) {
    struct timespec until;
    timespec_get(&until, TIME_UTC);
    until.tv_sec += 5;
    while (!*flag) CHECK(pthread_cond_timedwait(&changed, &gate, &until) == 0);
}

static void hook(rt053_hook_t point, void* task, uint64_t gen) {
    if (point == RT053_H_ARM_CAS && scenario == BEFORE_LINK)
        kova_sl_mark_canceled(task); /* No blocking under the channel lock. */
    if (point == RT053_H_CHANNEL_LINKED && scenario == EXHAUST)
        ((keel_sl_task_layout_t*)task)->run.budget = 0;
    if (point == RT053_H_PRE_PUBLISH) atomic_fetch_add(&published, 1);
    if (point == RT053_H_PRE_RECYCLE) atomic_fetch_add(&recycled, 1);
    if (point == RT053_H_POST_COMMIT) {
        pthread_mutex_lock(&gate);
        committed = true;
        pthread_cond_broadcast(&changed);
        pthread_mutex_unlock(&gate);
    }
    if (point == RT053_H_PRE_WAKE_CAS && delay_until_idle) {
        pthread_mutex_lock(&gate);
        proceed = true;
        pthread_cond_broadcast(&changed);
        pthread_mutex_unlock(&gate);
        CHECK(keel_sl_sched_wait_idle(delay_until_idle, 0) == 1);
        CHECK(!recycled && kova_tc_phase(kova_sl_tc_load(task)) == KOVA_TC_DONE);
    }
    if (point != stop) return;
    pthread_mutex_lock(&gate);
    owner = task;
    generation = gen;
    reached = true;
    pthread_cond_broadcast(&changed);
    if (scenario == SHUTDOWN) {
        pthread_mutex_unlock(&gate);
        uint64_t until = keel_monotonic_now_ns() + UINT64_C(5000000000);
        while (!kova_sl_task_is_force_destroy(task)) {
            CHECK(keel_monotonic_now_ns() < until);
            keel_wait_spin_yield();
        }
        return;
    }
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
        keel_coro_frame_hdr_t* child = kova_chan1_sl_wait(ctx, p->channel, 42, &p->value, p->op != 0,
                                 p->op == 2, NULL, 0, &p->status, NULL);
        if (scenario == BEFORE_LINK) {
            CHECK(!child && p->status == KEEL_SYNC_WAIT_CANCELED);
            atomic_fetch_add(&p->results, 1);
            atomic_fetch_sub(&p->polling, 1);
            return KEEL_POLL_READY;
        }
        CHECK(child);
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

static void exercise(int op, rt053_hook_t point, unsigned leases, bool delay) {
    Probe p = {.channel = kova_chan1_create(true), .op = op};
    CHECK(p.channel);
    if (op) CHECK(kova_chan1_try_op(p.channel, true, false, 17, NULL) == 1);
    void* sched = keel_sl_sched_create(2, 8);
    CHECK(sched);
    stop = point;
    delay_until_idle = delay ? sched : NULL;
    committed = false;
    published = recycled = 0;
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
    if (scenario == BEFORE_LINK) {
        CHECK(keel_sl_sched_wait_idle(sched, 0) == 1);
        keel_sl_sched_destroy(sched);
        CHECK(p.results == 1 && recycled == 1 && published == 1);
        rt053_set_hook(NULL);
        kova_chan1_destroy(p.channel);
        return;
    }
    pthread_mutex_lock(&gate);
    await_flag(&reached);
    pthread_mutex_unlock(&gate);
    if (scenario == SHUTDOWN) {
        keel_sl_sched_destroy(sched);
        CHECK(recycled == 1 && !p.polling && p.results <= 1);
        rt053_set_hook(NULL);
        kova_chan1_destroy(p.channel);
        return;
    }
    bool early = point != RT053_H_POST_COMMIT;
    bool immediate = point == RT053_H_CHANNEL_LINKED;
    for (unsigned i = 0; i < leases; ++i) {
        bool got;
        uint64_t gen;
        CHECK(kova_sl_tc_cancel_request(owner, &got, &gen) == KOVA_TC_CANCEL_LEASED);
        CHECK(got && gen == generation);
    }
    CHECK(kova_tc_phase(kova_sl_tc_load(owner)) == (early ? KOVA_TC_ARMING : KOVA_TC_PARKED));
    CHECK(atomic_load(&((keel_sl_task_layout_t*)owner)->run.state) == (early ? 2 : 0));
    void* raw = (void*)(uintptr_t)((keel_sl_task_layout_t*)owner)->sched;
    uint64_t held, registered;
    CHECK(kova_sl_pressure_depth(raw, &held, &registered) == !early);
    CHECK(!held && registered == 1);
    if (!immediate) CHECK(kova_sl_pressure_frames(raw) == ((sizeof(p) + 15u) & ~15u));
    int64_t val = 0;
    int expected = KEEL_WAIT_OK;
    if (scenario == CLOSE_FIRST) {
        kova_chan1_close(p.channel);
        expected = KEEL_SYNC_WAIT_CLOSED;
    } else if (scenario == CANCEL_FIRST) {
        CHECK(kova_sl_task_cancel_atomic(owner, false));
        expected = KEEL_SYNC_WAIT_CANCELED;
    }
    int32_t peer = kova_chan1_try_op(p.channel, !op, false, 42, &val);
    if (expected == KEEL_WAIT_OK || op) CHECK(peer == KEEL_WAIT_OK);
    if (op) CHECK(val == 17);
    if (scenario >= CLOSE_FIRST) {
        kova_chan1_close(p.channel);
        CHECK(kova_sl_task_cancel_atomic(owner, false));
    }
    if (early && !delay) CHECK(kova_tc_phase(kova_sl_tc_load(owner)) == KOVA_TC_EARLY_NOTIFIED);
    pthread_mutex_lock(&gate);
    proceed = true;
    pthread_cond_broadcast(&changed);
    await_flag(&departed);
    if (leases) await_flag(&committed);
    pthread_mutex_unlock(&gate);
    while (leases) {
        CHECK(kova_tc_phase(kova_sl_tc_load(owner)) == KOVA_TC_READY_HELD);
        CHECK(published == 1 && !p.results);
        CHECK(!kova_sl_pressure_depth(raw, &held, &registered) && held == 1 && !registered);
        CHECK(kova_sl_tc_cancel_lease_release(owner, generation) == (--leases == 0));
        if (!leases) {
            kova_sl_publish_claimed(raw, owner, generation, KOVA_READY_NOTIFY);
        }
    }
    CHECK(keel_sl_sched_wait_idle(sched, 0) == 1);

    CHECK(!kova_sl_pressure_depth(raw, &held, &registered) && !held && !registered);
    CHECK(!kova_sl_pressure_frames(raw));
    keel_sl_sched_layout_t* layout = raw;
    CHECK(!atomic_load(&layout->active) && !atomic_load(&layout->cleanup_count));
    CHECK(!atomic_load(&layout->ready_count));
    keel_sl_sched_destroy(sched);
    CHECK(generation && published == (immediate ? 1 : 2) && p.results == 1 && p.status == expected);
    if (!op) CHECK(p.value == (expected == KEEL_WAIT_OK ? 42 : 0));
    if (op == 2 && expected == KEEL_WAIT_OK) kova_chan1_finish_permit(p.channel, false, 0);
    kova_sl_wave2_stats_t stats;
    kova_sl_wave2_stats_read(&stats);
    CHECK(!stats.sched_gate_park && !stats.sched_gate_wake && stats.tc_park_atomic == !immediate);
#ifdef RT053_METER_ATTACHED
    CHECK(meter.phase == KOVA_FINISHED && (immediate ? meter.view.parked_ns == 0 : meter.view.parked_ns > 0));
#endif
    rt053_set_hook(NULL);
    CHECK(recycled == 1);
    kova_chan1_destroy(p.channel);
}
#endif

extern void* kova_sl_sched_alloc(size_t, size_t);

#ifdef KOVA_RT_TEST_HOOKS
extern int32_t kova_sl_wait_wake_cancel(void*);
extern int32_t kova_sl_wait_wake_gen(void*, int32_t, uint32_t);
extern uint32_t kova_sl_task_begin_wait_gen_task(struct sl_task_view*);
extern void kova_sl_legacy_idle(void*, bool);
extern void (*kova_sl_test_cancel_interleave)(void*, bool);

static uint64_t delayed_lease;
static bool invalidate;

static void switch_to_legacy(void* task, bool draining) {
    if (draining) {
        /* The other canceler can drop its lease without taking S_GATE. */
        CHECK(delayed_lease && kova_tc_inflight(kova_sl_tc_load(task)) == 1);
        CHECK(!kova_sl_tc_cancel_lease_release(task, delayed_lease));
        delayed_lease = 0;
        return;
    }
    /* After dispatch chose atomic, resume the owner and park it again
     * before either canceler increments the lease count. */
    CHECK(kova_sl_task_get_wait_mode(task) == KOVA_WAIT_MODE_ATOMIC);
    uint64_t gen = kova_tc_gen(kova_sl_tc_load(task));
    CHECK(kova_sl_tc_wake_gen(task, gen) == KOVA_TC_WAKE_PUBLISH);
    CHECK(kova_sl_tc_claim_scheduled(task));
    kova_sl_task_set_wait_mode(task, KOVA_WAIT_MODE_LEGACY, 0);
    if (invalidate) CHECK(kova_sl_task_begin_wait_gen_task(task));
    kova_sl_legacy_idle(task, true);
    kova_sl_tc_force_parked_locked(task);
    CHECK(kova_sl_tc_cancel_request(task, NULL, &delayed_lease) == KOVA_TC_CANCEL_LEASED);
}

static void stale_cancel(bool by_gen, bool change_gen) {
    keel_sl_sched_layout_t* s = kova_sl_sched_alloc(176, 1);
    CHECK(s);
    void* t = kova_sl_task_alloc_for_sched(s, 256);
    CHECK(t && kova_sl_tc_claim_scheduled(t));
    uint32_t wait_gen = kova_sl_task_begin_wait_gen_task(t);
    uint64_t gen = kova_sl_tc_begin_arm(t, NULL);
    CHECK(wait_gen && gen);
    kova_sl_task_set_wait_mode(t, KOVA_WAIT_MODE_ATOMIC, gen);
    CHECK(kova_sl_tc_commit_park(t, gen) == KOVA_TC_PARK_PARKED);

    invalidate = change_gen;
    kova_sl_test_cancel_interleave = switch_to_legacy;
    int32_t result = by_gen ? kova_sl_wait_wake_gen(t, -1073741824, wait_gen)
                            : kova_sl_wait_wake_cancel(t);
    CHECK(result == !change_gen && s->ready_count == !change_gen);
    CHECK(delayed_lease && kova_tc_inflight(kova_sl_tc_load(t)) == 1);
    if (change_gen) CHECK(kova_sl_wait_wake_cancel(t) == 1);
    CHECK(s->ready_count == 1 && s->ready_head == (uintptr_t)t && s->ready_tail == (uintptr_t)t);
    /* The workerless queue lets us drive the gated scheduler step directly. */
    kova_sl_tc_force_scheduled_locked(t);
    kova_sl_test_cancel_interleave = NULL;
    CHECK(!delayed_lease && !kova_tc_inflight(kova_sl_tc_load(t)));
    CHECK(kova_sl_tc_is_cancel_requested(t) && kova_sl_tc_claim_scheduled(t));
    CHECK(kova_sl_tc_complete_direct(t));
    kova_sl_task_free(t);
    kova_sl_sched_free(s);
}
#endif

static void boundaries(void) {
    void* s = kova_sl_sched_alloc(176, 2);
    void* t = kova_sl_task_alloc_for_sched(s, 256);
    CHECK(t && kova_sl_tc_claim_scheduled(t));
    uint64_t old = kova_sl_tc_begin_arm(t, NULL);
    CHECK(kova_sl_tc_abort_arm(t, old) == KOVA_TC_ABORT_OK);
    uint64_t gen = kova_sl_tc_begin_arm(t, NULL);
    kova_sl_wait_wake_ctrl(t, old, 4);
    kova_sl_wait_wake_ctrl(t, 0, 4);
    CHECK(!atomic_load(&((keel_sl_task_layout_t*)t)->status));
    CHECK(kova_tc_phase(kova_sl_tc_load(t)) == KOVA_TC_ARMING);
    kova_sl_tc_test_set_inflight(t, KOVA_TC_INFLIGHT_MAX);
    CHECK(kova_sl_tc_cancel_request(t, NULL, NULL) == KOVA_TC_CANCEL_OVERFLOW);
    CHECK(kova_sl_tc_wake_gen(t, gen) == KOVA_TC_WAKE_EARLY);
    CHECK(!kova_sl_tc_begin_arm(t, NULL));
    CHECK(kova_tc_inflight(kova_sl_tc_load(t)) == KOVA_TC_INFLIGHT_MAX);
    kova_sl_tc_test_set_inflight(t, 0);
    CHECK(kova_sl_tc_abort_arm(t, gen) == KOVA_TC_ABORT_OK);
    kova_sl_tc_test_set_gen(t, KOVA_TC_GEN_MAX - 1);
    CHECK(!kova_sl_tc_begin_arm(t, NULL));
    CHECK(kova_sl_tc_complete_direct(t));
    kova_sl_task_free(t);
    kova_sl_sched_free(s);
}

int main(void) {
    boundaries(); /* E11, E13, E14 */
    uint64_t word = kova_tc_pack(KOVA_TC_ARMING, true, 1, KOVA_TC_GEN_MAX);
    CHECK(kova_tc_gen(word) == KOVA_TC_GEN_MAX && kova_tc_inflight(word) == 1);
#ifdef KOVA_RT_TEST_HOOKS
    stale_cancel(false, false);
    stale_cancel(true, false);
    stale_cancel(true, true);
    kova_sl_wave2_stats_enable(true);
    for (int op = 0; op < 3; ++op) {
        scenario = NORMAL;
        exercise(op, RT053_H_CHANNEL_LINKED, 0, false); /* E1 */
        exercise(op, RT053_H_PRE_COMMIT, 0, false);     /* E2 */
        exercise(op, RT053_H_POST_COMMIT, 0, false);    /* E3 */
        exercise(op, RT053_H_PRE_COMMIT, 1, false);     /* E4 */
        exercise(op, RT053_H_PRE_COMMIT, 2, false);     /* E5 */
        exercise(op, RT053_H_CHANNEL_LINKED, 0, true);  /* E6, E12 */
        scenario = EXHAUST;
        exercise(op, RT053_H_POST_COMMIT, 0, false);    /* E7 */
        scenario = BEFORE_LINK;
        exercise(op, RT053_H_CHANNEL_LINKED, 0, false); /* E8 */
        for (scenario = CLOSE_FIRST; scenario <= MATCH_FIRST; ++scenario)
            exercise(op, RT053_H_PRE_COMMIT, 0, false); /* E9 */
        scenario = SHUTDOWN;
        exercise(op, RT053_H_PRE_COMMIT, 0, false);     /* E10 */
    }
#endif
    return 0;
}
