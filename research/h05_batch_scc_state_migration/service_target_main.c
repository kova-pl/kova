#define _GNU_SOURCE
#include "keel_hotpatch_rt_v2.h"

#include <inttypes.h>
#include <poll.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

/*
 * Combined Backend In-Flight Request Pool + Stateful Service/UI Target Harness.
 * Runs 4 concurrent pthread workers continuously dispatching through `active_snap`
 * while UDS batch updates modify function signatures, mutual recursion SCCs, and
 * StateRoot struct layouts without dropping a single request.
 */

typedef int64_t (*entry_dispatch_fn_t)(const uintptr_t *slots, void *state_ptr, int64_t req_arg);

typedef struct state_v1 {
    int64_t req_count;
    int64_t checksum;
} state_v1_t;

typedef struct state_v2 {
    int64_t tenant_id;
    int64_t checksum;
    int64_t req_count;
    int64_t flags;
} state_v2_t;

static int64_t boot_helper_v0(int64_t x) {
    return x + 1000;
}

static int64_t boot_handler_v0(const uintptr_t *slots, void *state_ptr, int64_t req_arg) {
    int64_t (*helper)(int64_t) = (int64_t (*)(int64_t))slots[1];
    int64_t v = helper(req_arg);
    /* Version 0 contract: helper returns req_arg + 1000; anything else is a TORN EPOCH! */
    if (v != req_arg + 1000) return -999999;
    state_v1_t *s = (state_v1_t *)state_ptr;
    __atomic_fetch_add(&s->req_count, 1, __ATOMIC_RELAXED);
    return v;
}

int64_t keel_rt_backend_mix(int64_t a, int64_t b) {
    return a * 5 + b;
}

typedef struct worker_pool {
    keel_hp2_ctx_t *ctx;
    _Atomic(int) running;
    _Atomic(uint64_t) total_reqs;
    _Atomic(uint64_t) torn_errors;
    pthread_t threads[4];
} worker_pool_t;

static void *worker_loop(void *arg) {
    worker_pool_t *wp = (worker_pool_t *)arg;
    int64_t seq = 1;
    while (atomic_load_explicit(&wp->running, memory_order_acquire)) {
        keel_epoch_snap_t *snap = keel_hp2_acquire_epoch(wp->ctx);
        entry_dispatch_fn_t fn = (entry_dispatch_fn_t)snap->fn_slots[0];
        int64_t res = fn(snap->fn_slots, snap->state_ptr, (seq++ & 63) + 1);
        if (res == -999999) {
            atomic_fetch_add_explicit(&wp->torn_errors, 1, memory_order_relaxed);
        }
        atomic_fetch_add_explicit(&wp->total_reqs, 1, memory_order_relaxed);
        keel_hp2_release_epoch(wp->ctx, snap);
    }
    return NULL;
}

int main(int argc, char **argv) {
    if (argc < 2) return 2;
    const char *uds_path = argv[1];
    state_v1_t init_s = {10, 4242};

    keel_hp2_ctx_t ctx;
    if (keel_hp2_init(&ctx, uds_path, &init_s, sizeof(init_s)) != 0) return 1;
    keel_hp2_register_export(&ctx, "keel_rt_backend_mix", (uintptr_t)&keel_rt_backend_mix);

    keel_epoch_snap_t *boot = atomic_load_explicit(&ctx.active_snap, memory_order_acquire);
    boot->fn_slots[0] = (uintptr_t)&boot_handler_v0;
    boot->fn_slots[1] = (uintptr_t)&boot_helper_v0;

    worker_pool_t pool;
    memset(&pool, 0, sizeof(pool));
    pool.ctx = &ctx;

    printf("READY pid=%d\n", (int)getpid());
    fflush(stdout);

    char cmd[256];
    for (;;) {
        struct pollfd pfds[3];
        nfds_t n = 0;
        pfds[n++] = (struct pollfd){STDIN_FILENO, POLLIN, 0};
        pfds[n++] = (struct pollfd){ctx.listen_fd, POLLIN, 0};
        if (ctx.client_fd >= 0) pfds[n++] = (struct pollfd){ctx.client_fd, POLLIN, 0};
        if (poll(pfds, n, -1) <= 0) continue;
        if ((pfds[1].revents & POLLIN) || (n == 3 && (pfds[2].revents & (POLLIN | POLLHUP | POLLERR)))) {
            keel_hp2_poll_once(&ctx, 0);
        }
        if (!(pfds[0].revents & (POLLIN | POLLHUP))) continue;
        if (!fgets(cmd, sizeof(cmd), stdin)) break;

        if (strncmp(cmd, "START_POOL", 10) == 0) {
            atomic_store_explicit(&pool.total_reqs, 0, memory_order_release);
            atomic_store_explicit(&pool.torn_errors, 0, memory_order_release);
            atomic_store_explicit(&pool.running, 1, memory_order_release);
            for (int i = 0; i < 4; ++i) pthread_create(&pool.threads[i], NULL, worker_loop, &pool);
            printf("POOL_STARTED\n");
            fflush(stdout);
        } else if (strncmp(cmd, "STOP_POOL", 9) == 0) {
            atomic_store_explicit(&pool.running, 0, memory_order_release);
            for (int i = 0; i < 4; ++i) pthread_join(pool.threads[i], NULL);
            printf("POOL_STOPPED reqs=%" PRIu64 " torn=%" PRIu64 " reclaimed=%u\n",
                   atomic_load(&pool.total_reqs), atomic_load(&pool.torn_errors), ctx.reclaimed_count);
            fflush(stdout);
        } else if (strncmp(cmd, "CALL ", 5) == 0) {
            int64_t arg = strtoll(cmd + 5, NULL, 10);
            keel_epoch_snap_t *s = keel_hp2_acquire_epoch(&ctx);
            entry_dispatch_fn_t fn = (entry_dispatch_fn_t)s->fn_slots[0];
            int64_t out = fn(s->fn_slots, s->state_ptr, arg);
            uint64_t ep = s->epoch;
            size_t st_sz = s->state_bytes;
            int64_t w0 = 0, w1 = 0, w2 = 0, w3 = 0;
            if (st_sz >= 16) {
                const int64_t *q = (const int64_t *)s->state_ptr;
                w0 = q[0]; w1 = q[1];
                if (st_sz >= 32) { w2 = q[2]; w3 = q[3]; }
            }
            keel_hp2_release_epoch(&ctx, s);
            printf("CALL_OK out=%" PRId64 " epoch=%" PRIu64 " state_bytes=%zu w0=%" PRId64
                   " w1=%" PRId64 " w2=%" PRId64 " w3=%" PRId64 " reclaimed=%u\n",
                   out, ep, st_sz, w0, w1, w2, w3, ctx.reclaimed_count);
            fflush(stdout);
        } else if (strncmp(cmd, "QUIT", 4) == 0) {
            if (atomic_load(&pool.running)) {
                atomic_store(&pool.running, 0);
                for (int i = 0; i < 4; ++i) pthread_join(pool.threads[i], NULL);
            }
            printf("BYE\n");
            fflush(stdout);
            break;
        }
    }
    keel_hp2_shutdown(&ctx, uds_path);
    return 0;
}
