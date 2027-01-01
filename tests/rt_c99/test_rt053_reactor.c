#include "rt053_fixture.h"
#include "kova/runtime/rt_io.h"
#include <stdio.h>
#include <stdlib.h>
#ifndef _WIN32
#include <unistd.h>
#include "kova/runtime/rt_internal.h"
#define CHECK(e) do { if (!(e)) { fprintf(stderr, "%d: %s\n", __LINE__, #e); abort(); } } while (0)

extern keel_reactor_t *kova_reactor_local_create(void);
extern bool kova_reactor_local_turn(keel_reactor_t *, uint64_t);
static int count;
static void notify(void *raw, int32_t status) {
    int *seen = raw;
    CHECK(status == KEEL_IO_OK && !*seen);
    *seen = 1;
    count++;
}

static void fanout(keel_reactor_t *r) {
    enum { N = 129 };
    int fd[2], seen[N] = {0};
    void *handles[N];
    CHECK(!pipe(fd));
    uint64_t deadline = keel_monotonic_now_ns() + UINT64_C(30000000000);
    for (int i = 0; i < N; ++i) {
        CHECK(!keel_reactor_wait_fd_async(r, fd[0], KEEL_REACTOR_READ, NULL,
                                          deadline - i, notify, &seen[i], &handles[i]));
        CHECK(handles[i]);
    }
    keel_reactor_wait_fd_release(handles[0]);
    keel_reactor_wait_fd_release(handles[64]);
    CHECK(write(fd[1], "x", 1) == 1);
    CHECK(kova_reactor_local_turn(r, 1000000000));
    CHECK(count > 0 && count <= 32);
    keel_reactor_wait_fd_release(handles[N - 1]);
    for (int n = 0; n < 256 && count < N - 3; ++n) {
        int prior = count;
        CHECK(kova_reactor_local_turn(r, 0));
        CHECK(count - prior <= 32);
    }
    CHECK(count == N - 3);
    for (int i = 1; i < N - 1; ++i) {
        if (i == 64) continue;
        CHECK(seen[i]);
        keel_reactor_wait_fd_release(handles[i]);
    }
    CHECK(keel_reactor_close_fd(r, fd[0]) == KEEL_IO_OK);
    close(fd[1]);
}

static int expired;
static void timeout_wait(void *arg, int32_t status) {
    int *seen = arg;
    CHECK(status == KEEL_IO_WOULD_BLOCK && !*seen);
    *seen = 1;
    ++expired;
}

static void deadline_fanout(keel_reactor_t *r) {
    enum { N = 1000 };
    int fd[2], seen[N] = {0};
    void *handles[N];
    CHECK(!pipe(fd));
    uint64_t deadline = keel_monotonic_now_ns() + 200000000;
    for (int i = 0; i < N; ++i) {
        CHECK(!keel_reactor_wait_fd_async(r, fd[0], KEEL_REACTOR_READ, NULL,
              deadline, timeout_wait, &seen[i], &handles[i]) && handles[i]);
    }
    // All waits are due when the read event first becomes observable.
    while (keel_monotonic_now_ns() < deadline) {}
    CHECK(write(fd[1], "x", 1) == 1);
    while (expired < N) {
        int prior = expired;
        CHECK(kova_reactor_local_turn(r, 1000000000));
        CHECK(expired > prior && expired - prior <= 32);
    }
    for (int i = 0; i < N; ++i) {
        CHECK(seen[i]);
        keel_reactor_wait_fd_release(handles[i]);
    }
    CHECK(!keel_reactor_close_fd(r, fd[0]));
    close(fd[1]);
}

static int repl_armed, repl_expired, repl_target_fd, repl_ready_seen, repl_close_seen;
static keel_reactor_t *repl_reactor;
static void *repl_handles[512];
static int repl_seen[512];

static void repl_ready_cb(void *arg, int32_t status) {
    (void)arg;
    CHECK(status == KEEL_IO_OK && !repl_ready_seen);
    repl_ready_seen = 1;
}

