#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_keel_abi.h"
#include "kova/runtime/rt_sync.h"
#include "kova/runtime/rt_conc.h"
#include "kova/runtime/rt_io.h"
#include "../../runtime/native/rt_sched_sync_internal.h"
#include <stdio.h>
#include <stdlib.h>

#define CHECK(expr) do { if (!(expr)) { \
    fprintf(stderr, "%s:%d: %s\n", __FILE__, __LINE__, #expr); abort(); \
} } while (0)

_Static_assert(sizeof(RuntimePressureVector) == 64, "pressure vector size");
_Static_assert(_Alignof(RuntimePressureVector) == 64, "pressure vector alignment");

typedef struct {
    atomic_bool started, release;
    unsigned normal, cleanup;
} backlog_t;

static void hold_worker(void* arg) {
    backlog_t* b = arg;
    atomic_store(&b->started, true);
    while (!atomic_load(&b->release)) keel_wait_spin_yield();
}

static void normal(void* arg) { ++((backlog_t*)arg)->normal; }

static void cleanup(void* arg) {
    backlog_t* b = arg;
    CHECK(keel_vthread_worker_index() == 0); /* No inline fallback. */
    CHECK(!b->normal);
    keel_coro_yield();
    CHECK(!b->normal);
    ++b->cleanup;
}

/* Measure latency in dispatches, independent of host timer resolution. */
static void test_backlog(unsigned depth) {
    backlog_t b = {0};
    keel_ws_sched_t* ws = keel_ws_sched_create(1, depth + 1);
    CHECK(ws);
    keel_ws_sched_set_freeze(ws, true);
    CHECK(keel_ws_sched_spawn(ws, hold_worker, &b) == KEEL_SPAWN_OK);
    while (!atomic_load(&b.started)) keel_wait_spin_yield();
    for (unsigned i = 0; i < depth; ++i)
        CHECK(keel_ws_sched_spawn(ws, normal, &b) == KEEL_SPAWN_OK);
    CHECK(keel_ws_sched_spawn(ws, normal, &b) == KEEL_SPAWN_OVERLOADED);
    for (uint8_t lane = 1; lane < KEEL_ADMISSION_LANES; ++lane)
        keel_ws_sched_run_cleanup(ws, lane, cleanup, &b);
    CHECK(keel_ws_sched_stats(ws).active_tasks == depth + 4);
    RuntimePressureVector v;
    CHECK(keel_ws_sched_pressure(ws, &v));
    CHECK(v.active_tasks == depth + 4 && v.runqueue_depth == depth + 3);
    CHECK(v.runnable_ppm == 1000000 && !v.io_waiters && !v.channel_waiters);
    CHECK(v.cleanup_in_use == 3 && v.overload_rejections == 1);
    atomic_store(&b.release, true);
    CHECK(keel_ws_sched_wait_idle(ws, 0));
    CHECK(b.cleanup == 3 && b.normal == depth);
    CHECK(keel_ws_sched_pressure(ws, &v));
    CHECK(!v.active_tasks && !v.runqueue_depth && !v.runnable_ppm && !v.cleanup_in_use);
    CHECK(v.overload_rejections == 1 && v.steals == 0);
    CHECK(keel_ws_sched_spawn(ws, normal, &b) == KEEL_SPAWN_OK);
    keel_ws_sched_destroy(ws);
}

typedef struct {
    backlog_t backlog;
    keel_ws_sched_t* ws;
    keel_completion_t wake;
} handoff_t;

static void await_handoff(void* arg) {
    handoff_t* h = arg;
    CHECK(keel_completion_wait(&h->wake, NULL, 0) == KEEL_WAIT_OK);
    normal(&h->backlog);
}

