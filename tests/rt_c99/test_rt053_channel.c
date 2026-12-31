#include "rt053_fixture.h"
#include "rt_stackless_internal.h"
#include <stdio.h>
#include <stdlib.h>

#define CHECK(x) do { if (!(x)) { fprintf(stderr, "channel:%d %s\n", __LINE__, #x); abort(); } } while (0)

extern int32_t kova_sl_wait_wake_cancel(void* task);

typedef struct {
    keel_coro_frame_hdr_t hdr;
    keel_mpmc_chan_t* ch;
    bool send;
    _Atomic(void*) linked;
    int64_t value, status;
    int results;
} Probe;

static int32_t poll_channel(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    Probe* p = (Probe*)h;
    if (!h->state++) {
        int rc = p->send ? keel_sl_chan_send_arm((intptr_t)p->ch, 42)
                         : keel_sl_chan_recv_arm((intptr_t)p->ch, (intptr_t)&p->value);
        CHECK(rc == KEEL_SL_PENDING);
        CHECK(kova_sl_task_get_wait_mode(ctx->sched_task_view) == KOVA_WAIT_MODE_ATOMIC);
        atomic_store(&p->linked, ctx->sched_task_view);
        return KEEL_POLL_PENDING;
    }
    p->status = keel_sl_last_status();
    ++p->results;
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    Probe* p = arg;
    keel_coro_frame_link(ctx, &p->hdr, poll_channel, NULL, "rt053.channel", sizeof(*p), 0);
    return &p->hdr;
}

enum { MATCH, CLOSE, CANCEL, SHUTDOWN };

static void exercise(size_t capacity, bool send, int action) {
    Probe p = {.ch = keel_mpmc_chan_create(capacity), .send = send, .value = -1};
    CHECK(p.ch);
    if (send) {
        for (size_t i = 0; i < capacity; ++i) CHECK(keel_mpmc_chan_try_send(p.ch, 17));
    }
    void* sched = keel_sl_sched_create(2, 8);
    CHECK(sched && !keel_sl_sched_spawn_frame(sched, init, &p, NULL));
    uint64_t until = keel_monotonic_now_ns() + UINT64_C(5000000000);
    void* task;
    while (!(task = atomic_load(&p.linked))) {
        CHECK(keel_monotonic_now_ns() < until);
        keel_wait_spin_yield();
    }
    while (kova_tc_phase(kova_sl_tc_load(task)) != KOVA_TC_PARKED) {
        CHECK(keel_monotonic_now_ns() < until);
        keel_wait_spin_yield();
    }
    int64_t value = 0;
    if (action == MATCH) {
        if (send) {
            CHECK(keel_mpmc_chan_try_recv(p.ch, &value));
            CHECK(value == (capacity ? 17 : 42));
        } else CHECK(keel_mpmc_chan_try_send(p.ch, 42));
    } else if (action == CLOSE) keel_mpmc_chan_close(p.ch);
    else if (action == CANCEL) CHECK(kova_sl_wait_wake_cancel(task));
    if (action != SHUTDOWN) {
        CHECK(keel_sl_sched_wait_idle(sched, 0) == 1);
    }
    keel_sl_sched_destroy(sched);
    if (action != SHUTDOWN) {
        CHECK(p.results == 1);
        CHECK(p.status == (action == MATCH ? KEEL_WAIT_OK :
                          action == CLOSE ? KEEL_SYNC_WAIT_CLOSED : KEEL_SYNC_WAIT_CANCELED));
        CHECK(p.value == (!send && action == MATCH ? 42 : -1));
        if (action == MATCH && send && capacity) {
            for (size_t i = 0; i < capacity; ++i) {
                CHECK(keel_mpmc_chan_try_recv(p.ch, &value));
                CHECK(value == (i + 1 == capacity ? 42 : 17));
            }
        }
    }
    keel_mpmc_chan_close(p.ch);
    keel_mpmc_chan_destroy(p.ch);
}

int main(void) {
    const size_t capacities[] = {0, 1, 2, 64, 1024};
    for (size_t i = 0; i < sizeof(capacities) / sizeof(*capacities); ++i)
        for (int send = 0; send <= 1; ++send)
            for (int action = MATCH; action <= SHUTDOWN; ++action)
                exercise(capacities[i], send, action);
    return 0;
}