static void repl_close_cb(void *arg, int32_t status) {
    (void)arg;
    CHECK(status == KEEL_IO_CLOSED && !repl_close_seen);
    repl_close_seen = 1;
}

static void repl_timer_cb(void *arg, int32_t status) {
    int *seen = arg;
    CHECK(status == KEEL_IO_WOULD_BLOCK && !*seen);
    *seen = 1;
    ++repl_expired;
    // Replenish immediately inside the callback with a fresh deadline (> old cutoff)
    // that expires before the next turn runs.
    if (repl_armed < 512 && (!repl_ready_seen || !repl_close_seen)) {
        int idx = repl_armed++;
        uint64_t next = keel_monotonic_now_ns() + 50000;
        int rc = keel_reactor_wait_fd_async(repl_reactor, repl_target_fd, KEEL_REACTOR_READ,
              NULL, next, repl_timer_cb, &repl_seen[idx], &repl_handles[idx]);
        if (rc == KEEL_IO_OK) {
            CHECK(repl_handles[idx]);
        } else {
            CHECK(rc == KEEL_IO_WOULD_BLOCK && !repl_handles[idx]);
            --repl_armed;
        }
    }
}

static void sustained_timers_do_not_starve_fd_and_close(keel_reactor_t *r) {
    int timer_fd[2], ready_fd[2], close_fd[2];
    void *ready_handle = NULL, *close_handle = NULL;
    CHECK(!pipe(timer_fd) && !pipe(ready_fd) && !pipe(close_fd));
    repl_reactor = r;
    repl_target_fd = timer_fd[0];
    repl_armed = 0;
    repl_expired = 0;
    repl_ready_seen = 0;
    repl_close_seen = 0;
    for (int i = 0; i < 512; ++i) {
        repl_handles[i] = NULL;
        repl_seen[i] = 0;
    }

    // Arm 40 timers that all expire together (> 32 slice budget).
    uint64_t deadline = keel_monotonic_now_ns() + 20000000;
    for (int i = 0; i < 40; ++i) {
        int idx = repl_armed++;
        CHECK(!keel_reactor_wait_fd_async(r, timer_fd[0], KEEL_REACTOR_READ, NULL,
              deadline, repl_timer_cb, &repl_seen[idx], &repl_handles[idx]) && repl_handles[idx]);
    }

    // Arm an FD readiness wait and a wait that will be closed remotely.
    CHECK(!keel_reactor_wait_fd_async(r, ready_fd[0], KEEL_REACTOR_READ, NULL,
          0, repl_ready_cb, NULL, &ready_handle) && ready_handle);
    CHECK(!keel_reactor_wait_fd_async(r, close_fd[0], KEEL_REACTOR_READ, NULL,
          0, repl_close_cb, NULL, &close_handle) && close_handle);

    while (keel_monotonic_now_ns() < deadline) {}
    CHECK(write(ready_fd[1], "r", 1) == 1);
    keel_reactor_t *closer = kova_reactor_local_create();
    CHECK(closer && !keel_reactor_close_fd(closer, close_fd[0]));
    keel_reactor_destroy(closer);
    close(close_fd[1]);

    // Between turns, ensure newly replenished timers have already passed their
    // deadline so an unfrozen cutoff keeps seeing >32 due timers every turn.
    // With cutoff frozen per epoch, both readiness and remote close still
    // complete in just 4 turns (2 epochs x 2 slices).
    int turns = 0;
    for (; turns < 10 && (!repl_ready_seen || !repl_close_seen); ++turns) {
        CHECK(kova_reactor_local_turn(r, 0));
        uint64_t wait_until = keel_monotonic_now_ns() + 100000;
        while (keel_monotonic_now_ns() < wait_until) {}
    }
    CHECK(repl_ready_seen && repl_close_seen);
    CHECK(repl_expired >= 40);

    // Drain any still-armed replenishment timers cleanly.
    while (repl_expired < repl_armed) {
        CHECK(kova_reactor_local_turn(r, 100000000));
    }
    for (int i = 0; i < repl_armed; ++i) {
        CHECK(repl_seen[i]);
        keel_reactor_wait_fd_release(repl_handles[i]);
    }
    keel_reactor_wait_fd_release(ready_handle);
    keel_reactor_wait_fd_release(close_handle);
    CHECK(!keel_reactor_close_fd(r, timer_fd[0]));
    CHECK(!keel_reactor_close_fd(r, ready_fd[0]));
    close(timer_fd[1]);
    close(ready_fd[1]);
}

