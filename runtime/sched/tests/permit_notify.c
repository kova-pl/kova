// No task may retain its LimitMgr slot after either terminal continuation.
#include "keel/runtime/rt_keel_abi.h"
#include <assert.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdlib.h>

typedef struct { _Atomic int ran, notified; } counters;

static void run(int64_t p) {
    counters *c = *(counters **)(uintptr_t)keel_vthread_spawn_permit_storage(p);
    assert(!atomic_load(&c->notified));
    assert(!atomic_fetch_add(&c->ran, 1));
    free((void *)(uintptr_t)p);
}
static void unexpected(int64_t p) { (void)p; abort(); }
static void done(int64_t context) {
    counters *c = (counters *)(uintptr_t)context;
    assert(atomic_load(&c->ran) == 1);
    assert(!atomic_fetch_add(&c->notified, 1));
}

static void test_notify(int workers) {
    counters c = {0};
    int64_t m = workers ? keel_vthread_isolated_create(workers, 1) : keel_vthread_local_create(1);
    int64_t ctx = (int64_t)(uintptr_t)&c;
    assert(m > 0);
    int64_t p = keel_vthread_spawn_prepare_notified(m, sizeof(counters *), 64, done, ctx);
    assert(p > 0);
    assert(keel_vthread_spawn_prepare_notified(m, 8, 8, done, ctx) == -1);
    keel_vthread_spawn_permit_abort(p);
    assert(!atomic_load(&c.notified));
    p = keel_vthread_spawn_prepare_notified(m, sizeof(counters *), 64, done, ctx);
    assert(p > 0 && !(keel_vthread_spawn_permit_storage(p) % 64));
    *(counters **)(uintptr_t)keel_vthread_spawn_permit_storage(p) = &c;
    keel_vthread_spawn_permit_commit(p, run, unexpected);
    assert(keel_vthread_join(m, 0));
    assert(atomic_load(&c.notified) == 1);
    keel_vthread_destroy(m);
}

int main(void) {
    test_notify(0);
    test_notify(2);
}
