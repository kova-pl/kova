#include "kova/runtime/rt_keel_abi.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_conc.h"
#include <assert.h>
#include <sched.h>
#include <stdatomic.h>

typedef struct {
    keel_coro_frame_hdr_t frame;
    keel_completion_t done;
    atomic_bool waiting;
    int32_t slept;
    int64_t deadline;
} pair;

static void wait_for_peer(void *arg) {
    pair *p = arg;
    atomic_store(&p->waiting, true);
    assert(keel_completion_wait(&p->done, NULL, p->deadline) == KEEL_WAIT_OK);
}

static int32_t signal_peer(keel_coro_frame_hdr_t *frame, keel_task_ctx_t *ctx) {
    (void)ctx;
    pair *p = (pair *)frame;
    assert(p->slept == 0);
    keel_completion_complete(&p->done);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t *sleep_then_signal(keel_task_ctx_t *ctx, void *arg, void *out) {
    (void)out;
    pair *p = arg;
    keel_coro_frame_link(ctx, &p->frame, signal_peer, NULL, "signal", sizeof(p->frame), 0);
    return keel_sl_sleep_init(ctx, 10000000, &p->slept);
}

static void test_timer_assistance(void) {
    int64_t manager = keel_vthread_isolated_create(1, 2);
    pair p = {.deadline = keel_monotonic_now_ns() + 5000000000LL, .slept = -1};
    keel_completion_init(&p.done);
    assert(manager && keel_vthread_spawn_native(manager, wait_for_peer, &p) == KEEL_SPAWN_OK);
    while (!atomic_load(&p.waiting)) {
        assert(keel_monotonic_now_ns() < (uint64_t)p.deadline);
        sched_yield();
    }
    assert(keel_vthread_spawn_stackless_frame(manager, sleep_then_signal, &p, NULL) == KEEL_SPAWN_OK);
    assert(keel_vthread_join(manager, p.deadline));
    assert(keel_vthread_completed(manager) == 2);
    keel_vthread_destroy(manager);
}

static void *signal_now(void *arg) {
    pair *p = arg;
    keel_completion_complete(&p->done);
    return NULL;
}

static void test_saturated_workers(void) {
    int64_t manager = keel_vthread_isolated_create(2, 4);
    int64_t deadline = keel_monotonic_now_ns() + 5000000000LL;
    pair peers[2] = {0};
    assert(manager);
    for (int i = 0; i < 2; ++i) {
        peers[i].deadline = deadline;
        keel_completion_init(&peers[i].done);
        assert(keel_vthread_spawn_native(manager, wait_for_peer, &peers[i]) == KEEL_SPAWN_OK);
    }
    // Both native dispatches must be live before either producer is admitted.
    while (!atomic_load(&peers[0].waiting) || !atomic_load(&peers[1].waiting)) {
        assert(keel_monotonic_now_ns() < (uint64_t)deadline);
        sched_yield();
    }
    for (int i = 0; i < 2; ++i)
        assert(keel_vthread_spawn_stackless(manager, signal_now, &peers[i]) == KEEL_SPAWN_OK);
    assert(keel_vthread_join(manager, deadline));
    assert(keel_vthread_completed(manager) == 4);
    keel_vthread_destroy(manager);
}

typedef struct {
    keel_completion_t request, reply;
    int64_t deadline;
} exchange;

static void requester(void *arg) {
    exchange *x = arg;
    assert(keel_completion_wait(&x->request, NULL, x->deadline) == KEEL_WAIT_OK);
    keel_completion_complete(&x->reply);
}

static void responder(void *arg) {
    exchange *x = arg;
    keel_completion_complete(&x->request);
    // The first callback must return from its park before this one returns.
    assert(keel_completion_wait(&x->reply, NULL, x->deadline) == KEEL_WAIT_OK);
}

static void test_native_exchange(void) {
    int64_t manager = keel_vthread_isolated_create(1, 2);
    exchange x = {.deadline = keel_monotonic_now_ns() + 5000000000LL};
    keel_completion_init(&x.request);
    keel_completion_init(&x.reply);
    assert(manager && keel_vthread_spawn_native(manager, requester, &x) == KEEL_SPAWN_OK);
    assert(keel_vthread_spawn_native(manager, responder, &x) == KEEL_SPAWN_OK);
    assert(keel_vthread_join(manager, x.deadline));
    assert(keel_vthread_completed(manager) == 2);
    keel_vthread_destroy(manager);
}

int main(void) {
    test_timer_assistance();
    test_saturated_workers();
    test_native_exchange();
    return 0;
}