static void fill_deque(void* arg) {
    handoff_t* h = arg;
    for (unsigned i = 0; i < 30; ++i)
        CHECK(keel_ws_sched_spawn(h->ws, normal, &h->backlog) == KEEL_SPAWN_OK);
    keel_completion_signal(&h->wake);
    keel_ws_sched_run_cleanup(h->ws, KEEL_CLEANUP_CANCEL_PROPAGATION, cleanup, &h->backlog);
}

static void test_handoff_priority(void) {
    handoff_t h = {.ws = keel_ws_sched_create(1, 32)};
    CHECK(h.ws);
    keel_ws_sched_set_freeze(h.ws, false);
    keel_completion_init(&h.wake);
    CHECK(keel_ws_sched_spawn(h.ws, await_handoff, &h) == KEEL_SPAWN_OK);
    CHECK(keel_ws_sched_spawn(h.ws, fill_deque, &h) == KEEL_SPAWN_OK);
    CHECK(keel_ws_sched_wait_idle(h.ws, 0));
    CHECK(h.backlog.cleanup == 1 && h.backlog.normal == 31);
    keel_ws_sched_destroy(h.ws);
}

enum operation { CHANNEL, SPAWN, IO, MIXED_STACKS };
typedef struct {
    backlog_t barrier;
    keel_ws_sched_t* ws;
    enum operation op;
    unsigned iterations, peer_at;
} hot_t;

static void peer(void* arg) {
    hot_t* hot = arg;
    if (hot->op == MIXED_STACKS) keel_coro_yield();
    hot->peer_at = hot->iterations;
}

static void busy(void* arg) {
    hot_t* hot = arg;
    hold_worker(&hot->barrier);
    keel_mpmc_chan_t* ch = keel_mpmc_chan_create(2);
    keel_io_loop_t* loop = keel_io_loop_create_simulated();
    keel_iobuf_t* buf = keel_iobuf_alloc(4);
    CHECK(ch && loop && buf);
    for (; hot->iterations < 512; ++hot->iterations) {
        if (hot->op == CHANNEL || hot->op == MIXED_STACKS) {
            int64_t value;
            CHECK(keel_mpmc_chan_send_wait(ch, 42, NULL, 0) == KEEL_WAIT_OK);
            CHECK(keel_mpmc_chan_recv_wait(ch, &value, NULL, 0) == KEEL_WAIT_OK && value == 42);
        } else if (hot->op == SPAWN) {
            /* Admission stays full until the peer gets CPU time. */
            keel_spawn_err_t status = keel_ws_sched_spawn(hot->ws, normal, &hot->barrier);
            CHECK(status == KEEL_SPAWN_OVERLOADED || (hot->peer_at && status == KEEL_SPAWN_OK));
        } else {
            keel_inflight_io_t* io = keel_io_submit_read(loop, -1, &buf, 0);
            keel_io_result_t result = {1, KEEL_IO_OK};
            CHECK(io && keel_io_sim_post_cqe(loop, keel_io_inflight_id(io), result));
            CHECK(keel_io_reap_orphans(loop) == 0); /* Pump the simulated CQ. */
            CHECK(keel_io_await_inflight(io, &result, &buf) == KEEL_IO_OK);
        }
    }
    CHECK(keel_iobuf_free(buf) && keel_io_loop_destroy(loop));
    keel_mpmc_chan_destroy(ch);
}

static void test_budget(enum operation op, bool freeze) {
    hot_t hot = {.ws = keel_ws_sched_create(1, 2), .op = op};
    CHECK(hot.ws);
    keel_ws_sched_set_freeze(hot.ws, freeze);
    CHECK(keel_ws_sched_spawn(hot.ws, busy, &hot) == KEEL_SPAWN_OK);
    while (!atomic_load(&hot.barrier.started)) keel_wait_spin_yield();
    /* Put this peer on the ordinary resumed queue after its first turn. */
    if (op == MIXED_STACKS) keel_ws_sched_set_freeze(hot.ws, false);
    CHECK(keel_ws_sched_spawn(hot.ws, peer, &hot) == KEEL_SPAWN_OK);
    atomic_store(&hot.barrier.release, true);
    CHECK(keel_ws_sched_wait_idle(hot.ws, 0));
    CHECK(hot.peer_at > 0 && hot.peer_at < 128);
    keel_ws_sched_destroy(hot.ws);
}

