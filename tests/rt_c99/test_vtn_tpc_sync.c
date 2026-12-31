#include "rt_sched_tpc.h"
#include <stdio.h>
#include <stdlib.h>
#ifndef _WIN32
#include <unistd.h>

#define CHECK(test) do { if (!(test)) { fprintf(stderr, "line %d: %s\n", __LINE__, #test); abort(); } } while (0)
#define LIMIT_NS UINT64_C(3000000000)

typedef struct {
    int fd[2], reply[2], cross[2][2];
    bool shared, stop;
    atomic_bool entered, done, mailed, answered;
    atomic_uint armed;
    keel_io_err_t result;
} probe_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    probe_t* probe;
    unsigned id, round;
    int32_t status;
} frame_t;

static void send_byte(int fd) {
    CHECK(write(fd, "x", 1) == 1);
}

static int32_t resume(keel_coro_frame_hdr_t* hdr, keel_task_ctx_t* ctx) {
    frame_t* f = (frame_t*)hdr;
    probe_t* p = f->probe;
    int fd = p->cross[f->id][0];
    CHECK(kova_tpc_current_id() == 0 && !atomic_load(&p->done));
    if (!f->round) {
        // The outer wait must neither lend its carrier episode nor admit
        // a second synchronous wait, even on another reactor.
        keel_carrier_waker_t waker = keel_coro_arm_waker();
        CHECK(waker.target);
        keel_coro_disarm_waker(waker);
        keel_waker_release(waker);
        CHECK(keel_reactor_sleep_ns(kova_tpc_local_reactor(), 1, NULL) == KEEL_IO_WOULD_BLOCK);
        CHECK(keel_reactor_sleep_ns(keel_default_reactor(), 1, NULL) == KEEL_IO_WOULD_BLOCK);
    } else {
        char byte;
        CHECK(f->status == KEEL_IO_OK && read(fd, &byte, 1) == 1 && byte == 'x');
        // A passes the token to B, then suspends again until B replies.
        send_byte(f->round == 2 ? p->fd[1] : p->cross[1 - f->id][1]);
        if (f->id == 1 || f->round == 2) {
            hdr->flags |= KEEL_CORO_HDR_COMPLETED;
            return KEEL_POLL_READY;
        }
    }
    CHECK(keel_sl_reactor_wait_fd_init(ctx, NULL, fd, KEEL_REACTOR_READ, NULL,
                                       keel_monotonic_now_ns() + LIMIT_NS, &f->status));
    if (f->round == 0) atomic_fetch_add(&p->armed, 1);
    ++f->round;
    return KEEL_POLL_TAILCALL;
}

static int32_t drop(keel_coro_frame_hdr_t* hdr, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, hdr, hdr->async_hdr.frame_size, hdr->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* init(keel_task_ctx_t* ctx, void* arg, void* out) {
    uint32_t flags = 0;
    frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(f);
    *f = (frame_t){.probe = arg, .id = out != NULL};
    keel_coro_frame_link(ctx, &f->hdr, resume, drop, "tpc.cross", sizeof(*f), flags);
    return &f->hdr;
}

static void native_peer(void* arg) {
    probe_t* p = arg;
    // Only the reader can supply this reply. Running this peer inline
    // during the reader's wait would deadlock the shard.
    CHECK(keel_reactor_wait_fd(kova_tpc_local_reactor(), p->reply[0], KEEL_REACTOR_READ,
                               NULL, keel_monotonic_now_ns() + LIMIT_NS) == KEEL_IO_OK);
    CHECK(atomic_load(&p->done));
    atomic_store(&p->answered, true);
}

static void mailbox(void* arg);

static void reader(void* arg) {
    probe_t* p = arg;
    keel_reactor_t* r = p->shared ? keel_default_reactor() : kova_tpc_local_reactor();
    if (!p->stop) {
        int64_t manager = kova_tpc_local_manager();
        CHECK(!kova_tpc_send(kova_tpc_current_group(), 0, mailbox, NULL, p));
        CHECK(!keel_vthread_spawn_native(manager, native_peer, p));
        CHECK(!keel_vthread_spawn_stackless_frame(manager, init, p, NULL));
        CHECK(!keel_vthread_spawn_stackless_frame(manager, init, p, p));
    }
    atomic_store(&p->entered, true);
    p->result = keel_reactor_wait_fd(r, p->fd[0], KEEL_REACTOR_READ, NULL, 0);
    if (!p->stop) send_byte(p->reply[1]);
    atomic_store(&p->done, true);
}

static void mailbox(void* arg) {
    probe_t* p = arg;
    CHECK(atomic_load(&p->done));
    CHECK(keel_reactor_sleep_ns(kova_tpc_local_reactor(), 1000000, NULL) == KEEL_IO_OK);
    atomic_store(&p->mailed, true);
}

static void launch_reader(void* arg) {
    CHECK(!keel_vthread_spawn_native(kova_tpc_local_manager(), reader, arg));
}

static void exercise(bool shared, bool stop) {
    probe_t p = {.shared = shared, .stop = stop};
    kova_tpc_group_t* g = kova_tpc_start(1, 4, false);
    CHECK(g && !pipe(p.fd) && !pipe(p.reply) && !pipe(p.cross[0]) && !pipe(p.cross[1]));
    CHECK(!kova_tpc_send(g, 0, launch_reader, NULL, &p));
    uint64_t end = keel_monotonic_now_ns() + LIMIT_NS;
    while (!atomic_load(&p.entered) || (!stop && atomic_load(&p.armed) != 2)) {
        CHECK(keel_monotonic_now_ns() < end);
        keel_wait_spin_yield();
    }
    if (stop) kova_tpc_shutdown(g);
    else send_byte(p.cross[0][1]);
    while (!atomic_load(&p.done) || (!stop && (!atomic_load(&p.mailed) || !atomic_load(&p.answered)))) {
        CHECK(keel_monotonic_now_ns() < end);
        keel_wait_spin_yield();
    }
    CHECK(kova_tpc_join(g) && p.result == (stop ? KEEL_IO_CANCELED : KEEL_IO_OK));
    kova_tpc_destroy(g);
    if (shared) CHECK(keel_reactor_close_fd(keel_default_reactor(), p.fd[0]) == KEEL_IO_OK);
    else close(p.fd[0]);
    close(p.fd[1]);
    for (int i = 0; i < 2; ++i) {
        close(p.reply[i]);
        close(p.cross[0][i]);
        close(p.cross[1][i]);
    }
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
