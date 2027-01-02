#include "rt_sched_tpc.h"

#include <stdio.h>
#include <stdlib.h>

#define CHECK(c) do { if (!(c)) { fprintf(stderr, "%s:%d: %s\n", __FILE__, __LINE__, #c); abort(); } } while (0)

enum { WRITERS = 6, PER_WRITER = 1024 };

typedef struct {
    keel_sched_tpc_t* shard;
    atomic_bool start;
    atomic_bool stop;
    atomic_uint accepted;
    atomic_uint ran;
} tpc_ctx_t;

static void noop_msg(void* arg) {
    tpc_ctx_t* c = arg;
    atomic_fetch_add_explicit(&c->ran, 1u, memory_order_relaxed);
}

static void writer_fn(void* arg) {
    tpc_ctx_t* c = arg;
    while (!atomic_load_explicit(&c->start, memory_order_acquire)) keel_wait_spin_yield();
    for (unsigned i = 0; i < PER_WRITER; ++i) {
        if (atomic_load_explicit(&c->stop, memory_order_acquire)) break;
        if (kova_sched_shard_submit(c->shard, noop_msg, c)) {
            atomic_fetch_add_explicit(&c->accepted, 1u, memory_order_relaxed);
        } else {
            keel_wait_spin_yield();
        }
    }
}

int main(void) {
    for (unsigned round = 0; round < 16; ++round) {
        keel_local_sched_t* local = keel_local_sched_create(16);
        CHECK(local);
        keel_sched_tpc_t* shard = kova_sched_shard_create(local, round);
        CHECK(shard);

        tpc_ctx_t ctx = {.shard = shard};
        atomic_init(&ctx.start, false);
        atomic_init(&ctx.stop, false);
        atomic_init(&ctx.accepted, 0u);
        atomic_init(&ctx.ran, 0u);

        keel_os_thread_t writers[WRITERS];
        for (unsigned i = 0; i < WRITERS; ++i) {
            CHECK(keel_os_thread_start(&writers[i], writer_fn, &ctx));
        }
        atomic_store_explicit(&ctx.start, true, memory_order_release);

        /* Drive a bit, then force the error-exit path (local->draining = true
         * causes pump() -> -2 and kova_sched_shard_drive() -> -1). */
        uint64_t deadline = keel_monotonic_now_ns() + 1000000ULL;
        while (keel_monotonic_now_ns() < deadline) {
            (void)kova_sched_shard_drive(shard, keel_monotonic_now_ns() + 200000ULL);
        }
        local->draining = true;
        CHECK(kova_sched_shard_drive(shard, 0) == -1);
        local->draining = false;

        /* Close while writers are still actively submitting; must seal and drain
         * publishers before clearing/destroying the reactor. */
        kova_sched_shard_close(shard);
        CHECK(!kova_sched_shard_submit(shard, noop_msg, &ctx));
        atomic_store_explicit(&ctx.stop, true, memory_order_release);
        for (unsigned i = 0; i < WRITERS; ++i) keel_os_thread_join(writers[i]);

        CHECK(atomic_load_explicit(&ctx.ran, memory_order_acquire) ==
              atomic_load_explicit(&ctx.accepted, memory_order_acquire));
        kova_tpc_release_endpoint(shard);
        keel_local_sched_destroy(local);
    }
    return 0;
}
