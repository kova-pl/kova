#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#elif !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif

#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_io.h"

#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

#if defined(_WIN32)
#include <winsock2.h>
#include <ws2tcpip.h>
#else
#include <errno.h>
#include <sched.h>
#include <unistd.h>
#endif

enum { TIMER_COUNT = 16384 };

static void check(bool valid) {
    if (!valid) abort();
}

static void test_deadline_queue(void) {
    keel_deadline_queue_t queue = {0};
    keel_deadline_queue_t other = {0};
    keel_timer_node_t* nodes = calloc(TIMER_COUNT, sizeof(*nodes));
    check(nodes != NULL);

    /* Reverse-deadline insertion, with four FIFO peers per deadline. */
    for (size_t i = 0; i < TIMER_COUNT; i++) {
        kova_timer_insert(&queue, &nodes[i], UINT64_MAX - (i / 4));
    }
    for (size_t i = 0; i < TIMER_COUNT; i += 4) {
        check(!kova_timer_remove(&other, &nodes[i]));
        check(kova_timer_remove(&queue, &nodes[i]));
        check(!kova_timer_remove(&queue, &nodes[i]));
    }
    for (size_t group = TIMER_COUNT / 4; group > 0; group--) {
        uint64_t deadline = UINT64_MAX - (group - 1);
        check(kova_timer_next(&queue) == deadline);
        check(kova_timer_pop(&queue, deadline - 1) == NULL);
        for (size_t peer = 1; peer < 4; peer++) {
            keel_timer_node_t* node = &nodes[4 * (group - 1) + peer];
            check(kova_timer_pop(&queue, deadline) == node);
            check(node->queue == NULL);
        }
    }
    check(kova_timer_next(&queue) == 0);
    check(kova_timer_pop(&queue, UINT64_MAX) == NULL);

    /* Already elapsed deadlines can be armed after the anchor has advanced. */
    kova_timer_insert(&queue, &nodes[0], 10);
    kova_timer_insert(&queue, &nodes[1], 2);
    kova_timer_insert(&queue, &nodes[2], 9);
    kova_timer_insert(&queue, &nodes[3], 2);
    check(kova_timer_next(&queue) == 2);
    check(kova_timer_pop(&queue, 2) == &nodes[1]);
    check(kova_timer_pop(&queue, 2) == &nodes[3]);
    check(kova_timer_next(&queue) == 9);
    check(kova_timer_remove(&queue, &nodes[2]));
    check(kova_timer_pop(&queue, 10) == &nodes[0]);
    check(kova_timer_next(&queue) == 0);
    free(nodes);
}

static void thread_yield(void) {
#if defined(_WIN32)
    SwitchToThread();
#else
    sched_yield();
#endif
}

#define SECOND_NS UINT64_C(1000000000)
#define MS_NS(v) (UINT64_C(1000000) * (uint64_t)(v))

static void fail(int line, const char* expr) {
    fprintf(stderr, "%s:%d: %s\n", __FILE__, line, expr);
    fflush(stderr);
    _Exit(EXIT_FAILURE);
}

#define CHECK(...) do { if (!(__VA_ARGS__)) fail(__LINE__, #__VA_ARGS__); } while (0)

typedef struct {
    intptr_t reader;
    intptr_t writer;
} io_pair_t;

static io_pair_t make_io_pair(void) {
#if defined(_WIN32)
    const SOCKET listener = socket(AF_INET, SOCK_STREAM, 0);
    CHECK(listener != INVALID_SOCKET);
    struct sockaddr_in addr = {0};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    int size = sizeof(addr);
    CHECK(bind(listener, (struct sockaddr*)&addr, size) == 0);
    CHECK(getsockname(listener, (struct sockaddr*)&addr, &size) == 0);
    CHECK(listen(listener, 1) == 0);
    const SOCKET writer = socket(AF_INET, SOCK_STREAM, 0);
    CHECK(writer != INVALID_SOCKET);
    CHECK(connect(writer, (struct sockaddr*)&addr, size) == 0);
    const SOCKET reader = accept(listener, NULL, NULL);
    closesocket(listener);
    CHECK(reader != INVALID_SOCKET);
    return (io_pair_t){(intptr_t)reader, (intptr_t)writer};
#else
    int fds[2] = {-1, -1};
    CHECK(pipe(fds) == 0);
    return (io_pair_t){(intptr_t)fds[0], (intptr_t)fds[1]};
#endif
}

