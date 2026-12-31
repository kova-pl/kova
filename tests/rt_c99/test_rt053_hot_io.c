#include "rt_stackless_internal.h"
#include "rt053_fixture.h"
#include "kova/runtime/rt_io.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifndef _WIN32
#include <fcntl.h>
#include <sys/socket.h>
#include <unistd.h>

#define CHECK(x) do { if (!(x)) { fprintf(stderr, "hot_io:%d %s\n", __LINE__, #x); abort(); } } while (0)

enum { TURN = 65536, TOTAL = 3 * TURN + 19 };
static unsigned char source[TOTAL], copy[TOTAL];

extern int32_t kova_sl_wait_wake_cancel(void* task);

typedef struct {
    int fd;
    keel_reactor_t* reactor;
    int32_t result;
    _Atomic(void*) task;
} Reader;

static keel_coro_frame_hdr_t* read_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    Reader* r = arg;
    keel_coro_frame_hdr_t* frame = keel_sl_reactor_wait_fd_init(
        ctx, r->reactor, r->fd, KEEL_REACTOR_READ, NULL, 0, &r->result);
    CHECK(frame);
    atomic_store(&r->task, ctx->sched_task_view);
    return frame;
}

#ifdef KOVA_RT_TEST_HOOKS
static _Atomic unsigned self_cancels;

static void cancel_on_arm(rt053_hook_t point, void* task, uint64_t gen) {
    (void)gen;
    if (point != RT053_H_ARM_CAS) return;
    /* The reactor already polled pending. Only the context gets canceled. */
    keel_task_cancel_current();
    CHECK(!kova_sl_tc_is_cancel_requested(task));
    atomic_fetch_add(&self_cancels, 1);
}

static void self_cancel_read(void) {
    int pair[2];
    CHECK(!socketpair(AF_UNIX, SOCK_STREAM, 0, pair));
    Reader r = {.reactor = keel_reactor_create(), .fd = pair[0], .result = -1};
    rt053_set_hook(cancel_on_arm);
    void* sched = keel_sl_sched_create(2, 8);
    CHECK(r.reactor && sched && !keel_sl_sched_spawn_frame(sched, read_init, &r, NULL));
    uint64_t until = keel_monotonic_now_ns() + UINT64_C(5000000000);
    CHECK(keel_sl_sched_wait_idle(sched, until) == 1);
    keel_sl_sched_destroy(sched);
    rt053_set_hook(NULL);
    CHECK(self_cancels == 1 && r.result == KEEL_IO_CANCELED);
    keel_reactor_destroy(r.reactor);
    close(pair[0]);
    close(pair[1]);
}
#endif

static void readiness(int action) {
    int pair[2];
    CHECK(!socketpair(AF_UNIX, SOCK_STREAM, 0, pair));
    Reader r = {.reactor = keel_reactor_create(), .fd = pair[0], .result = -1};
    void* sched = keel_sl_sched_create(2, 8);
    CHECK(sched && !keel_sl_sched_spawn_frame(sched, read_init, &r, NULL));
    uint64_t until = keel_monotonic_now_ns() + UINT64_C(5000000000);
    void* task;
    while (!(task = atomic_load(&r.task)) || kova_tc_phase(kova_sl_tc_load(task)) != KOVA_TC_PARKED) {
        CHECK(keel_monotonic_now_ns() < until);
        keel_wait_spin_yield();
    }
    CHECK(kova_sl_task_get_wait_mode(task) == KOVA_WAIT_MODE_ATOMIC);
    if (action == 0) CHECK(write(pair[1], "x", 1) == 1);
    if (action == 1) CHECK(kova_sl_wait_wake_cancel(task));
    if (action != 2) {
        CHECK(keel_sl_sched_wait_idle(sched, until) == 1);
    }
    keel_sl_sched_destroy(sched);
    if (action != 2) CHECK(r.result == (action ? KEEL_IO_CANCELED : KEEL_IO_OK));
    keel_reactor_destroy(r.reactor);
    close(pair[0]);
    close(pair[1]);
}

typedef struct {
    keel_offload_pool_t* pool;
    _Atomic(void*) task;
    _Atomic bool started, release, returned;
    int32_t status;
    int64_t value;
} Job;

static int64_t work(void* arg) {
    Job* j = arg;
    uint64_t until = keel_monotonic_now_ns() + UINT64_C(5000000000);
    atomic_store(&j->started, true);
    while (!atomic_load(&j->release)) {
        CHECK(keel_monotonic_now_ns() < until);
        keel_wait_spin_yield();
    }
    atomic_store(&j->returned, true);
    return 42;
}

static keel_coro_frame_hdr_t* job_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    Job* j = arg;
    keel_coro_frame_hdr_t* frame = keel_sl_offload_run_init(
        ctx, j->pool, work, j, NULL, &j->value, &j->status);
    CHECK(frame);
    atomic_store(&j->task, ctx->sched_task_view);
    return frame;
}

