#include "rt053_fixture.h"
#include "kova/runtime/rt_io.h"
#include "kova/runtime/rt_internal.h"
#include <stdio.h>
#include <stdlib.h>
#define CHECK(e) do { if (!(e)) { fprintf(stderr, "%d: %s\n", __LINE__, #e); abort(); } } while (0)

extern int32_t kova_offload_arm_async(void *, void *, void *, void *, bool,
                                      void (*)(void *, int32_t), void *, void **);
extern bool kova_offload_poll_async(void *, int32_t *, int64_t *);
extern void kova_offload_release_async(void *);
static atomic_int started, resume, executed;
static int64_t stalled(void *arg) {
    (void)arg;
    atomic_store(&started, 1);
    while (!atomic_load(&resume)) {}
    return 42;
}
static int64_t unexpected(void *arg) {
    (void)arg;
    atomic_fetch_add(&executed, 1);
    return -1;
}
static void ready(void *arg, int32_t status) {
    atomic_store((atomic_int *)arg, status + 1);
}
static int arm(void *pool, keel_blocking_fn_t fn, atomic_int *flag, void **job) {
    return kova_offload_arm_async(pool, (void *)(uintptr_t)fn, NULL, NULL, true, ready, flag, job);
}

int main(void) {
    kova_offload_limits_t limits = {0, 1, 1, 65536, 500000000};
    CHECK(!kova_offload_pool_create_with_limits(&limits));
    limits.max_running = 1;
    limits.max_admission_waiters = SIZE_MAX;
    CHECK(!kova_offload_pool_create_with_limits(&limits));
    limits.max_admission_waiters = 1;
    atomic_int running = 0, queued = 0, admission = 0;
    void *a, *b, *c, *extra;
    keel_offload_pool_t *pool = kova_offload_pool_create_with_limits(&limits);
    CHECK(pool && !arm(pool, stalled, &running, &a));
    while (!atomic_load(&started)) {}
    CHECK(!arm(pool, unexpected, &queued, &b));
    CHECK(!arm(pool, unexpected, &admission, &c));
    CHECK(arm(pool, unexpected, &admission, &extra) == KEEL_IO_WOULD_BLOCK && !extra);
    // Neither timer can depend on the worker completing its current job.
    while (!atomic_load(&admission) || !atomic_load(&queued)) {}
    CHECK(atomic_load(&admission) == KEEL_IO_WOULD_BLOCK + 1);
    CHECK(atomic_load(&queued) == KEEL_IO_WOULD_BLOCK + 1);
    CHECK(!atomic_load(&executed));
    kova_offload_release_async(b);
    kova_offload_release_async(c);
    atomic_store(&resume, 1);
    while (!atomic_load(&running)) {}
    int32_t status;
    int64_t value;
    CHECK(kova_offload_poll_async(a, &status, &value) && !status && value == 42);
    kova_offload_release_async(a);
    keel_offload_pool_destroy(pool);
    limits.max_pending_bytes = 1;
    pool = kova_offload_pool_create_with_limits(&limits);
    CHECK(pool && arm(pool, unexpected, &queued, &extra) == KEEL_IO_LIMIT_EXCEEDED && !extra);
    keel_offload_pool_destroy(pool);
    return 0;
}
