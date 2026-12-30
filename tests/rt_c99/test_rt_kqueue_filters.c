#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#if !defined(_WIN32)
#include <sys/socket.h>
#include <unistd.h>
#endif

#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_io.h"
#include "kova_pal_io.h"
#include "rt_stackless_internal.h"

/* Minimal link stubs for standalone compilation with runtime/native/kova_pal_io.c. */
keel_current_carrier_t keel_current_carrier(void) {
    keel_current_carrier_t carrier = {0, 0};
    return carrier;
}

keel_carrier_heartbeat_128b_t* keel_carrier_hb128_current(void) {
    return NULL;
}

void keel_carrier_hb128_record_io_poll(keel_carrier_heartbeat_128b_t* slot,
                                       int is_zero_timeout, int is_empty_wake) {
    (void)slot;
    (void)is_zero_timeout;
    (void)is_empty_wake;
}

#if !defined(__linux__) && !defined(_WIN32)

static void make_nonblocking(int fd) {
    int flags = fcntl(fd, F_GETFL, 0);
    assert(flags >= 0);
    assert(fcntl(fd, F_SETFL, flags | O_NONBLOCK) == 0);
}

static void make_ready_socketpair(int sv[2], bool make_sv0_readable, bool make_sv1_readable) {
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, sv) == 0);
    make_nonblocking(sv[0]);
    make_nonblocking(sv[1]);
    if (make_sv0_readable) {
        char byte = 'r';
        assert(write(sv[1], &byte, 1) == 1);
    }
    if (make_sv1_readable) {
        char byte = 'w';
        assert(write(sv[0], &byte, 1) == 1);
    }
}

static uint32_t collect_mask_for_gen(const intptr_t handles[3], uintptr_t expected_gen,
                                     uint32_t wanted_mask) {
    kova_pal_poll_event events[256];
    uint32_t seen = 0;
    for (int attempt = 0; attempt < 8 && (seen & wanted_mask) != wanted_mask; ++attempt) {
        int32_t rc = kova_pal_poll_wait(handles, NULL, 0, events, UINT64_C(50000000));
        assert(rc >= 0);
        if (rc == 0) break;
        for (int32_t i = 0; i < rc; ++i) {
            assert(events[i].generation == expected_gen);
            assert(events[i].status == KEEL_IO_OK);
            seen |= events[i].events;
        }
    }
    return seen;
}

static void test_single_read(const intptr_t handles[3]) {
    int sv[2];
    make_ready_socketpair(sv, true, false);
    const uintptr_t gen = 0x101;

    assert(kova_pal_poll_ctl(handles, sv[0], gen, KEEL_REACTOR_READ, 0) == KEEL_IO_OK);
    uint32_t seen = collect_mask_for_gen(handles, gen, KEEL_REACTOR_READ);
    assert(seen == KEEL_REACTOR_READ);

    /* EV_DISPATCH disables the filter after delivery until re-enabled. */
    kova_pal_poll_event events[256];
    assert(kova_pal_poll_wait(handles, NULL, 0, events, UINT64_C(10000000)) == 0);

    assert(kova_pal_poll_ctl(handles, sv[0], gen, 0, KEEL_REACTOR_READ) == KEEL_IO_OK);
    close(sv[0]);
    close(sv[1]);
}

static void test_single_write(const intptr_t handles[3]) {
    int sv[2];
    make_ready_socketpair(sv, false, false);
    const uintptr_t gen = 0x202;

    assert(kova_pal_poll_ctl(handles, sv[0], gen, KEEL_REACTOR_WRITE, 0) == KEEL_IO_OK);
    uint32_t seen = collect_mask_for_gen(handles, gen, KEEL_REACTOR_WRITE);
    assert(seen == KEEL_REACTOR_WRITE);

    /* EV_DISPATCH one-shot check. */
    kova_pal_poll_event events[256];
    assert(kova_pal_poll_wait(handles, NULL, 0, events, UINT64_C(10000000)) == 0);

    assert(kova_pal_poll_ctl(handles, sv[0], gen, 0, KEEL_REACTOR_WRITE) == KEEL_IO_OK);
    close(sv[0]);
    close(sv[1]);
}