typedef struct {
    keel_io_loop_t* loop;
    keel_mpmc_chan_t* channel;
    _Atomic uint64_t id;
} blocked_t;

static void wait_io(void* arg) {
    blocked_t* b = arg;
    keel_iobuf_t* buf = keel_iobuf_alloc(4);
    keel_inflight_io_t* io = keel_io_submit_read(b->loop, -1, &buf, 0);
    CHECK(io && !buf);
    atomic_store(&b->id, keel_io_inflight_id(io));
    keel_io_result_t result;
    CHECK(keel_io_await_inflight(io, &result, &buf) == KEEL_IO_OK);
    CHECK(result.transferred == 1 && keel_iobuf_free(buf));
}

static void wait_channel(void* arg) {
    blocked_t* b = arg;
    int64_t value;
    CHECK(keel_mpmc_chan_recv_wait(b->channel, &value, NULL, 0) == KEEL_WAIT_OK);
    CHECK(value == 42);
}

/* Leave exactly one charge until the next operation yields. */
static void spend_budget(keel_mpmc_chan_t* empty) {
    int64_t value;
    for (unsigned i = 0; i < 127; ++i) CHECK(!keel_mpmc_chan_try_recv(empty, &value));
}

enum receiver_state { NEW_RECEIVER, PINNED_RECEIVER, FROZEN_RECEIVER };
typedef struct {
    backlog_t barrier;
    keel_mpmc_chan_t* channel;
    keel_cancel_state_t cancel;
    keel_completion_t start;
    enum receiver_state receiver;
    bool cancel_first, parked, finished;
} select_pair_t;

static void budget_sender(void* arg) {
    select_pair_t* pair = arg;
    hold_worker(&pair->barrier);
    if (pair->receiver == FROZEN_RECEIVER) keel_completion_signal(&pair->start);
    spend_budget(pair->channel);
    if (pair->cancel_first) {
        int64_t value;
        CHECK(!keel_mpmc_chan_try_recv(pair->channel, &value));
        keel_cancel_trigger(&pair->cancel);
    } else {
        CHECK(keel_mpmc_chan_send_wait(pair->channel, 42, NULL, 0) == KEEL_WAIT_OK);
    }
    CHECK(pair->parked);
}

static void note_select_park(void* arg, keel_switch_stage_t stage) {
    if (stage == KEEL_SWITCH_BEFORE_PARK) ((select_pair_t*)arg)->parked = true;
}

static void select_receiver(void* arg) {
    select_pair_t* pair = arg;
    if (pair->receiver == FROZEN_RECEIVER) CHECK(keel_completion_wait(&pair->start, NULL, 0) == KEEL_WAIT_OK);
    /* An enclosing scope may already hold a pin when select starts. */
    if (pair->receiver == PINNED_RECEIVER) keel_coro_pin_freeze();
    int64_t value = -1;
    size_t winner = KEEL_SELECT_NO_ARM;
    keel_select_arm_t arms[] = {
        {.kind = KEEL_SELECT_CANCEL, .as.cancel = &pair->cancel},
        {.kind = KEEL_SELECT_RECV, .as.recv = {pair->channel, &value}},
    };
    keel_carrier_set_switch_observer(note_select_park, pair);
    keel_wait_status_t status = keel_select_wait(arms, 2, NULL, 0, &winner);
    keel_carrier_set_switch_observer(NULL, NULL);
    if (pair->receiver == PINNED_RECEIVER) keel_coro_unpin_freeze();
    if (pair->cancel_first) CHECK(status == KEEL_SYNC_WAIT_CANCELED && winner == 0 && value == -1);
    else CHECK(status == KEEL_WAIT_OK && winner == 1 && value == 42);
    pair->finished = true;
}