static int closed;
static void terminal(void *arg, int32_t status) {
    int *seen = arg;
    CHECK(status == KEEL_IO_CLOSED && !*seen);
    *seen = 1;
    ++closed;
}

enum close_case { LOCAL_CLOSE, REMOTE_CLOSE, ARM_ERROR };
static void terminal_fanout(keel_reactor_t *r, enum close_case mode) {
    enum { N = 1025 };
    int fd[2], seen[N] = {0};
    void *handles[N];
    closed = 0;
    CHECK(!pipe(fd));
    uint64_t deadline = keel_monotonic_now_ns() + 200000000;
    for (int i = 0; i < N; ++i) {
        CHECK(!keel_reactor_wait_fd_async(r, fd[0], KEEL_REACTOR_READ, NULL,
              deadline - i, terminal, &seen[i], &handles[i]) && handles[i]);
    }
    if (mode == ARM_ERROR) {
        CHECK(!close(fd[0]));
        void *rejected = (void *)(uintptr_t)1;
        CHECK(keel_reactor_wait_fd_async(r, fd[0], KEEL_REACTOR_WRITE, NULL, 0,
              terminal, &seen[0], &rejected) == KEEL_IO_CLOSED && !rejected);
    } else {
        keel_reactor_t *closer = mode == REMOTE_CLOSE ? kova_reactor_local_create() : r;
        CHECK(closer && !keel_reactor_close_fd(closer, fd[0]));
        if (closer != r) keel_reactor_destroy(closer);
    }
    CHECK(!closed);
    close(fd[1]);
    // Reuse the same descriptor before any old terminal callbacks run.
    int fresh[2], ready = 0;
    void *handle;
    CHECK(!pipe(fresh));
    if (fresh[0] != fd[0]) {
        CHECK(dup2(fresh[0], fd[0]) == fd[0]);
        close(fresh[0]);
    }
    CHECK(!keel_reactor_wait_fd_async(r, fd[0], KEEL_REACTOR_READ, NULL,
          0, notify, &ready, &handle) && handle);
    CHECK(write(fresh[1], "y", 1) == 1);
    keel_reactor_wait_fd_release(handles[0]);
    keel_reactor_wait_fd_release(handles[N - 1]);
    // Expiration must not overtake the terminal cursor or bypass its budget.
    if (mode == LOCAL_CLOSE) while (keel_monotonic_now_ns() < deadline) {}
    for (int turn = 0; turn < 2 * N && (closed < N - 2 || !ready); ++turn) {
        int prior = closed;
        CHECK(kova_reactor_local_turn(r, 0));
        CHECK(closed - prior <= 32);
    }
    CHECK(ready && closed == N - 2 && !seen[0] && !seen[N - 1]);
    for (int i = 1; i < N - 1; ++i) {
        CHECK(seen[i]);
        keel_reactor_wait_fd_release(handles[i]);
    }
    keel_reactor_wait_fd_release(handle);
    CHECK(!keel_reactor_close_fd(r, fd[0]));
    close(fresh[1]);
}