static void close_raw_fd(intptr_t fd) {
#if defined(_WIN32)
    closesocket((SOCKET)fd);
#else
    close((int)fd);
#endif
}

static void write_byte(intptr_t fd, char byte) {
    for (;;) {
#if defined(_WIN32)
        int n = send((SOCKET)fd, &byte, 1, 0);
        if (n == 1) return;
        CHECK(false);
#else
        ssize_t n = write((int)fd, &byte, 1);
        if (n == 1) return;
        CHECK(n < 0 && errno == EINTR);
#endif
    }
}

static char read_byte(intptr_t fd) {
    char byte = 0;
    for (;;) {
#if defined(_WIN32)
        int n = recv((SOCKET)fd, &byte, 1, 0);
        if (n == 1) return byte;
        CHECK(false);
#else
        ssize_t n = read((int)fd, &byte, 1);
        if (n == 1) return byte;
        CHECK(n < 0 && errno == EINTR);
#endif
    }
}

typedef struct {
    keel_os_mutex_t mu;
    keel_os_cond_t cv;
    bool done;
    int calls;
    keel_io_err_t status;
} callback_wait_t;

static void callback_wait_init(callback_wait_t* w) {
    CHECK(keel_os_mutex_init(&w->mu));
    CHECK(keel_os_cond_init(&w->cv));
    w->done = false;
    w->calls = 0;
    w->status = KEEL_IO_OTHER;
}

static void callback_wait_reset(callback_wait_t* w) {
    keel_os_mutex_lock(&w->mu);
    w->done = false;
    w->calls = 0;
    w->status = KEEL_IO_OTHER;
    keel_os_mutex_unlock(&w->mu);
}

static void callback_wait_destroy(callback_wait_t* w) {
    keel_os_cond_destroy(&w->cv);
    keel_os_mutex_destroy(&w->mu);
}

static void callback_wait_notify(void* ctx, keel_io_err_t status) {
    callback_wait_t* w = (callback_wait_t*)ctx;
    keel_os_mutex_lock(&w->mu);
    w->calls += 1;
    w->status = status;
    w->done = true;
    keel_os_cond_broadcast(&w->cv);
    keel_os_mutex_unlock(&w->mu);
}

static bool callback_wait_timed(callback_wait_t* w, uint64_t timeout_ns, keel_io_err_t* out_status) {
    const uint64_t deadline = keel_monotonic_now_ns() + timeout_ns;
    keel_os_mutex_lock(&w->mu);
    while (!w->done) {
        if (!keel_os_cond_wait(&w->cv, &w->mu, deadline)) {
            break;
        }
    }
    const bool done = w->done;
    if (done && out_status) {
        *out_status = w->status;
    }
    keel_os_mutex_unlock(&w->mu);
    return done;
}

typedef struct {
    keel_reactor_t* reactor;
    _Atomic bool* stop;
    _Atomic uint64_t completed;
} storm_ctx_t;

static void storm_cb(void* ctx, keel_io_err_t status) {
    (void)status;
    _Atomic bool* done = (_Atomic bool*)ctx;
    atomic_store_explicit(done, true, memory_order_release);
}

enum { STORM_BATCH = 8 };

static void short_timer_storm_thread(void* arg) {
    storm_ctx_t* ctx = (storm_ctx_t*)arg;
    keel_reactor_timer_t* timers[STORM_BATCH];
    _Atomic bool done[STORM_BATCH];

    while (!atomic_load_explicit(ctx->stop, memory_order_acquire)) {
        for (int i = 0; i < STORM_BATCH; ++i) {
            timers[i] = NULL;
            atomic_init(&done[i], false);
            keel_io_err_t rc = keel_reactor_sleep_async(
                ctx->reactor, 1, NULL, storm_cb, &done[i], &timers[i]);
            if (rc != KEEL_IO_OK && timers[i] == NULL) {
                return;
            }
        }
        for (int i = 0; i < STORM_BATCH; ++i) {
            if (timers[i] != NULL) {
                while (!atomic_load_explicit(&done[i], memory_order_acquire) &&
                       !atomic_load_explicit(ctx->stop, memory_order_acquire)) {
                    thread_yield();
                }
                keel_reactor_timer_release(timers[i]);
                atomic_fetch_add_explicit(&ctx->completed, 1, memory_order_relaxed);
            }
        }
    }
}

