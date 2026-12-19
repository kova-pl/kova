// Scope permits must participate in both manager admission and scope retirement.
#include "keel/runtime/rt_keel_abi.h"
#include <assert.h>
#include <stdatomic.h>
#include <stdint.h>
#include <sched.h>
#include <pthread.h>
#include <stdlib.h>

typedef struct { _Atomic int ran, dropped; } counters;

static void take(int64_t permit, int ran) {
    counters *c = *(counters **)(uintptr_t)keel_vthread_spawn_permit_storage(permit);
    assert(!atomic_fetch_add(ran ? &c->ran : &c->dropped, 1));
    free((void *)(uintptr_t)permit);
}
static void run(int64_t p) { take(p, 1); }
static void drop(int64_t p) { take(p, 0); }

static void check_scope(int workers, int cancel) {
    int64_t mgr = workers ? keel_vthread_isolated_create(workers, 1) : keel_vthread_local_create(1);
    int64_t scope = keel_vthread_scope_create(mgr, 0);
    assert(scope);
    assert(keel_vthread_scope_spawn_prepare(scope, 8, 3) == -1);
    int64_t p = keel_vthread_scope_spawn_prepare(scope, 64, 64);
    assert(p > 0 && !(keel_vthread_spawn_permit_storage(p) % 64));
    assert(keel_vthread_scope_spawn_prepare(scope, 8, 8) == -1);
    assert(keel_vthread_spawn_prepare(mgr, 8, 8) == -1);
    assert(keel_vthread_active(mgr) == 1 && !keel_vthread_spawned(mgr));
    keel_vthread_spawn_permit_abort(p);
    assert(!keel_vthread_active(mgr));
    p = keel_vthread_scope_spawn_prepare(scope, sizeof(counters *), _Alignof(counters *));
    assert(p > 0);
    assert(!keel_vthread_scope_poll(scope));
    assert(keel_vthread_scope_spawn_prepare(scope, 8, 8) == -2);
    counters c = {0};
    if (cancel == 1) keel_vthread_scope_cancel(scope);
    keel_vthread_close(mgr);
    *(counters **)(uintptr_t)keel_vthread_spawn_permit_storage(p) = &c;
    keel_vthread_spawn_permit_commit(p, run, drop);
    if (cancel == 2) {
        assert(!workers);
        keel_vthread_scope_cancel(scope);
    }
    assert(keel_vthread_join(mgr, 0));
    assert(keel_vthread_scope_poll(scope));
    assert(keel_vthread_scope_join(scope) == (cancel ? -1 : 0));
    assert(c.ran == !cancel && c.dropped == !!cancel);
    keel_vthread_scope_destroy(scope);
    keel_vthread_destroy(mgr);
}

// The drop callback owns the environment until it returns. A concurrent
// scope poll may close admission but must not retire the scope under it.
typedef struct {
    int64_t scope;
    _Atomic int dropping, release, exited;
} held_drop;

static void unexpected(int64_t ignored) { (void)ignored; abort(); }

static void pause_drop(int64_t permit) {
    held_drop *row = *(held_drop **)(uintptr_t)keel_vthread_spawn_permit_storage(permit);
    assert(!atomic_exchange(&row->dropping, 1));
    free((void *)(uintptr_t)permit);
    while (!atomic_load(&row->release)) sched_yield();
    atomic_store(&row->exited, 1);
}

static void *release_after_poll(void *opaque) {
    held_drop *row = opaque;
    while (!atomic_load(&row->dropping)) sched_yield();
    assert(!keel_vthread_scope_poll(row->scope));
    assert(!atomic_load(&row->exited));
    atomic_store(&row->release, 1);
    return NULL;
}

static void drain_drop(void) {
    int64_t mgr = keel_vthread_isolated_create(2, 1);
    held_drop row = { .scope = keel_vthread_scope_create(mgr, 0) };
    int64_t p = keel_vthread_scope_try_reserve(row.scope, sizeof(held_drop *), _Alignof(held_drop *));
    assert(p > 0);
    *(held_drop **)(uintptr_t)keel_vthread_spawn_permit_storage(p) = &row;
    keel_vthread_scope_cancel(row.scope);
    pthread_t observer;
    assert(!pthread_create(&observer, NULL, release_after_poll, &row));
    keel_vthread_spawn_permit_commit(p, unexpected, pause_drop);
    assert(keel_vthread_scope_join(row.scope) == -1);
    assert(atomic_load(&row.exited));
    assert(!pthread_join(observer, NULL));
    keel_vthread_scope_destroy(row.scope);
    keel_vthread_destroy(mgr);
}

int main(void) {
    for (int i = 0; i < 8; ++i) {
        drain_drop();
        check_scope(0, 0);
        check_scope(0, 1);
        check_scope(0, 2);
        check_scope(2, 0);
        check_scope(2, 1);
    }
    int64_t mgr = keel_vthread_local_create(1);
    int64_t scope = keel_vthread_scope_create(mgr, 0);
    int64_t p = keel_vthread_scope_try_reserve(scope, 8, 8);
    assert(p > 0);
    assert(!keel_vthread_scope_poll(scope));
    assert(keel_vthread_scope_join(scope) == -3);
    keel_vthread_spawn_permit_abort(p);
    assert(keel_vthread_scope_join(scope) == 0);
    keel_vthread_scope_destroy(scope);
    scope = keel_vthread_scope_create(mgr, 0);
    p = keel_vthread_scope_try_reserve(scope, 8, 8);
    assert(p > 0);
    assert(keel_vthread_scope_join(scope) == -3);
    counters c = {0};
    *(counters **)(uintptr_t)keel_vthread_spawn_permit_storage(p) = &c;
    keel_vthread_scope_cancel(scope);
    keel_vthread_spawn_permit_commit(p, run, drop);
    assert(keel_vthread_join(mgr, 0));
    assert(keel_vthread_scope_join(scope) == -1);
    assert(!c.ran && c.dropped == 1);
    keel_vthread_scope_destroy(scope);
    scope = keel_vthread_scope_create(mgr, 0);
    keel_vthread_scope_cancel(scope);
    assert(keel_vthread_scope_spawn_prepare(scope, 8, 8) == -4);
    keel_vthread_scope_destroy(scope);
    scope = keel_vthread_scope_create(mgr, 1);
    assert(keel_vthread_scope_spawn_prepare(scope, 8, 8) == -3);
    keel_vthread_scope_destroy(scope);
    keel_vthread_destroy(mgr);
}