static void test_budget_select_drain(enum receiver_state receiver, bool cancel_first) {
    if (!KEEL_CORO_FREEZE_SUPPORTED) return;
    keel_ws_sched_t* ws = keel_ws_sched_create(1, 2);
    select_pair_t pair = {.channel = keel_mpmc_chan_create(1), .cancel_first = cancel_first,
                          .receiver = receiver};
    CHECK(ws && pair.channel);
    keel_cancel_init(&pair.cancel, NULL, 0);
    keel_completion_init(&pair.start);
    keel_ws_sched_set_freeze(ws, true);
    if (receiver == FROZEN_RECEIVER) CHECK(keel_ws_sched_spawn(ws, select_receiver, &pair) == KEEL_SPAWN_OK);
    CHECK(keel_ws_sched_spawn(ws, budget_sender, &pair) == KEEL_SPAWN_OK);
    while (!atomic_load(&pair.barrier.started)) keel_wait_spin_yield();
    if (receiver != FROZEN_RECEIVER) CHECK(keel_ws_sched_spawn(ws, select_receiver, &pair) == KEEL_SPAWN_OK);
    keel_ws_sched_begin_drain(ws);
    atomic_store(&pair.barrier.release, true);
    CHECK(keel_ws_sched_wait_idle(ws, keel_monotonic_now_ns() + UINT64_C(5000000000)));
    keel_stack_stats_t stacks = keel_ws_sched_stack_stats(ws);
    CHECK(stacks.freeze_count && stacks.freeze_count == stacks.thaw_count && !stacks.frozen_live);
    CHECK(pair.finished && keel_ws_sched_stats(ws).completed_total == 2);
    CHECK(keel_ws_sched_why_not_quiescent(ws, NULL, 0).state == KEEL_SCHED_QUIESCENT);
    keel_ws_sched_destroy(ws);
    keel_mpmc_chan_destroy(pair.channel);
}

typedef struct {
    keel_completion_t wake, done;
    keel_stack_t* sibling_stack;
    bool pinned;
} parked_pair_t;

static void parked_sibling(void* arg) {
    parked_pair_t* pair = arg;
    pair->sibling_stack = keel_exec_stack(keel_task_current_exec());
    CHECK(keel_completion_wait(&pair->wake, NULL, 0) == KEEL_WAIT_OK);
    CHECK(pair->pinned && keel_exec_stack(keel_task_current_exec()) == pair->sibling_stack);
    keel_completion_signal(&pair->done);
}

static void pin_before_wake(void* arg) {
    parked_pair_t* pair = arg;
    CHECK(pair->sibling_stack);
    keel_coro_pin_freeze();
    pair->pinned = true;
    keel_completion_signal(&pair->wake);
    CHECK(keel_completion_wait(&pair->done, NULL, 0) == KEEL_WAIT_OK);
    CHECK(keel_exec_stack(keel_task_current_exec()) != pair->sibling_stack);
    pair->pinned = false;
    keel_coro_unpin_freeze();
}

