#include "rt_sched_tpc.h"
#include "kova_pal_io.h"

#if defined(__APPLE__) || defined(__linux__)
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>
#ifdef __APPLE__
#include <sys/event.h>
#else
#include <sys/epoll.h>
#endif

typedef struct {
    keel_os_thread_id_t closer;
    atomic_bool called;
} probe_t;

static void closed(void* arg, keel_io_err_t result) {
    probe_t* p = arg;
    if (result != KEEL_IO_CLOSED || keel_os_thread_is_current(p->closer) ||
        atomic_exchange(&p->called, true)) abort();
}

// Break only the control registration of this private process reactor.
// The watched socket, driver and blocking poll all remain live.
static void disable_control(int fd, uint64_t end) {
    // Shard's repr(C) prefix and SHARD_POLLING in runtime/io/watch.kova.
    enum { SHARD_POLLING = 182 };
    struct { intptr_t handles[3]; keel_os_mutex_t* gate; } owner;
    for (;;) {
        const unsigned char* shard = kova_tpc_lock_watch_owner(fd, NULL);
        if (!shard || keel_monotonic_now_ns() >= end) abort();
        memcpy(&owner, shard, sizeof(owner));
        if (shard[SHARD_POLLING]) break;
        keel_os_mutex_unlock(owner.gate);
        keel_wait_spin_yield();
    }
#ifdef __APPLE__
    struct kevent event;
    EV_SET(&event, 0, EVFILT_USER, EV_DELETE, 0, 0, NULL);
    if (kevent((int)owner.handles[0], &event, 1, NULL, 0, NULL) != 0 ||
        kova_pal_poll_signal(owner.handles)) abort();
#else
    // Linux's eventfd write reports success even if epoll lost its watch.
    if (epoll_ctl((int)owner.handles[0], EPOLL_CTL_DEL, (int)owner.handles[1], NULL)) abort();
#endif
    keel_os_mutex_unlock(owner.gate);
}
#endif

int main(void) {
#if defined(__APPLE__) || defined(__linux__)
    int pair[2];
    probe_t p = {.closer = keel_os_thread_id()};
    keel_reactor_t* owner = keel_reactor_create();
    keel_reactor_t* closer = kova_reactor_local_create();
    if (!owner || !closer || socketpair(AF_UNIX, SOCK_STREAM, 0, pair)) return 1;
    if (keel_reactor_watch_fd_async(owner, pair[0], KEEL_REACTOR_READ, 0, closed, &p)) return 2;
    uint64_t end = keel_monotonic_now_ns() + 3000000000ULL;
    disable_control(pair[0], end);
    if (keel_reactor_close_fd(closer, pair[0]) != KEEL_IO_OK) return 3;
    while (!atomic_load(&p.called)) {
        if (keel_monotonic_now_ns() >= end) return 4;
        keel_wait_spin_yield();
    }
    keel_reactor_destroy(owner);
    keel_reactor_destroy(closer);
    close(pair[1]);
#endif
    return 0;
}