static void test_read_write_reenable_and_delete(const intptr_t handles[3]) {
    int sv[2];
    make_ready_socketpair(sv, true, false);
    const uintptr_t gen = 0x303;
    const uint32_t both = KEEL_REACTOR_READ | KEEL_REACTOR_WRITE;

    /* Register both READ and WRITE in a single kova_pal_poll_ctl call. */
    assert(kova_pal_poll_ctl(handles, sv[0], gen, both, 0) == KEEL_IO_OK);
    uint32_t seen = collect_mask_for_gen(handles, gen, both);
    assert(seen == both);

    /* Both filters should now be disabled by EV_DISPATCH. */
    kova_pal_poll_event events[256];
    assert(kova_pal_poll_wait(handles, NULL, 0, events, UINT64_C(10000000)) == 0);

    /* Re-enable both existing filters via EV_ENABLE. */
    assert(kova_pal_poll_ctl(handles, sv[0], gen, both, both) == KEEL_IO_OK);
    seen = collect_mask_for_gen(handles, gen, both);
    assert(seen == both);

    /* Re-enable a single existing filter (READ only) and verify only READ fires. */
    assert(kova_pal_poll_ctl(handles, sv[0], gen, KEEL_REACTOR_READ, both) == KEEL_IO_OK);
    seen = collect_mask_for_gen(handles, gen, KEEL_REACTOR_READ);
    assert(seen == KEEL_REACTOR_READ);

    /* Delete both filters and confirm no residual registration remains. */
    assert(kova_pal_poll_ctl(handles, sv[0], gen, 0, both) == KEEL_IO_OK);
    assert(kova_pal_poll_wait(handles, NULL, 0, events, UINT64_C(10000000)) == 0);

    /* Attempting EV_ENABLE on deleted filters must report ENOENT -> KEEL_IO_CLOSED. */
    assert(kova_pal_poll_ctl(handles, sv[0], gen, KEEL_REACTOR_READ, KEEL_REACTOR_READ) ==
           KEEL_IO_CLOSED);
    assert(kova_pal_poll_ctl(handles, sv[0], gen, KEEL_REACTOR_WRITE, KEEL_REACTOR_WRITE) ==
           KEEL_IO_CLOSED);

    close(sv[0]);
    close(sv[1]);
}

static void test_max_valid_batch_64(const intptr_t handles[3]) {
    enum { PAIR_COUNT = 32, BATCH_COUNT = 64 };
    int pairs[PAIR_COUNT][2];
    kova_pal_poll_change changes[BATCH_COUNT];
    uint32_t observed[BATCH_COUNT];
    memset(observed, 0, sizeof(observed));

    const uint32_t both = KEEL_REACTOR_READ | KEEL_REACTOR_WRITE;
    const uintptr_t gen_base = 0x1000;

    for (int i = 0; i < PAIR_COUNT; ++i) {
        make_ready_socketpair(pairs[i], true, true);
        int idx0 = i * 2;
        int idx1 = i * 2 + 1;
        changes[idx0] = (kova_pal_poll_change){pairs[i][0], gen_base + (uintptr_t)idx0, both, 0};
        changes[idx1] = (kova_pal_poll_change){pairs[i][1], gen_base + (uintptr_t)idx1, both, 0};
    }

    kova_pal_poll_event events[256];
    int32_t rc = kova_pal_poll_wait(handles, changes, BATCH_COUNT, events, UINT64_C(50000000));
    assert(rc >= 0);

    int remaining = BATCH_COUNT * 2;
    for (int32_t i = 0; i < rc; ++i) {
        assert(events[i].status == KEEL_IO_OK);
        assert(events[i].generation >= gen_base &&
               events[i].generation < gen_base + BATCH_COUNT);
        size_t idx = (size_t)(events[i].generation - gen_base);
        if ((observed[idx] & events[i].events) == 0) {
            observed[idx] |= events[i].events;
            --remaining;
        }
    }

    for (int attempt = 0; attempt < 8 && remaining > 0; ++attempt) {
        rc = kova_pal_poll_wait(handles, NULL, 0, events, UINT64_C(50000000));
        assert(rc >= 0);
        if (rc == 0) break;
        for (int32_t i = 0; i < rc; ++i) {
            assert(events[i].status == KEEL_IO_OK);
            assert(events[i].generation >= gen_base &&
                   events[i].generation < gen_base + BATCH_COUNT);
            size_t idx = (size_t)(events[i].generation - gen_base);
            if ((observed[idx] & events[i].events) == 0) {
                observed[idx] |= events[i].events;
                --remaining;
            }
        }
    }

    assert(remaining == 0);
    for (int i = 0; i < BATCH_COUNT; ++i) {
        assert(observed[i] == both);
        assert(kova_pal_poll_ctl(handles, changes[i].fd, changes[i].generation, 0, both) ==
               KEEL_IO_OK);
    }
    for (int i = 0; i < PAIR_COUNT; ++i) {
        close(pairs[i][0]);
        close(pairs[i][1]);
    }
}