static void test_parked_sibling_pin(bool local) {
    if (!KEEL_CORO_FREEZE_SUPPORTED) return;
    parked_pair_t pair = {0};
    keel_completion_init(&pair.wake);
    keel_completion_init(&pair.done);
    uint64_t deadline = keel_monotonic_now_ns() + UINT64_C(5000000000);
    keel_stack_stats_t stacks;
    if (local) {
        keel_local_sched_t* sched = keel_local_sched_create(2);
        CHECK(sched);
        keel_local_sched_set_freeze(sched, true);
        CHECK(keel_local_sched_spawn(sched, parked_sibling, &pair) == KEEL_SPAWN_OK);
        CHECK(keel_local_sched_spawn(sched, pin_before_wake, &pair) == KEEL_SPAWN_OK);
        CHECK(keel_local_sched_wait_idle(sched, deadline));
        stacks = keel_local_sched_stack_stats(sched);
        keel_local_sched_destroy(sched);
    } else {
        keel_ws_sched_t* sched = keel_ws_sched_create(1, 2);
        CHECK(sched);
        keel_ws_sched_set_freeze(sched, true);
        CHECK(keel_ws_sched_spawn(sched, parked_sibling, &pair) == KEEL_SPAWN_OK);
        CHECK(keel_ws_sched_spawn(sched, pin_before_wake, &pair) == KEEL_SPAWN_OK);
        CHECK(keel_ws_sched_wait_idle(sched, deadline));
        stacks = keel_ws_sched_stack_stats(sched);
        keel_ws_sched_destroy(sched);
    }
    CHECK(stacks.freeze_count == 1 && stacks.thaw_count == 1 && !stacks.frozen_live);
}

typedef struct {
    keel_completion_t start;
    keel_mpmc_chan_t* empty;
    unsigned yields, resumed;
} yield_pair_t;

static void exhaust_repeatedly(void* arg) {
    yield_pair_t* pair = arg;
    keel_completion_signal(&pair->start);
    for (unsigned round = 1; round <= 8; ++round) {
        int64_t value;
        spend_budget(pair->empty);
        CHECK(!keel_mpmc_chan_try_recv(pair->empty, &value));
        CHECK(pair->yields == round);
        ++pair->resumed;
    }
}

static void yield_until_resumed(void* arg) {
    yield_pair_t* pair = arg;
    CHECK(keel_completion_wait(&pair->start, NULL, 0) == KEEL_WAIT_OK);
    while (pair->resumed < 8) {
        CHECK(++pair->yields <= 16);
        keel_coro_yield();
    }
}

static void test_frozen_fifo(bool local) {
    if (!KEEL_CORO_FREEZE_SUPPORTED) return;
    yield_pair_t pair = {.empty = keel_mpmc_chan_create(1)};
    CHECK(pair.empty);
    /* Park the yielder first so both peers resume through the home queue. */
    keel_completion_init(&pair.start);
    if (local) {
        keel_local_sched_t* sched = keel_local_sched_create(2);
        CHECK(sched);
        keel_local_sched_set_freeze(sched, true);
        CHECK(keel_local_sched_spawn(sched, yield_until_resumed, &pair) == KEEL_SPAWN_OK);
        CHECK(keel_local_sched_spawn(sched, exhaust_repeatedly, &pair) == KEEL_SPAWN_OK);
        CHECK(keel_local_sched_wait_idle(sched, 0));
        CHECK(keel_local_sched_stack_stats(sched).thaw_count >= 16);
        keel_local_sched_destroy(sched);
    } else {
        keel_ws_sched_t* sched = keel_ws_sched_create(1, 2);
        CHECK(sched);
        keel_ws_sched_set_freeze(sched, true);
        CHECK(keel_ws_sched_spawn(sched, yield_until_resumed, &pair) == KEEL_SPAWN_OK);
        CHECK(keel_ws_sched_spawn(sched, exhaust_repeatedly, &pair) == KEEL_SPAWN_OK);
        CHECK(keel_ws_sched_wait_idle(sched, 0));
        CHECK(keel_ws_sched_stack_stats(sched).thaw_count >= 16);
        keel_ws_sched_destroy(sched);
    }
    CHECK(pair.resumed == 8 && pair.yields == 8);
    keel_mpmc_chan_destroy(pair.empty);
}