static void cancel_storm_thread(void* arg) {
    storm_ctx_t* ctx = (storm_ctx_t*)arg;
    keel_cancel_source_t sources[STORM_BATCH];
    keel_cancel_state_t cancels[STORM_BATCH];
    keel_reactor_timer_t* timers[STORM_BATCH];
    _Atomic bool done[STORM_BATCH];

    while (!atomic_load_explicit(ctx->stop, memory_order_acquire)) {
        for (int i = 0; i < STORM_BATCH; ++i) {
            keel_cancel_source_init(&sources[i]);
            keel_cancel_init(&cancels[i], keel_cancel_source_token(&sources[i]), 0);
            timers[i] = NULL;
            atomic_init(&done[i], false);
            keel_io_err_t rc = keel_reactor_sleep_async(
                ctx->reactor, 10 * SECOND_NS, &cancels[i], storm_cb, &done[i], &timers[i]);
            if (rc != KEEL_IO_OK && timers[i] == NULL) {
                return;
            }
        }
        for (int i = 0; i < STORM_BATCH; ++i) {
            keel_cancel_source_cancel(&sources[i]);
        }
        for (int i = 0; i < STORM_BATCH; ++i) {
            if (timers[i] != NULL) {
                while (!atomic_load_explicit(&done[i], memory_order_acquire) &&
                       !atomic_load_explicit(ctx->stop, memory_order_acquire)) {
                    thread_yield();
                }
                keel_reactor_timer_release(timers[i]);
                atomic_fetch_add_explicit(&ctx->completed, 1, memory_order_relaxed);
            }
        }
    }
}

static void test_fd_not_starved_under_timer_and_cancel_storm(void) {
    /* Single-shard reactor forces all timers, cancels, and the fd onto shard 0. */
    keel_reactor_t* reactor = keel_reactor_create();
    CHECK(reactor != NULL);

    io_pair_t pair = make_io_pair();
    _Atomic bool stop = false;
    storm_ctx_t timer_storm = {.reactor = reactor, .stop = &stop, .completed = 0};
    storm_ctx_t cancel_storm = {.reactor = reactor, .stop = &stop, .completed = 0};

    keel_os_thread_t t_timer;
    keel_os_thread_t t_cancel;
    CHECK(keel_os_thread_start(&t_timer, short_timer_storm_thread, &timer_storm));
    CHECK(keel_os_thread_start(&t_cancel, cancel_storm_thread, &cancel_storm));

    /* Wait until both storms are actively generating wakes on shard 0. */
    const uint64_t warmup_deadline = keel_monotonic_now_ns() + 2 * SECOND_NS;
    while ((atomic_load_explicit(&timer_storm.completed, memory_order_relaxed) < 16 ||
            atomic_load_explicit(&cancel_storm.completed, memory_order_relaxed) < 16) &&
           keel_monotonic_now_ns() < warmup_deadline) {
        thread_yield();
    }
    CHECK(atomic_load_explicit(&timer_storm.completed, memory_order_relaxed) >= 16);
    CHECK(atomic_load_explicit(&cancel_storm.completed, memory_order_relaxed) >= 16);

    callback_wait_t fd_wait;
    callback_wait_init(&fd_wait);

    for (unsigned round = 0; round < 16; ++round) {
        callback_wait_reset(&fd_wait);
        const uint64_t deadline = keel_monotonic_now_ns() + 2 * SECOND_NS;
        CHECK(keel_reactor_watch_fd_async(
                  reactor, pair.reader, KEEL_REACTOR_READ, deadline,
                  callback_wait_notify, &fd_wait) == KEEL_IO_OK);
        const char token = (char)('a' + (round % 26));
        write_byte(pair.writer, token);

        keel_io_err_t status = KEEL_IO_OTHER;
        CHECK(callback_wait_timed(&fd_wait, 2 * SECOND_NS, &status));
        CHECK(status == KEEL_IO_OK);
        CHECK(fd_wait.calls == 1);
        CHECK(read_byte(pair.reader) == token);
    }

    for (unsigned round = 0; round < 8; ++round) {
        const char token = (char)('A' + (round % 26));
        write_byte(pair.writer, token);
        const uint64_t deadline = keel_monotonic_now_ns() + 2 * SECOND_NS;
        CHECK(keel_reactor_wait_fd(reactor, pair.reader, KEEL_REACTOR_READ, NULL, deadline) ==
              KEEL_IO_OK);
        CHECK(read_byte(pair.reader) == token);
    }

    atomic_store_explicit(&stop, true, memory_order_release);
    keel_os_thread_join(t_timer);
    keel_os_thread_join(t_cancel);

    CHECK(atomic_load_explicit(&timer_storm.completed, memory_order_relaxed) >= 16);
    CHECK(atomic_load_explicit(&cancel_storm.completed, memory_order_relaxed) >= 16);

    callback_wait_destroy(&fd_wait);
    CHECK(keel_reactor_close_fd(reactor, pair.reader) == KEEL_IO_OK);
    close_raw_fd(pair.writer);
    keel_reactor_destroy(reactor);
}

