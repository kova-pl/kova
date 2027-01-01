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
