#include "rt_sched_tpc.h"
#include <stdlib.h>

#ifndef _WIN32
#include <fcntl.h>
#include <sys/socket.h>
#include <unistd.h>

typedef struct {
    int watched[2], replacement[2];
    char byte;
    int64_t received;
    atomic_bool closed, reused;
} probe_t;

static void on_ready(void* arg, keel_io_err_t result) {
    probe_t* p = arg;
    if (result != KEEL_IO_OK || kova_tpc_current_id() != 0 ||
        atomic_exchange(&p->reused, true)) abort();
}

static void on_close(void* arg, keel_io_err_t result) {
    probe_t* p = arg;
    if (result != KEEL_IO_CLOSED || kova_tpc_current_id() != 0 ||
        atomic_exchange(&p->closed, true)) abort();
}

static void rearm(void* arg) {
    probe_t* p = arg;
    if (keel_reactor_watch_fd_async(kova_tpc_local_reactor(), p->watched[0],
                                    KEEL_REACTOR_READ, 0, on_ready, p)) abort();
    if (write(p->replacement[1], "x", 1) != 1) abort();
}

static void remote_close(void* arg) {
    probe_t* p = arg;
    if (kova_tpc_current_id() != 1) abort();
    keel_tcp_close(p->watched[0]);
    if (dup2(p->replacement[0], p->watched[0]) < 0 ||
        kova_tpc_send(kova_tpc_current_group(), 0, rearm, NULL, p)) abort();
}

static void after_park(void* arg) {
    probe_t* p = arg;
    if (keel_reactor_watch_fd_async(kova_tpc_local_reactor(), p->watched[0],
                                    KEEL_REACTOR_READ, 0, on_close, p)) abort();
    if (kova_tpc_send(kova_tpc_current_group(), 1, remote_close, NULL, p)) abort();
}

static keel_coro_frame_hdr_t* init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    probe_t* p = arg;
    // The owner cannot consume this message until the read has parked.
    if (kova_tpc_send(kova_tpc_current_group(), 0, after_park, NULL, p)) abort();
    keel_coro_frame_hdr_t* frame = keel_sl_tcp_recv_bytes_init(ctx, p->watched[0],
                                                               &p->byte, 1, 0, &p->received);
    if (!frame) abort();
    return frame;
}

static void launch(void* arg) {
    if (keel_vthread_spawn_stackless_frame(kova_tpc_local_manager(), init, arg, NULL)) abort();
}
#endif

int main(void) {
#ifndef _WIN32
    probe_t p = {0};
    if (socketpair(AF_UNIX, SOCK_STREAM, 0, p.watched) ||
        socketpair(AF_UNIX, SOCK_STREAM, 0, p.replacement) ||
        fcntl(p.watched[0], F_SETFL, O_NONBLOCK) < 0) return 1;
    kova_tpc_group_t* g = kova_tpc_start(2, 4, false);
    if (!g || kova_tpc_send(g, 0, launch, NULL, &p)) return 2;
    uint64_t end = keel_monotonic_now_ns() + 3000000000ULL;
    while (!atomic_load(&p.closed) || !atomic_load(&p.reused)) {
        if (keel_monotonic_now_ns() >= end) return 3;
        keel_wait_spin_yield();
    }
    if (!kova_tpc_join(g) || p.received != -1) return 4;
    kova_tpc_destroy(g);
    close(p.watched[0]);
    close(p.watched[1]);
    close(p.replacement[0]);
    close(p.replacement[1]);
#endif
    return 0;
}