static void test_default_reactor_timer_sharding(void) {
    keel_reactor_t* reactor = keel_default_reactor();
    CHECK(reactor != NULL);

    enum { REACTOR_TIMER_COUNT = 24 };
    callback_wait_t waits[REACTOR_TIMER_COUNT];
    keel_reactor_timer_t* handles[REACTOR_TIMER_COUNT];
    keel_cancel_source_t sources[REACTOR_TIMER_COUNT];
    keel_cancel_state_t cancels[REACTOR_TIMER_COUNT];

    for (int i = 0; i < REACTOR_TIMER_COUNT; ++i) {
        callback_wait_init(&waits[i]);
        handles[i] = NULL;
        keel_cancel_source_init(&sources[i]);
        keel_cancel_init(&cancels[i], keel_cancel_source_token(&sources[i]), 0);

        if ((i % 3) == 0) {
            /* Short timer that expires naturally across rotated shards. */
            CHECK(keel_reactor_sleep_async(
                      reactor, MS_NS(1), NULL, callback_wait_notify, &waits[i], &handles[i]) ==
                  KEEL_IO_OK);
            CHECK(handles[i] != NULL);
        } else if ((i % 3) == 1) {
            /* Long timer that is canceled after arming. */
            CHECK(keel_reactor_sleep_async(
                      reactor, 10 * SECOND_NS, &cancels[i], callback_wait_notify, &waits[i],
                      &handles[i]) == KEEL_IO_OK);
            CHECK(handles[i] != NULL);
        } else {
            /* Long timer that is released directly before expiry. */
            CHECK(keel_reactor_sleep_async(
                      reactor, 10 * SECOND_NS, NULL, callback_wait_notify, &waits[i],
                      &handles[i]) == KEEL_IO_OK);
            CHECK(handles[i] != NULL);
        }
    }

    for (int i = 0; i < REACTOR_TIMER_COUNT; ++i) {
        if ((i % 3) == 1) {
            keel_cancel_source_cancel(&sources[i]);
        } else if ((i % 3) == 2) {
            keel_reactor_timer_release(handles[i]);
            handles[i] = NULL;
        }
    }

    for (int i = 0; i < REACTOR_TIMER_COUNT; ++i) {
        if ((i % 3) == 0 || (i % 3) == 1) {
            keel_io_err_t status = KEEL_IO_OTHER;
            CHECK(callback_wait_timed(&waits[i], 2 * SECOND_NS, &status));
            keel_io_err_t expected = ((i % 3) == 0) ? KEEL_IO_OK : KEEL_IO_CANCELED;
            CHECK(status == expected);
            keel_io_err_t polled = KEEL_IO_OTHER;
            CHECK(keel_reactor_timer_poll(handles[i], &polled) && polled == expected);
            keel_reactor_timer_release(handles[i]);
            handles[i] = NULL;
        }
        callback_wait_destroy(&waits[i]);
    }

    /* Synchronous sleeps across multiple shards: normal and pre-canceled. */
    for (int i = 0; i < 8; ++i) {
        CHECK(keel_reactor_sleep_ns(reactor, MS_NS(1), NULL) == KEEL_IO_OK);
    }
    keel_cancel_source_t pre_source;
    keel_cancel_source_init(&pre_source);
    keel_cancel_source_cancel(&pre_source);
    keel_cancel_state_t pre_cancel;
    keel_cancel_init(&pre_cancel, keel_cancel_source_token(&pre_source), 0);
    for (int i = 0; i < 8; ++i) {
        CHECK(keel_reactor_sleep_ns(reactor, 10 * SECOND_NS, &pre_cancel) == KEEL_IO_CANCELED);
    }
}

typedef struct {
    keel_reactor_t* reactor;
    _Atomic bool finished;
} destroy_ctx_t;

static void destroy_thread_fn(void* arg) {
    destroy_ctx_t* ctx = (destroy_ctx_t*)arg;
    keel_reactor_destroy(ctx->reactor);
    atomic_store_explicit(&ctx->finished, true, memory_order_release);
}