static void test_wait_pressure(void) {
    blocked_t b = {.loop = keel_io_loop_create_simulated(), .channel = keel_mpmc_chan_create(1)};
    keel_ws_sched_t* ws = keel_ws_sched_create(2, 2);
    CHECK(b.loop && b.channel && ws);
    CHECK(keel_ws_sched_spawn(ws, wait_io, &b) == KEEL_SPAWN_OK);
    CHECK(keel_ws_sched_spawn(ws, wait_channel, &b) == KEEL_SPAWN_OK);
    RuntimePressureVector v;
    uint64_t deadline = keel_monotonic_now_ns() + UINT64_C(5000000000);
    do {
        keel_wait_spin_yield();
        CHECK(keel_monotonic_now_ns() < deadline && keel_ws_sched_pressure(ws, &v));
    } while (v.io_waiters != 1 || v.channel_waiters != 1 || !v.parks);
    CHECK(v.active_tasks == 2 && !v.runnable_ppm && !v.runqueue_depth);
    CHECK(!v.cleanup_in_use && !v.overload_rejections);
    CHECK(keel_io_sim_post_cqe(b.loop, atomic_load(&b.id), (keel_io_result_t){1, KEEL_IO_OK}));
    CHECK(keel_io_reap_orphans(b.loop) == 0);
    CHECK(keel_mpmc_chan_try_send(b.channel, 42));
    CHECK(keel_ws_sched_wait_idle(ws, deadline));
    CHECK(keel_ws_sched_pressure(ws, &v) && !v.io_waiters && !v.channel_waiters && !v.active_tasks);
    keel_ws_sched_destroy(ws);
    CHECK(keel_io_loop_destroy(b.loop));
    keel_mpmc_chan_destroy(b.channel);
}

typedef struct {
    keel_completion_t release;
    _Atomic uint64_t owner;
} blocker_t;

static void blocker(void* arg) {
    blocker_t* b = arg;
    atomic_store(&b->owner, keel_carrier_current_owner_id());
    CHECK(keel_completion_wait(&b->release, NULL, 0) == KEEL_WAIT_OK);
}

static void test_drain(void) {
    keel_ws_sched_t* ws = keel_ws_sched_create(1, 2);
    CHECK(ws);
    blocker_t b = {0};
    keel_completion_init(&b.release);
    CHECK(keel_ws_sched_spawn(ws, blocker, &b) == KEEL_SPAWN_OK);
    while (!atomic_load(&b.owner)) keel_wait_spin_yield();
    void* permit = NULL;
    CHECK(keel_sched_prepare_spawn(ws, NULL, blocker, &b, &permit) == KEEL_SPAWN_OK);
    CHECK(keel_ws_sched_spawn(ws, blocker, &b) == KEEL_SPAWN_OVERLOADED);
    uint64_t ids[2] = {0};
    keel_quiescence_t q = keel_ws_sched_why_not_quiescent(ws, ids, 1);
    CHECK(q.state == KEEL_SCHED_RUNNING && q.active_tasks == 2 && ids[0] && !ids[1]);
    keel_ws_sched_begin_drain(ws);
    keel_ws_sched_begin_drain(ws);
    CHECK(keel_ws_sched_spawn(ws, blocker, &b) == KEEL_SPAWN_SHUTTING_DOWN);
    CHECK(!keel_ws_sched_wait_idle(ws, keel_monotonic_now_ns() + 1000000));
    q = keel_ws_sched_why_not_quiescent(ws, ids, 2);
    CHECK(q.state == KEEL_SCHED_DRAINING && q.active_tasks == 2);
    CHECK(ids[0] && ids[1] && ids[0] != ids[1]);
    CHECK(ids[0] == atomic_load(&b.owner) || ids[1] == atomic_load(&b.owner));
    keel_sched_abort_spawn(permit);
    q = keel_ws_sched_why_not_quiescent(ws, ids, 2);
    CHECK(q.state == KEEL_SCHED_DRAINING && q.active_tasks == 1 && ids[0] == atomic_load(&b.owner));
    keel_completion_signal(&b.release);
    CHECK(keel_ws_sched_wait_idle(ws, 0));
    q = keel_ws_sched_why_not_quiescent(ws, NULL, 0);
    CHECK(q.state == KEEL_SCHED_QUIESCENT && !q.active_tasks && !q.in_flight_wakes);
    CHECK(keel_ws_sched_spawn(ws, blocker, &b) == KEEL_SPAWN_SHUTTING_DOWN);
    CHECK(keel_ws_sched_stats(ws).completed_total == 1);
    keel_ws_sched_destroy(ws);
}

