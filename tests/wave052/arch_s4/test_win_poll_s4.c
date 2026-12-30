#include <assert.h>
#include <limits.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#include <winsock2.h>
#include <ws2tcpip.h>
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

int keel_pal_clamp_legacy_ms(uint64_t ns) {
    if (ns == UINT64_MAX) return -1;
    uint64_t ms = (ns + UINT64_C(999999)) / UINT64_C(1000000);
    return ms > (uint64_t)INT_MAX ? INT_MAX : (int)ms;
}

static size_t s4_capacity_limit_for(size_t max_size, size_t max_wsapoll,
                                    size_t event_size, size_t native_size) {
    if (event_size == 0 || native_size == 0) return 0;
    size_t event_limit = max_size / event_size;
    size_t native_limit = max_size / native_size;
    size_t byte_limit = event_limit < native_limit ? event_limit : native_limit;
    return byte_limit < max_wsapoll ? byte_limit : max_wsapoll;
}

static size_t s4_capacity_limit(size_t event_size, size_t native_size) {
    return s4_capacity_limit_for(SIZE_MAX, (size_t)INT32_MAX, event_size, native_size);
}

static size_t s4_next_capacity(size_t current, size_t needed, size_t limit) {
    const size_t min_cap = 64;
    if (needed > limit) return 0;
    if (needed <= current) return current;
    size_t cap = current < min_cap ? min_cap : current;
    if (cap > limit) cap = limit;
    while (cap < needed) {
        cap = cap > limit / 2 ? limit : cap * 2;
    }
    return cap;
}

static void test_geometric_growth_and_overflow(void) {
    const size_t event_size = sizeof(kova_pal_poll_event);
    const size_t native_size = sizeof(intptr_t) * 2;
    const size_t event_limit = SIZE_MAX / event_size;
    const size_t native_limit = SIZE_MAX / native_size;
    const size_t byte_limit = event_limit < native_limit ? event_limit : native_limit;
    const size_t expected_limit = byte_limit < (size_t)INT32_MAX ? byte_limit : (size_t)INT32_MAX;
    const size_t limit = s4_capacity_limit(event_size, native_size);
    assert(limit == expected_limit);

    /* Explicit simulated 32-bit boundary case where SIZE_MAX / event_size < INT32_MAX. */
    const size_t sim32_max = (size_t)UINT32_MAX;
    const size_t sim32_event_size = 24;
    const size_t sim32_native_size = 12;
    const size_t sim32_expected = sim32_max / sim32_event_size;
    assert(sim32_expected < (size_t)INT32_MAX);
    const size_t sim32_limit = s4_capacity_limit_for(
        sim32_max, (size_t)INT32_MAX, sim32_event_size, sim32_native_size);
    assert(sim32_limit == sim32_expected);
    assert(s4_next_capacity(0, sim32_limit + 1, sim32_limit) == 0);
    assert(s4_next_capacity(0, sim32_limit, sim32_limit) == sim32_limit);

    size_t cap = 0;
    size_t growths = 0;
    for (size_t needed = 1; needed <= 100000; ++needed) {
        size_t next = s4_next_capacity(cap, needed, limit);
        assert(next >= needed);
        assert(next <= limit);
        if (next != cap) {
            ++growths;
            cap = next;
        }
    }
    /* Floor 64 -> 131072 takes 12 doublings (well under <= 20). */
    assert(growths <= 20);
    assert(cap == 131072);

    /* Overflow and invalid-size rejection. */
    assert(s4_capacity_limit(0, native_size) == 0);
    assert(s4_capacity_limit(event_size, 0) == 0);
    assert(s4_next_capacity(0, limit + 1, limit) == 0);
    assert(s4_next_capacity(0, SIZE_MAX, limit) == 0);
    assert(s4_next_capacity(0, 1, 0) == 0);

    /* Boundary saturation at limit without wraparound. */
    assert(s4_next_capacity(limit / 2, limit, limit) == limit);
    assert(s4_next_capacity(0, limit, limit) == limit);
    assert(s4_next_capacity(128, 64, limit) == 128);
    printf("s4_growth_overflow: ok (growths_to_100k=%zu, final_cap=%zu)\n", growths, cap);
}

