#include "rt_sched_tpc.h"
#include <stdlib.h>
#ifndef _WIN32
#include <unistd.h>

typedef struct {
    int fd[2];
    bool shared;
    atomic_bool entered, done;
    keel_io_err_t result;
} probe_t;

static void reader(void* arg) {
    probe_t* p = arg;
    keel_reactor_t* r = p->shared ? keel_default_reactor() : kova_tpc_local_reactor();
    atomic_store(&p->entered, true);
    p->result = keel_reactor_wait_fd(r, p->fd[0], KEEL_REACTOR_READ, NULL, 0);
    atomic_store(&p->done, true);
}

static void writer(void* arg) {
    probe_t* p = arg;
    if (kova_tpc_current_id() != 0 || write(p->fd[1], "x", 1) != 1) abort();
}

static void launch_reader(void* arg) {
    if (keel_vthread_spawn_native(kova_tpc_local_manager(), reader, arg)) abort();
}

static void launch_writer(void* arg) {
    if (keel_vthread_spawn_native(kova_tpc_local_manager(), writer, arg)) abort();
}

static void await(atomic_bool* flag) {
    uint64_t end = keel_monotonic_now_ns() + 3000000000ULL;
    while (!atomic_load(flag)) {
        if (keel_monotonic_now_ns() >= end) abort();
        keel_wait_spin_yield();
    }
}

static void exercise(bool shared, bool stop) {
    probe_t p = {.shared = shared};
    kova_tpc_group_t* g = kova_tpc_start(1, 4, false);
    if (!g || pipe(p.fd) || kova_tpc_send(g, 0, launch_reader, NULL, &p)) abort();
    await(&p.entered);
    if (stop) kova_tpc_shutdown(g);
    else if (kova_tpc_send(g, 0, launch_writer, NULL, &p)) abort();
    await(&p.done);
    if (!kova_tpc_join(g) || p.result != (stop ? KEEL_IO_CANCELED : KEEL_IO_OK)) abort();
    kova_tpc_destroy(g);
    close(p.fd[0]);
    close(p.fd[1]);
}
#endif

int main(void) {
#ifndef _WIN32
    exercise(false, false);
    exercise(false, true);
    exercise(true, false);
    exercise(true, true);
#endif
    return 0;
}
