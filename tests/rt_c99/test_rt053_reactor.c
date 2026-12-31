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
#endif

int main(void) {
#ifndef _WIN32
    keel_reactor_t *r = kova_reactor_local_create();
    CHECK(r);
    fanout(r);
    keel_reactor_destroy(r);
#endif
    return 0;
}
