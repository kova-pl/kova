// Link with keel_rt and kova_rt_core. Exercise the real scheduler, including
// reservations that race with closure of admission and final retirement.
#include "kova/runtime/rt_keel_abi.h"
#include <assert.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdlib.h>
#include <sched.h>

typedef struct {
    int64_t manager;
    int64_t permit;
    _Atomic int start, done, ran, dropped;
    int abort, accepted;
} transfer;

static void take(int64_t permit, int run) {
    transfer *row = *(transfer **)(uintptr_t)keel_vthread_spawn_permit_storage(permit);
    assert(atomic_fetch_add(run ? &row->ran : &row->dropped, 1) == 0);
    free((void *)(uintptr_t)permit);
}
static void run_body(int64_t permit) { take(permit, 1); }
static void cancel_body(int64_t permit) { take(permit, 0); }

static void *submit(void *arg) {
    transfer *row = arg;
    while (!atomic_load(&row->start)) sched_yield();
    int64_t permit = row->permit;
    if (!permit) permit = keel_vthread_spawn_prepare(row->manager, sizeof(row), _Alignof(transfer *));
    if (permit > 0) {
        row->accepted = 1;
        if (row->abort) {
            keel_vthread_spawn_permit_abort(permit);
        } else {
            *(transfer **)(uintptr_t)keel_vthread_spawn_permit_storage(permit) = row;
            keel_vthread_spawn_permit_commit(permit, run_body, cancel_body);
        }
    } else {
        assert(permit == -2);
    }
    atomic_store(&row->done, 1);
    return NULL;
}

static void race(int workers, int mode) {
    transfer row = { .manager = workers ? keel_vthread_isolated_create(workers, 1)
                                        : keel_vthread_local_create(1),
                     .abort = mode & 1 };
    assert(row.manager > 0);
    if (mode < 2) {
        row.permit = keel_vthread_spawn_prepare(row.manager, sizeof(transfer *), _Alignof(transfer *));
        assert(row.permit > 0);
        assert(keel_vthread_spawn_prepare(row.manager, 8, 8) == -1);
        assert(keel_vthread_active(row.manager) == 1);
        assert(keel_vthread_spawned(row.manager) == 0);
    }
    pthread_t producer;
    assert(!pthread_create(&producer, NULL, submit, &row));
    atomic_store(&row.start, 1);
    if (mode < 4) {
        keel_vthread_close(row.manager);
        assert(keel_vthread_spawn_prepare(row.manager, 8, 8) == -2);
    }
    // The registry must protect calls already in progress, and a committed
    // or abandoned permit must unblock the final drain without a second join.
    keel_vthread_destroy(row.manager);
    assert(!pthread_join(producer, NULL));
    assert(atomic_load(&row.done));
    if (row.permit) assert(row.accepted);
    assert(atomic_load(&row.ran) == (row.accepted && !row.abort));
    assert(!atomic_load(&row.dropped));
    int64_t other = keel_vthread_local_create(1);
    assert(other > 0 && other != row.manager);
    assert(keel_vthread_spawn_prepare(row.manager, 8, 8) == -2);
    keel_vthread_destroy(row.manager);
    keel_vthread_destroy(other);
}

// Reentrant join must not wait on the current worker. A rejected destroy
// leaves the manager live so its external owner can finish the drain.
static void reenter(void *arg) {
    transfer *row = arg;
    assert(!keel_vthread_join(row->manager, 0));
    keel_vthread_destroy(row->manager);
    atomic_fetch_add(&row->ran, 1);
}

static void *reenter_stackless(void *arg) {
    reenter(arg);
    return NULL;
}

static int64_t reenter_cpu(int64_t arg) {
    reenter((void *)(intptr_t)arg);
    return 0;
}

static void self_drain(void) {
    transfer row = { .manager = keel_vthread_isolated_create(1, 2) };
    assert(row.manager > 0);
    assert(!keel_vthread_spawn_native(row.manager, reenter, &row));
    assert(keel_vthread_join(row.manager, 0));
    assert(!keel_vthread_spawn_stackless(row.manager, reenter_stackless, &row));
    assert(keel_vthread_join(row.manager, 0));
    assert(!keel_vthread_offload_cpu(row.manager, reenter_cpu, (int64_t)(intptr_t)&row));
    assert(keel_vthread_join(row.manager, 0));
    assert(atomic_load(&row.ran) == 3);
    keel_vthread_destroy(row.manager);
}

static keel_coro_frame_hdr_t *unexpected_init(keel_task_ctx_t *ctx, void *arg, void *out) {
    abort();
}

static void combined_limit(void) {
    transfer row = { .manager = keel_vthread_local_create(1) };
    int64_t manager = row.manager;
    int64_t permit = keel_vthread_spawn_prepare(manager, 8, 8);
    assert(permit > 0);
    assert(keel_vthread_spawn_stackless_frame(manager, unexpected_init, NULL, NULL) == 1);
    assert(keel_vthread_spawn_stackless(manager, reenter_stackless, &row) == 1);
    keel_vthread_spawn_permit_abort(permit);

    assert(!keel_vthread_spawn_stackless(manager, reenter_stackless, &row));
    assert(keel_vthread_spawn_native(manager, reenter, &row) == 1);
    assert(keel_vthread_spawn_prepare(manager, 8, 8) == -1);
    assert(keel_vthread_join(manager, 0));
    assert(!keel_vthread_spawn_native(manager, reenter, &row));
    assert(keel_vthread_spawn_stackless_frame(manager, unexpected_init, NULL, NULL) == 1);
    assert(keel_vthread_join(manager, 0));
    assert(atomic_load(&row.ran) == 2);
    keel_vthread_destroy(manager);
}

int main(void) {
    combined_limit();
    self_drain();
    for (int i = 0; i < 12; i++) {
        for (int mode = 0; mode < 6; mode++) {
            race(0, mode);
            race(1, mode);
            race(2, mode);
        }
    }
}