typedef struct {
    keel_local_sched_t* local;
    unsigned turns, completed;
} local_pressure_t;

static void reserved_cleanup(void* arg) {
    local_pressure_t* p = arg;
    CHECK(p->turns == 1);
    keel_coro_yield();
    CHECK(p->turns == 1);
    ++p->completed;
}

static void local_yielder(void* arg) {
    local_pressure_t* p = arg;
    CHECK(keel_local_sched_spawn(p->local, local_yielder, p) == KEEL_SPAWN_OVERLOADED);
    keel_local_sched_run_cleanup(p->local, KEEL_CLEANUP_RESOURCE_RELEASE, reserved_cleanup, p);
    CHECK(!p->completed && keel_local_sched_stats(p->local).active_tasks == 2);
    while (!p->completed) {
        CHECK(++p->turns <= 16);
        keel_coro_yield();
    }
}

static void test_local_cleanup_priority(void) {
    if (!KEEL_CORO_FREEZE_SUPPORTED) return;
    local_pressure_t p = {.local = keel_local_sched_create(1)};
    CHECK(p.local);
    keel_local_sched_set_freeze(p.local, true);
    CHECK(keel_local_sched_spawn(p.local, local_yielder, &p) == KEEL_SPAWN_OK);
    CHECK(keel_local_sched_wait_idle(p.local, 0));
    CHECK(p.turns == 1 && p.completed == 1);
    CHECK(keel_local_sched_stats(p.local).completed_total == 2);
    CHECK(keel_local_sched_stack_stats(p.local).thaw_count == 1);
    keel_local_sched_destroy(p.local);
}

static void cleanup_wait_for_normal(void* arg) {
    local_pressure_t* p = arg;
    CHECK(!p->completed);
    while (!p->completed) {
        CHECK(++p->turns <= 8);
        keel_coro_yield();
    }
    CHECK(keel_local_sched_stats(p->local).completed_total == 1);
}

static void finish_for_cleanup(void* arg) {
    local_pressure_t* p = arg;
    keel_local_sched_run_cleanup(p->local, KEEL_CLEANUP_RESOURCE_RELEASE, cleanup_wait_for_normal, p);
    CHECK(keel_local_sched_stats(p->local).active_tasks == 2);
    keel_coro_yield();
    CHECK(p->turns > 0);
    ++p->completed;
}

static void test_local_cleanup_dependency(bool freeze) {
    local_pressure_t p = {.local = keel_local_sched_create(1)};
    CHECK(p.local);
    keel_local_sched_set_freeze(p.local, freeze);
    CHECK(keel_local_sched_spawn(p.local, finish_for_cleanup, &p) == KEEL_SPAWN_OK);
    CHECK(keel_local_sched_wait_idle(p.local, 0));
    CHECK(p.completed == 1 && keel_local_sched_stats(p.local).completed_total == 2);
    keel_local_sched_destroy(p.local);
}

static void test_local_permit_drain(void) {
    keel_local_sched_t* local = keel_local_sched_create(1);
    CHECK(local);
    backlog_t b = {0};
    void* permit = NULL;
    CHECK(keel_sched_prepare_spawn(NULL, local, normal, &b, &permit) == KEEL_SPAWN_OK);
    keel_local_sched_begin_drain(local);
    uint64_t id = 0;
    CHECK(keel_local_sched_why_not_quiescent(local, &id, 1).state == KEEL_SCHED_DRAINING && id);
    keel_sched_commit_spawn(permit);
    uint64_t committed = 0;
    CHECK(keel_local_sched_why_not_quiescent(local, &committed, 1).active_tasks == 1 && id == committed);
    CHECK(keel_local_sched_wait_idle(local, 0) && b.normal == 1);
    CHECK(keel_local_sched_why_not_quiescent(local, NULL, 0).state == KEEL_SCHED_QUIESCENT);
    keel_local_sched_destroy(local);
}