#if defined(_WIN32)
static SOCKET make_udp_socket(bool bind_loopback, struct sockaddr_in* out_addr) {
    SOCKET s = socket(AF_INET, SOCK_DGRAM, 0);
    assert(s != INVALID_SOCKET);
    u_long nb = 1;
    assert(ioctlsocket(s, FIONBIO, &nb) == 0);
    if (bind_loopback) {
        struct sockaddr_in addr;
        memset(&addr, 0, sizeof(addr));
        addr.sin_family = AF_INET;
        addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        addr.sin_port = 0;
        assert(bind(s, (struct sockaddr*)&addr, sizeof(addr)) == 0);
        int len = sizeof(addr);
        assert(getsockname(s, (struct sockaddr*)&addr, &len) == 0);
        if (out_addr) *out_addr = addr;
    }
    return s;
}

static void test_windows_wsapoll_path(void) {
    intptr_t handles[3] = {0, 0, 0};
    assert(kova_pal_poll_kind() == 3);
    assert(kova_pal_poll_open(handles));
    size_t wsapoll_sz = kova_pal_wsapoll_size();
    assert(wsapoll_sz == sizeof(WSAPOLLFD));

    /* 1. Guard checks on invalid inputs. */
    kova_pal_poll_event dummy = {handles[1], 0, KEEL_REACTOR_READ, 0};
    WSAPOLLFD dummy_fd;
    assert(kova_pal_wsapoll(NULL, &dummy, 1, 0) == -1);
    assert(kova_pal_wsapoll(&dummy_fd, NULL, 1, 0) == -1);
    assert(kova_pal_wsapoll(&dummy_fd, &dummy, 0, 0) == -1);
    assert(kova_pal_wsapoll(&dummy_fd, &dummy, (uint32_t)INT32_MAX + 1u, 0) == -1);

    /* 2. Empty timeout poll returns 0. */
    kova_pal_poll_event ev0 = {handles[1], 0, KEEL_REACTOR_READ, 0};
    assert(kova_pal_wsapoll(&dummy_fd, &ev0, 1, UINT64_C(5000000)) == 0);

    /* 3. Wakeup-only poll drains wakeup socket and returns 0. */
    assert(kova_pal_poll_signal(handles));
    ev0 = (kova_pal_poll_event){handles[1], 0, KEEL_REACTOR_READ, 0};
    assert(kova_pal_wsapoll(&dummy_fd, &ev0, 1, UINT64_C(50000000)) == 0);
    ev0 = (kova_pal_poll_event){handles[1], 0, KEEL_REACTOR_READ, 0};
    assert(kova_pal_wsapoll(&dummy_fd, &ev0, 1, UINT64_C(10000000)) == 0);

    /* 4. Ready-event compaction across 512 sockets (idle + 2 readable + 1 closed). */
    const uint32_t total_watches = 512;
    const uint32_t count = total_watches + 1;
    kova_pal_poll_event* events = calloc(count, sizeof(kova_pal_poll_event));
    void* storage = calloc(count, wsapoll_sz);
    assert(events && storage);
    SOCKET* sockets = calloc(total_watches, sizeof(SOCKET));
    struct sockaddr_in addrs[2];
    assert(sockets);

    events[0] = (kova_pal_poll_event){handles[1], 0, KEEL_REACTOR_READ, 0};
    const uint32_t ready_a = 17;
    const uint32_t ready_b = 403;
    const uint32_t invalid_idx = 250;
    for (uint32_t i = 0; i < total_watches; ++i) {
        if (i == ready_a) {
            sockets[i] = make_udp_socket(true, &addrs[0]);
        } else if (i == ready_b) {
            sockets[i] = make_udp_socket(true, &addrs[1]);
        } else {
            sockets[i] = make_udp_socket(false, NULL);
        }
        assert(kova_pal_poll_ctl(handles, (intptr_t)sockets[i], (uintptr_t)(1000 + i),
                                 KEEL_REACTOR_READ, 0) == KEEL_IO_OK);
        events[i + 1] = (kova_pal_poll_event){
            (intptr_t)sockets[i], (uintptr_t)(1000 + i), KEEL_REACTOR_READ, 0
        };
    }

    /* Make ready_a and ready_b readable, and close invalid_idx for POLLNVAL
     * (events[invalid_idx + 1].fd retains the closed socket handle, NOT INVALID_SOCKET). */
    SOCKET sender = make_udp_socket(false, NULL);
    assert(sendto(sender, "a", 1, 0, (struct sockaddr*)&addrs[0], sizeof(addrs[0])) == 1);
    assert(sendto(sender, "b", 1, 0, (struct sockaddr*)&addrs[1], sizeof(addrs[1])) == 1);
    closesocket(sockets[invalid_idx]);
    sockets[invalid_idx] = INVALID_SOCKET;

    int32_t ready = kova_pal_wsapoll(storage, events, count, UINT64_C(50000000));
    assert(ready == 3);

    /* Verify compacted in ascending order: ready_a, invalid_idx, ready_b. */
    assert(events[0].generation == (uintptr_t)(1000 + ready_a));
    assert(events[0].events == KEEL_REACTOR_READ);
    assert(events[0].status == KEEL_IO_OK);

    assert(events[1].generation == (uintptr_t)(1000 + invalid_idx));
    assert((events[1].events & KEEL_REACTOR_READ) != 0);
    assert(events[1].status == KEEL_IO_CLOSED);

    assert(events[2].generation == (uintptr_t)(1000 + ready_b));
    assert(events[2].events == KEEL_REACTOR_READ);
    assert(events[2].status == KEEL_IO_OK);

    /* 5. Wakeup signaled + closed socket: POLLNVAL must NOT be dropped even though
     * WSAPoll only counts the wakeup socket in its return value. */
    SOCKET stale = make_udp_socket(false, NULL);
    kova_pal_poll_event wake_nval[2] = {
        {handles[1], 0, KEEL_REACTOR_READ, 0},
        {(intptr_t)stale, 9999, KEEL_REACTOR_READ, 0},
    };
    closesocket(stale);
    assert(kova_pal_poll_signal(handles));
    int32_t wn_ready = kova_pal_wsapoll(storage, wake_nval, 2, UINT64_C(50000000));
    assert(wn_ready == 1);
    assert(wake_nval[0].generation == 9999);
    assert(wake_nval[0].status == KEEL_IO_CLOSED);

    /* 6. Idle wakeup + closed socket: verify result==0 never hides POLLNVAL. */
    SOCKET stale2 = make_udp_socket(false, NULL);
    kova_pal_poll_event idle_nval[2] = {
        {handles[1], 0, KEEL_REACTOR_READ, 0},
        {(intptr_t)stale2, 8888, KEEL_REACTOR_READ, 0},
    };
    closesocket(stale2);
    int32_t in_ready = kova_pal_wsapoll(storage, idle_nval, 2, UINT64_C(10000000));
    assert(in_ready == 1 || in_ready == -1);
    if (in_ready == 1) {
        assert(idle_nval[0].generation == 8888);
        assert(idle_nval[0].status == KEEL_IO_CLOSED);
    }

    closesocket(sender);
    for (uint32_t i = 0; i < total_watches; ++i) {
        if (sockets[i] != INVALID_SOCKET) closesocket(sockets[i]);
    }
    free(sockets);
    free(storage);
    free(events);
    kova_pal_poll_close(handles);
    printf("s4_windows_wsapoll: ok (512 watches compacted to %d ready events)\n", ready);
}
#endif

int main(void) {
    test_geometric_growth_and_overflow();
#if defined(_WIN32)
    test_windows_wsapoll_path();
#else
    assert(kova_pal_wsapoll_size() == 0);
    kova_pal_poll_event ev = {0, 0, 0, 0};
    assert(kova_pal_wsapoll(NULL, &ev, 1, 0) == -1);
    printf("s4_non_windows_stub: ok\n");
#endif
    return 0;
}