static void reuse_fd(keel_reactor_t *r) {
    int fd[2], replacement[2];
    CHECK(!pipe(fd));
    keel_cancel_state_t cancel;
    keel_cancel_init(&cancel, NULL, 0);
    kova_io_completion_t old, fresh;
    rt053_completion_init(&old, 1, 1, 1);
    rt053_completion_init(&fresh, 1, 2, 1);
    void *handle = NULL;
    CHECK(!kova_reactor_wait_fd_completion(r, fd[0], 1, &cancel, 0, &old, &handle));
    CHECK(handle);
    // The driver's detached list holds the last registration reference.
    keel_cancel_trigger(&cancel);
    keel_reactor_wait_fd_release(handle);
    CHECK(!keel_reactor_close_fd(r, fd[0]));
    close(fd[1]);
    CHECK(!pipe(replacement));
    if (replacement[0] != fd[0]) {
        CHECK(dup2(replacement[0], fd[0]) == fd[0]);
        close(replacement[0]);
    }
    CHECK(!kova_reactor_wait_fd_completion(r, fd[0], 1, NULL, 0, &fresh, &handle));
    CHECK(handle && kova_reactor_local_turn(r, 0));
    int32_t status;
    CHECK(kova_completion_read(&old, &status, NULL) && status == KEEL_IO_CANCELED);
    CHECK(!keel_reactor_wait_fd_poll(handle, &status));
    CHECK(write(replacement[1], "x", 1) == 1);
    CHECK(kova_reactor_local_turn(r, 1000000000));
    CHECK(keel_reactor_wait_fd_poll(handle, &status) && status == KEEL_IO_OK);
    keel_reactor_wait_fd_release(handle);
    CHECK(!keel_reactor_close_fd(r, fd[0]));
    close(replacement[1]);
    CHECK(atomic_load(&old.refs) == 1 && atomic_load(&fresh.refs) == 1);
    completion_release(&old);
    completion_release(&fresh);
}

static void withdraw_timer(keel_reactor_t *r) {
    kova_io_completion_t c;
    rt053_completion_init(&c, 1, 1, 1);
    void *handle = NULL;
    CHECK(!kova_reactor_sleep_completion(r, UINT64_C(60000000000), NULL, &c, &handle));
    CHECK(handle);
    keel_reactor_timer_release(handle);
    int32_t status;
    CHECK(kova_completion_read(&c, &status, NULL) && status == KEEL_IO_CANCELED);
    CHECK(atomic_load(&c.refs) == 1);
    completion_release(&c);
}

static atomic_int entered, resume, dropped;
static bool hold_producer(kova_io_completion_t *c, void *target) {
    CHECK(target == &entered && c->source == KOVA_COMPLETION_FD);
    atomic_store(&entered, 1);
    while (!atomic_load(&resume)) {}
    return false;
}
static void release_target(kova_io_completion_t *c, void *target) {
    CHECK(target == &entered && !atomic_load(&c->task));
    CHECK(!atomic_exchange(&dropped, 1));
}

static void release_during_publication(void) {
    keel_reactor_t *r = keel_reactor_create();
    int fd[2];
    CHECK(r && !pipe(fd));
    kova_io_completion_t c;
    rt053_completion_init(&c, 1, 1, 1);
    static const kova_completion_binding_t ops = {hold_producer, release_target, NULL};
    kova_completion_bind(&c, &entered, NULL, 0, &ops);
    void *handle;
    CHECK(!kova_reactor_wait_fd_completion(r, fd[0], KEEL_REACTOR_READ, NULL, 0, &c, &handle));
    CHECK(handle && write(fd[1], "x", 1) == 1);
    while (!atomic_load(&entered)) {}
    // The producer can only finish after release returns.
    keel_reactor_wait_fd_release(handle);
    CHECK(!atomic_load(&dropped) && !kova_completion_pin(&c));
    completion_release(&c);
    atomic_store(&resume, 1);
    CHECK(!keel_reactor_close_fd(r, fd[0]));
    close(fd[1]);
    keel_reactor_destroy(r);
    CHECK(atomic_load(&dropped) && atomic_load(&c.phase) == KOVA_IO_RETIRED);
}
#endif

int main(void) {
#ifndef _WIN32
    keel_reactor_t *r = kova_reactor_local_create();
    CHECK(r);
    fanout(r);
    deadline_fanout(r);
    sustained_timers_do_not_starve_fd_and_close(r);
    terminal_fanout(r, LOCAL_CLOSE);
    terminal_fanout(r, REMOTE_CLOSE);
    terminal_fanout(r, ARM_ERROR);
    reuse_fd(r);
    withdraw_timer(r);
    keel_reactor_destroy(r);
    release_during_publication();
#endif
    return 0;
}