typedef struct {
    keel_ws_sched_t* sched;
    atomic_bool stop;
    atomic_uint_least64_t samples;
} stats_poll_ctx_t;

static void stats_poller_thread(void* raw) {
    stats_poll_ctx_t* ctx = raw;
    size_t workers = keel_ws_sched_num_workers(ctx->sched);
    while (!atomic_load_explicit(&ctx->stop, memory_order_acquire)) {
        RuntimePressureVector pressure = {0};
        CHECK(keel_ws_sched_pressure(ctx->sched, &pressure));
        for (size_t i = 0; i < workers; ++i) {
            keel_ws_worker_stats_t ws = {0};
            CHECK(keel_ws_sched_worker_stats(ctx->sched, i, &ws));
        }
        atomic_fetch_add_explicit(&ctx->samples, 1, memory_order_release);
    }
}

static void burst_noop_task(void* raw) {
    atomic_uint* done = raw;
    atomic_fetch_add_explicit(done, 1, memory_order_relaxed);
}

static void test_concurrent_park_wakeup_and_stats_poll(void) {
    keel_ws_sched_t* sched = keel_ws_sched_create(4, 0);
    CHECK(sched);
    stats_poll_ctx_t ctx = {.sched = sched};
    atomic_init(&ctx.stop, false);
    atomic_init(&ctx.samples, 0);
    keel_os_thread_t poller;
    CHECK(keel_os_thread_start(&poller, stats_poller_thread, &ctx));
    while (atomic_load_explicit(&ctx.samples, memory_order_acquire) == 0) {
        keel_wait_spin_yield();
    }

    atomic_uint done;
    enum { ROUNDS = 128, BURST = 12 };
    for (unsigned r = 0; r < ROUNDS; ++r) {
        atomic_init(&done, 0);
        for (unsigned b = 0; b < BURST; ++b) {
            CHECK(keel_ws_sched_spawn(sched, burst_noop_task, &done) == KEEL_SPAWN_OK);
        }
        CHECK(keel_ws_sched_wait_idle(sched, 0));
        unsigned completed = atomic_load_explicit(&done, memory_order_acquire);
        CHECK(completed == BURST);
    }

    atomic_store_explicit(&ctx.stop, true, memory_order_release);
    keel_os_thread_join(poller);
    uint_least64_t sampled = atomic_load_explicit(&ctx.samples, memory_order_acquire);
    CHECK(sampled > 0);
    keel_ws_sched_destroy(sched);
}

int main(void) {
    test_parked_sibling_pin(true);
    test_parked_sibling_pin(false);
    test_local_cleanup_priority();
    test_local_cleanup_dependency(false);
    test_local_cleanup_dependency(true);
    test_frozen_fifo(true);
    test_frozen_fifo(false);
    test_budget_select_drain(NEW_RECEIVER, false);
    test_budget_select_drain(PINNED_RECEIVER, false);
    test_budget_select_drain(FROZEN_RECEIVER, false);
    test_budget_select_drain(FROZEN_RECEIVER, true);
    test_handoff_priority();
    test_budget(MIXED_STACKS, true);
    test_drain();
    test_local_permit_drain();
    test_wait_pressure();
    test_budget(CHANNEL, false);
    test_budget(CHANNEL, true);
    test_budget(SPAWN, false);
    test_budget(IO, false);
    test_backlog(8);
    test_backlog(2048);
    test_concurrent_park_wakeup_and_stats_poll();
    return 0;
}
