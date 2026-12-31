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

static atomic_int inputs, results;
static void drop_input(void *arg) {
    CHECK(arg == &inputs && atomic_load(&resume));
    atomic_fetch_add(&inputs, 1);
}
static void drop_result(int64_t result) {
    CHECK(result == 42);
    atomic_fetch_add(&results, 1);
}

static void owned(bool cancel_running) {
    atomic_store(&started, 0);
    atomic_store(&resume, 0);
    atomic_store(&inputs, 0);
    atomic_store(&results, 0);
    kova_offload_limits_t limits = {1, 1, 1, 4096, UINT64_C(30000000000)};
    keel_offload_pool_t *pool = kova_offload_pool_create_with_limits(&limits);
    CHECK(pool);
    keel_cancel_state_t cancel;
    keel_cancel_init(&cancel, NULL, 0);
    kova_io_completion_t c, other;
    rt053_completion_init(&c, 1, 1, 1);
    rt053_completion_init(&other, 1, 2, 1);
    void *job, *extra;
    CHECK(kova_offload_submit_sized(pool, stalled, &inputs, NULL, true, UINT64_MAX, 0,
          drop_input, drop_result, &c, &job) == KEEL_IO_LIMIT_EXCEEDED && !job);
    CHECK(!kova_offload_submit_sized(pool, stalled, &inputs, &cancel, true, 3500, 0,
          drop_input, drop_result, &c, &job) && job);
    while (!atomic_load(&started)) {}
    int32_t status;
    int64_t result;
    if (cancel_running) {
        keel_cancel_trigger(&cancel);
        CHECK(kova_offload_poll_async(job, &status, &result) && status == KEEL_IO_CANCELED);
        kova_offload_release_async(job);
        CHECK(!atomic_load(&inputs) && !atomic_load(&results));
        CHECK(kova_offload_submit_sized(pool, unexpected, NULL, NULL, true, 1024, 0,
              NULL, NULL, &other, &extra) == KEEL_IO_LIMIT_EXCEEDED && !extra);
        atomic_store(&resume, 1);
    } else {
        atomic_store(&resume, 1);
        while (!kova_offload_poll_async(job, &status, &result)) {}
        CHECK(status == KEEL_IO_OK && result == 42);
        kova_offload_release_async(job);
    }
    keel_offload_pool_destroy(pool);
    CHECK(atomic_load(&inputs) == 1 && atomic_load(&results) == cancel_running);
    CHECK(atomic_load(&c.refs) == 1 && atomic_load(&other.refs) == 1);
    completion_release(&c);
    completion_release(&other);
}

typedef struct {
    keel_offload_pool_t *pool;
    kova_io_completion_t probe;
    atomic_int drops;
} retirement_t;

static void retire_input(void *arg) {
    retirement_t *r = arg;
    void *extra;
    // Reentrancy checks both gate release and the still-charged reservation.
    CHECK(kova_offload_submit_sized(r->pool, unexpected, NULL, NULL, true, 2000, 0,
          NULL, NULL, &r->probe, &extra) == KEEL_IO_LIMIT_EXCEEDED && !extra);
    CHECK(!atomic_fetch_add(&r->drops, 1));
}

static void queued_retirement(bool timeout) {
    atomic_store(&started, 0);
    atomic_store(&resume, 0);
    kova_offload_limits_t limits = {1, 1, 1, 4096, UINT64_C(30000000000)};
    retirement_t r = {.pool = kova_offload_pool_create_with_limits(&limits)};
    kova_io_completion_t c;
    rt053_completion_init(&c, 1, 1, 1);
    rt053_completion_init(&r.probe, 1, 2, 1);
    atomic_int running = 0;
    void *a, *job, *extra;
    CHECK(r.pool && !arm(r.pool, stalled, &running, &a));
    while (!atomic_load(&started)) {}
    uint64_t deadline = timeout ? keel_monotonic_now_ns() + 50000000 : 0;
    CHECK(!kova_offload_submit_sized(r.pool, unexpected, &r, NULL, true, 3000, deadline,
          retire_input, NULL, &c, &job));
    if (!timeout) CHECK(kova_offload_cancel_async(job));
    int32_t status;
    while (!kova_offload_poll_async(job, &status, NULL)) {}
    CHECK(status == (timeout ? KEEL_IO_WOULD_BLOCK : KEEL_IO_CANCELED));
    CHECK(atomic_load(&r.drops) == 1);
    CHECK(!kova_offload_submit_sized(r.pool, unexpected, NULL, NULL, true, 2000, 0,
          NULL, NULL, &r.probe, &extra));
    kova_offload_release_async(extra);
    kova_offload_release_async(job);
    atomic_store(&resume, 1);
    while (!atomic_load(&running)) {}
    kova_offload_release_async(a);
    keel_offload_pool_destroy(r.pool);
    CHECK(atomic_load(&r.drops) == 1 && !atomic_load(&executed));
    completion_release(&r.probe);
    completion_release(&c);
}

static atomic_int timer_blocked, release_timer;
static void block_timer(void *arg) {
    (void)arg;
    atomic_store(&timer_blocked, 1);
    while (!atomic_load(&release_timer)) {}
}

static void expired_promotion(void) {
    atomic_store(&started, 0);
    atomic_store(&resume, 0);
    kova_offload_limits_t limits = {1, 1, 4, 65536, UINT64_C(30000000000)};
    keel_offload_pool_t *pool = kova_offload_pool_create_with_limits(&limits);
    atomic_int running = 0, queued = 0, valid = 0;
    void *a, *b, *timer, *expired, *next, *extra;
    kova_io_completion_t c, d;
    rt053_completion_init(&c, 1, 1, 1);
    rt053_completion_init(&d, 1, 2, 1);
    CHECK(pool && !arm(pool, stalled, &running, &a));
    while (!atomic_load(&started)) {}
    CHECK(!arm(pool, unexpected, &queued, &b));
    CHECK(!kova_offload_submit_sized(pool, unexpected, &timer_blocked, NULL, true, 1,
          keel_monotonic_now_ns() + 50000000, block_timer, NULL, &c, &timer));
    while (!atomic_load(&timer_blocked)) {}
    uint64_t deadline = keel_monotonic_now_ns() + 50000000;
    CHECK(!kova_offload_submit_sized(pool, unexpected, NULL, NULL, true, 0, deadline,
          NULL, NULL, &d, &expired));
    CHECK(!arm(pool, unexpected, &valid, &next));
    while (keel_monotonic_now_ns() < deadline) {}
    CHECK(kova_offload_cancel_async(b));
    int32_t status;
    CHECK(kova_offload_poll_async(expired, &status, NULL) && status == KEEL_IO_WOULD_BLOCK);
    // The valid follower must already occupy the one queue slot.
    CHECK(kova_offload_arm_async(pool, (void *)(uintptr_t)unexpected, NULL, NULL, false,
          ready, &valid, &extra) == KEEL_IO_WOULD_BLOCK && !extra);
    CHECK(kova_offload_cancel_async(next));
    atomic_store(&release_timer, 1);
    kova_offload_release_async(timer);
    kova_offload_release_async(expired);
    kova_offload_release_async(next);
    kova_offload_release_async(b);
    atomic_store(&resume, 1);
    while (!atomic_load(&running)) {}
    kova_offload_release_async(a);
    keel_offload_pool_destroy(pool);
    CHECK(!atomic_load(&executed));
    completion_release(&c);
    completion_release(&d);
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
    expired_promotion();
    queued_retirement(false);
    queued_retirement(true);
    owned(true);
    owned(false);
    return 0;
}