static void offload(bool cancel) {
    Job j = {.pool = keel_offload_pool_create(1, 8), .status = -1};
    void* sched = keel_sl_sched_create(2, 8);
    CHECK(j.pool && sched && !keel_sl_sched_spawn_frame(sched, job_init, &j, NULL));
    uint64_t until = keel_monotonic_now_ns() + UINT64_C(5000000000);
    void* task;
    while (!atomic_load(&j.started) || !(task = atomic_load(&j.task)) ||
           kova_tc_phase(kova_sl_tc_load(task)) != KOVA_TC_PARKED) {
        CHECK(keel_monotonic_now_ns() < until);
        keel_wait_spin_yield();
    }
    CHECK(kova_sl_task_get_wait_mode(task) == KOVA_WAIT_MODE_ATOMIC);
    if (cancel) {
        CHECK(kova_sl_wait_wake_cancel(task));
        CHECK(kova_tc_phase(kova_sl_tc_load(task)) == KOVA_TC_PARKED);
    }
    atomic_store(&j.release, true);
    CHECK(keel_sl_sched_wait_idle(sched, until) == 1 && atomic_load(&j.returned));
    keel_sl_sched_destroy(sched);
    keel_offload_pool_destroy(j.pool);
    CHECK(j.status == (cancel ? KEEL_IO_CANCELED : KEEL_IO_OK));
    if (!cancel) CHECK(j.value == 42);
}

static void transfer(bool cancel) {
    int pair[2];
    CHECK(!socketpair(AF_UNIX, SOCK_STREAM, 0, pair));
    int size = 2 * TURN;
    CHECK(!setsockopt(pair[0], SOL_SOCKET, SO_SNDBUF, &size, sizeof(size)));
    CHECK(!setsockopt(pair[1], SOL_SOCKET, SO_RCVBUF, &size, sizeof(size)));
    CHECK(!fcntl(pair[0], F_SETFL, O_NONBLOCK));
    CHECK(!fcntl(pair[1], F_SETFL, O_NONBLOCK));
    keel_task_ctx_t* ctx = keel_task_ctx_create(KEEL_ASYNC_FRAME_LIMIT);
    CHECK(ctx);
    int64_t result = -77;
    CHECK(keel_sl_tcp_send_bytes_init(ctx, pair[0], source, TOTAL, &result));
    size_t received = 0;
    for (int i = 0; i < 16; ++i) {
        int status = keel_sl_trampoline_run(ctx);
        CHECK(status == KEEL_POLL_READY || (ctx->park_kind == KEEL_SL_PARK_YIELD && result == -77));
        size_t before = received;
        for (;;) {
            ssize_t n = read(pair[1], copy + received, TOTAL - received);
            if (n <= 0) break;
            received += (size_t)n;
        }
        CHECK(received - before <= TURN);
        if (status == KEEL_POLL_READY) break;
        keel_sl_park_clear(ctx);
        if (cancel) atomic_store(&ctx->canceled, 1);
    }
    CHECK(result == (int64_t)received && received == (cancel ? TURN : TOTAL));
    CHECK(!memcmp(source, copy, received));
    atomic_store(&ctx->canceled, 0);
    CHECK(write(pair[0], source, TURN + 1) == TURN + 1);
    CHECK(!keel_sl_tcp_recv_bytes_init(ctx, pair[1], copy, TOTAL, 1, &result));
    CHECK(result == TURN && !memcmp(source, copy, TURN));
    CHECK(!keel_sl_tcp_recv_bytes_init(ctx, pair[1], copy, TOTAL, 0, &result));
    CHECK(result == TURN && !memcmp(source, copy, TURN));
    const char* text = NULL;
    if (keel_sl_tcp_recv_str_init(ctx, pair[1], TOTAL, &text)) {
        while (keel_sl_trampoline_run(ctx) == KEEL_POLL_PENDING) {
            CHECK(ctx->park_kind == KEEL_SL_PARK_YIELD);
            keel_sl_park_clear(ctx);
        }
    }
    CHECK(text && (unsigned char)text[0] == source[TURN] && !text[1]);
    free((void*)text);
    keel_task_ctx_free(ctx);
    close(pair[0]);
    close(pair[1]);
}
#endif

int main(void) {
#ifndef _WIN32
    for (size_t i = 0; i < TOTAL; ++i) source[i] = (unsigned char)(1 + i % 251);
    transfer(false);
    transfer(true);
#ifdef KOVA_RT_TEST_HOOKS
    self_cancel_read();
#endif
    offload(false);
    offload(true);
    for (int action = 0; action < 3; ++action) readiness(action);
#endif
    return 0;
}