static void test_invalid_batches_fail_without_partial_submit(const intptr_t handles[3]) {
    int sv[2];
    make_ready_socketpair(sv, true, false);
    const uint32_t both = KEEL_REACTOR_READ | KEEL_REACTOR_WRITE;

    kova_pal_poll_change oversized[65];
    for (int i = 0; i < 65; ++i) {
        oversized[i] = (kova_pal_poll_change){sv[0], (uintptr_t)(0x5000 + i), both, 0};
    }

    kova_pal_poll_event events[256];
    assert(kova_pal_poll_wait(handles, oversized, 65, events, 0) == -1);
    assert(kova_pal_poll_wait(handles, oversized, -1, events, 0) == -1);
    assert(kova_pal_poll_wait(handles, oversized, INT32_MIN, events, 0) == -1);
    assert(kova_pal_poll_wait(handles, NULL, 1, events, 0) == -1);

    /* Ensure no partial submission occurred from the rejected oversized batch. */
    assert(kova_pal_poll_wait(handles, NULL, 0, events, UINT64_C(10000000)) == 0);

    close(sv[0]);
    close(sv[1]);
}

static void test_registration_errors_over_ready_cap(const intptr_t handles[3]) {
    enum { PAIR_COUNT = 31, VALID_CHANGES = PAIR_COUNT * 2, BATCH_COUNT = 64 };
    int pairs[PAIR_COUNT][2];
    kova_pal_poll_change changes[BATCH_COUNT];
    uint32_t observed[BATCH_COUNT];
    bool invalid_seen[2] = {false, false};
    memset(observed, 0, sizeof(observed));

    const uint32_t both = KEEL_REACTOR_READ | KEEL_REACTOR_WRITE;
    const uintptr_t gen_base = 0x7000;
    for (int i = 0; i < PAIR_COUNT; ++i) {
        make_ready_socketpair(pairs[i], true, true);
        int idx0 = i * 2;
        int idx1 = i * 2 + 1;
        changes[idx0] = (kova_pal_poll_change){pairs[i][0], gen_base + (uintptr_t)idx0, both, 0};
        changes[idx1] = (kova_pal_poll_change){pairs[i][1], gen_base + (uintptr_t)idx1, both, 0};
    }
    for (int i = VALID_CHANGES; i < BATCH_COUNT; ++i) {
        changes[i] = (kova_pal_poll_change){-1, gen_base + (uintptr_t)i, both, 0};
    }

    kova_pal_poll_event events[256];
    for (int attempt = 0; attempt < 8; ++attempt) {
        int32_t rc = kova_pal_poll_wait(handles, attempt == 0 ? changes : NULL,
                                        attempt == 0 ? BATCH_COUNT : 0, events,
                                        UINT64_C(50000000));
        assert(rc >= 0);
        for (int32_t i = 0; i < rc; ++i) {
            assert(events[i].generation >= gen_base &&
                   events[i].generation < gen_base + BATCH_COUNT);
            size_t idx = (size_t)(events[i].generation - gen_base);
            if (idx >= VALID_CHANGES) {
                assert(events[i].status == KEEL_IO_CLOSED);
                assert(events[i].events == both);
                invalid_seen[idx - VALID_CHANGES] = true;
            } else {
                assert(events[i].status == KEEL_IO_OK);
                observed[idx] |= events[i].events;
            }
        }
        bool complete = invalid_seen[0] && invalid_seen[1];
        for (int i = 0; i < VALID_CHANGES; ++i) complete = complete && observed[i] == both;
        if (complete) break;
    }

    assert(invalid_seen[0] && invalid_seen[1]);
    for (int i = 0; i < VALID_CHANGES; ++i) {
        assert(observed[i] == both);
        assert(kova_pal_poll_ctl(handles, changes[i].fd, changes[i].generation, 0, both) ==
               KEEL_IO_OK);
    }
    for (int i = 0; i < PAIR_COUNT; ++i) {
        close(pairs[i][0]);
        close(pairs[i][1]);
    }
}

static void test_zero_change_wait_and_signal(const intptr_t handles[3]) {
    kova_pal_poll_event events[256];
    assert(kova_pal_poll_wait(handles, NULL, 0, events, UINT64_C(5000000)) == 0);

    assert(kova_pal_poll_signal(handles));
    int32_t rc = kova_pal_poll_wait(handles, NULL, 0, events, UINT64_C(50000000));
    assert(rc == 1);
    assert(events[0].generation == 0);
    assert(events[0].status == KEEL_IO_OK);
}

int main(void) {
    assert(kova_pal_poll_kind() == 2);
    intptr_t handles[3] = {0, 0, 0};
    assert(kova_pal_poll_open(handles));

    test_single_read(handles);
    test_single_write(handles);
    test_read_write_reenable_and_delete(handles);
    test_max_valid_batch_64(handles);
    test_invalid_batches_fail_without_partial_submit(handles);
    test_registration_errors_over_ready_cap(handles);
    test_zero_change_wait_and_signal(handles);

    kova_pal_poll_close(handles);
    printf("test_rt_kqueue_filters: PASS\n");
    return 0;
}

#else

int main(void) {
    printf("test_rt_kqueue_filters: SKIP (kqueue platform required)\n");
    return 0;
}

#endif