static void test_destroy_preserves_batch_wakes(void) {
    for (unsigned round = 0; round < 16; ++round) {
        keel_reactor_t* reactor = keel_reactor_create();
        CHECK(reactor != NULL);
        io_pair_t pair = make_io_pair();

        enum { COUNT = 6 };
        callback_wait_t timer_waits[COUNT];
        keel_reactor_timer_t* timers[COUNT];
        keel_cancel_source_t sources[COUNT];
        keel_cancel_state_t cancels[COUNT];
        callback_wait_t fd_wait;
        callback_wait_init(&fd_wait);

        for (int i = 0; i < COUNT; ++i) {
            callback_wait_init(&timer_waits[i]);
            timers[i] = NULL;
            keel_cancel_source_init(&sources[i]);
            keel_cancel_init(&cancels[i], keel_cancel_source_token(&sources[i]), 0);
            uint64_t delay = (i & 1) ? 1 : (5 * SECOND_NS);
            CHECK(keel_reactor_sleep_async(
                      reactor, delay, &cancels[i], callback_wait_notify, &timer_waits[i],
                      &timers[i]) == KEEL_IO_OK);
            CHECK(timers[i] != NULL);
        }
        CHECK(keel_reactor_watch_fd_async(
                  reactor, pair.reader, KEEL_REACTOR_READ, 0, callback_wait_notify, &fd_wait) ==
              KEEL_IO_OK);

        /* Trigger cancels right as destruction begins so batch and stopping race. */
        for (int i = 0; i < COUNT; i += 2) {
            keel_cancel_source_cancel(&sources[i]);
        }
        destroy_ctx_t dctx = {.reactor = reactor, .finished = false};
        keel_os_thread_t destroyer;
        CHECK(keel_os_thread_start(&destroyer, destroy_thread_fn, &dctx));

        keel_io_err_t fd_status = KEEL_IO_OTHER;
        CHECK(callback_wait_timed(&fd_wait, 2 * SECOND_NS, &fd_status));
        CHECK(fd_status == KEEL_IO_CLOSED);

        for (int i = 0; i < COUNT; ++i) {
            keel_io_err_t st = KEEL_IO_OTHER;
            CHECK(callback_wait_timed(&timer_waits[i], 2 * SECOND_NS, &st));
            CHECK(st == KEEL_IO_OK || st == KEEL_IO_CANCELED || st == KEEL_IO_CLOSED);
            keel_reactor_timer_release(timers[i]);
            callback_wait_destroy(&timer_waits[i]);
        }

        keel_os_thread_join(destroyer);
        CHECK(atomic_load_explicit(&dctx.finished, memory_order_acquire));

        callback_wait_destroy(&fd_wait);
        close_raw_fd(pair.reader);
        close_raw_fd(pair.writer);
    }
}

static void test_deadline_zero_not_empty_sentinel(void) {
    keel_deadline_queue_t queue = {0};
    keel_timer_node_t node0 = {0};
    keel_timer_node_t node10 = {0};

    kova_timer_insert(&queue, &node0, 0);
    check(kova_timer_next(&queue) == 1);
    check(kova_timer_pop(&queue, 0) == &node0);
    check(kova_timer_next(&queue) == 0);

    kova_timer_insert(&queue, &node0, 0);
    kova_timer_insert(&queue, &node10, 10);
    check(kova_timer_next(&queue) == 1);
    check(kova_timer_pop(&queue, 0) == &node0);
    check(kova_timer_next(&queue) == 10);
    check(kova_timer_pop(&queue, 10) == &node10);
    check(kova_timer_next(&queue) == 0);

    kova_timer_insert(&queue, &node0, 0);
    kova_timer_insert(&queue, &node10, 10);
    check(kova_timer_remove(&queue, &node0));
    check(kova_timer_next(&queue) == 10);
    check(kova_timer_remove(&queue, &node10));
    check(kova_timer_next(&queue) == 0);

    kova_timer_insert(&queue, &node0, 0);
    check(kova_timer_remove(&queue, &node0));
    check(kova_timer_next(&queue) == 0);
}

int main(void) {
    test_deadline_queue();
    test_deadline_zero_not_empty_sentinel();
    test_fd_not_starved_under_timer_and_cancel_storm();
    test_default_reactor_timer_sharding();
    test_destroy_preserves_batch_wakes();
    return 0;
}
