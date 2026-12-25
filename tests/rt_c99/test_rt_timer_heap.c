#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif

#include "kova/runtime/rt_io.h"

#include <stdatomic.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

#if defined(_WIN32)
#include <windows.h>
#else
#include <time.h>
#endif

enum {
    MIXED_LONG_COUNT = 10000,
    MIXED_SHORT_COUNT = 10000,
    MONOTONIC_COUNT = 16,
};

static void check(bool valid) {
    if (!valid) abort();
}

static uint64_t monotonic_now_ns(void) {
#if defined(_WIN32)
    return (uint64_t)GetTickCount64() * 1000000ULL;
#else
    struct timespec ts;
    check(clock_gettime(CLOCK_MONOTONIC, &ts) == 0);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
#endif
}

static void noop_timer_cb(void* ctx, keel_io_err_t status) {
    (void)ctx;
    (void)status;
}

typedef struct {
    _Atomic size_t fired_count;
    _Atomic size_t canceled_fired;
    atomic_flag lock;
    size_t order[MONOTONIC_COUNT];
    uint64_t fired_ns[MONOTONIC_COUNT];
    size_t seen[MONOTONIC_COUNT];
    size_t order_len;
} monotonic_ctx_t;

typedef struct {
    monotonic_ctx_t* shared;
    size_t rank;
    bool canceled;
} monotonic_slot_t;

static void monotonic_timer_cb(void* ctx, keel_io_err_t status) {
    monotonic_slot_t* slot = (monotonic_slot_t*)ctx;
    if (slot->canceled) {
        atomic_fetch_add_explicit(&slot->shared->canceled_fired, 1, memory_order_relaxed);
        return;
    }
    check(status == KEEL_IO_OK);
    while (atomic_flag_test_and_set_explicit(&slot->shared->lock, memory_order_acquire)) {}
    size_t idx = slot->shared->order_len;
    check(idx < MONOTONIC_COUNT);
    slot->shared->order[idx] = slot->rank;
    slot->shared->fired_ns[idx] = monotonic_now_ns();
    slot->shared->seen[slot->rank]++;
    slot->shared->order_len = idx + 1;
    atomic_flag_clear_explicit(&slot->shared->lock, memory_order_release);
    atomic_fetch_add_explicit(&slot->shared->fired_count, 1, memory_order_release);
}

typedef struct {
    _Atomic bool fired;
    _Atomic int32_t status;
} single_timer_ctx_t;

static void single_timer_cb(void* ctx, keel_io_err_t status) {
    single_timer_ctx_t* s = (single_timer_ctx_t*)ctx;
    atomic_store_explicit(&s->status, (int32_t)status, memory_order_relaxed);
    atomic_store_explicit(&s->fired, true, memory_order_release);
}

static void test_reactor_timer_heap_mixed_and_monotonic(void) {
    keel_reactor_t* reactor = keel_reactor_create();
    check(reactor != NULL);

    /* Phase A: 10,000 long (30s) timers + 10,000 scrambled short (10ms-100ms) timers
     * registered and canceled in non-trivial order (exercises root + non-root pairing heap removal). */
    keel_reactor_timer_t** long_timers = calloc(MIXED_LONG_COUNT, sizeof(*long_timers));
    keel_reactor_timer_t** short_timers = calloc(MIXED_SHORT_COUNT, sizeof(*short_timers));
    check(long_timers != NULL && short_timers != NULL);

    const uint64_t long_ns = UINT64_C(30) * 1000000000ULL;
    for (size_t i = 0; i < MIXED_LONG_COUNT; i++) {
        keel_io_err_t rc = keel_reactor_sleep_async(
            reactor, long_ns, NULL, noop_timer_cb, NULL, &long_timers[i]);
        check(rc == KEEL_IO_OK && long_timers[i] != NULL);
    }

    uint64_t rng = 0x9e3779b97f4a7c15ULL;
    for (size_t i = 0; i < MIXED_SHORT_COUNT; i++) {
        rng ^= rng >> 12;
        rng ^= rng << 25;
        rng ^= rng >> 27;
        uint64_t ms = 10 + ((rng * 2685821657736338717ULL) % 91);
        keel_io_err_t rc = keel_reactor_sleep_async(
            reactor, ms * 1000000ULL, NULL, noop_timer_cb, NULL, &short_timers[i]);
        check(rc == KEEL_IO_OK && short_timers[i] != NULL);
    }

    /* Cancel short timers in scrambled stride order so arbitrary interior/root nodes are unlinked. */
    for (size_t step = 0; step < MIXED_SHORT_COUNT; step++) {
        size_t idx = (step * 7919) % MIXED_SHORT_COUNT;
        keel_reactor_timer_release(short_timers[idx]);
        short_timers[idx] = NULL;
    }

    /* Phase B: Verify every non-canceled timer fires exactly once, zero canceled timers fire,
     * and completion timestamps are non-decreasing without assuming zero OS scheduling jitter
     * (multiple timers expiring in the same tick are pushed LIFO onto the reactor wake list). */
    monotonic_ctx_t mctx = {
        .fired_count = 0,
        .canceled_fired = 0,
        .lock = ATOMIC_FLAG_INIT,
        .order_len = 0,
    };

    monotonic_slot_t slots[MONOTONIC_COUNT];
    keel_reactor_timer_t* mtimers[MONOTONIC_COUNT];
    size_t expected_fired = 0;
    /* Insert in reverse order to force heap re-rooting on every insertion.
     * Give canceled odd timers a wide (5s+) deadline so CI stalls cannot expire them before cancel. */
    for (size_t k = MONOTONIC_COUNT; k > 0; k--) {
        size_t i = k - 1;
        slots[i].shared = &mctx;
        slots[i].rank = i;
        slots[i].canceled = (i % 2 == 1);
        uint64_t delay_ns = slots[i].canceled
            ? (UINT64_C(5000) * 1000000ULL + (uint64_t)i * 10ULL * 1000000ULL)
            : ((uint64_t)(i + 1) * 15ULL * 1000000ULL);
        keel_io_err_t rc = keel_reactor_sleep_async(
            reactor, delay_ns, NULL, monotonic_timer_cb, &slots[i], &mtimers[i]);
        check(rc == KEEL_IO_OK && mtimers[i] != NULL);
        if (!slots[i].canceled) expected_fired++;
    }
    /* Cancel odd-indexed timers immediately before they can expire. */
    for (size_t i = 1; i < MONOTONIC_COUNT; i += 2) {
        keel_reactor_timer_release(mtimers[i]);
        mtimers[i] = NULL;
    }

    uint64_t wait_limit = monotonic_now_ns() + UINT64_C(5) * 1000000000ULL;
    while (atomic_load_explicit(&mctx.fired_count, memory_order_acquire) < expected_fired) {
        check(monotonic_now_ns() < wait_limit);
        keel_reactor_sleep_ns(reactor, 5ULL * 1000000ULL, NULL);
    }
    size_t canceled_fired = atomic_load_explicit(&mctx.canceled_fired, memory_order_relaxed);
    check(canceled_fired == 0);
    check(mctx.order_len == expected_fired);
    for (size_t i = 0; i < MONOTONIC_COUNT; i++) {
        check(mctx.seen[i] == (slots[i].canceled ? 0U : 1U));
    }
    for (size_t i = 1; i < mctx.order_len; i++) {
        check(mctx.fired_ns[i - 1] <= mctx.fired_ns[i]);
    }
    for (size_t i = 0; i < MONOTONIC_COUNT; i += 2) {
        keel_io_err_t res = KEEL_IO_OTHER;
        check(keel_reactor_timer_poll(mtimers[i], &res) && res == KEEL_IO_OK);
        keel_reactor_timer_release(mtimers[i]);
    }

    /* Phase B2: Deterministic min-heap priority separation with wide (5s vs 20ms) margin.
     * Inserting the 20ms timer after the 5s timer must re-root the heap and wake promptly
     * while the 5s timer remains pending. */
    single_timer_ctx_t early_ctx = { .fired = false, .status = (int32_t)KEEL_IO_OTHER };
    keel_reactor_timer_t* late_timer = NULL;
    keel_reactor_timer_t* early_timer = NULL;
    check(keel_reactor_sleep_async(
        reactor, UINT64_C(5) * 1000000000ULL, NULL, noop_timer_cb, NULL, &late_timer) == KEEL_IO_OK);
    check(keel_reactor_sleep_async(
        reactor, 20ULL * 1000000ULL, NULL, single_timer_cb, &early_ctx, &early_timer) == KEEL_IO_OK);
    uint64_t early_limit = monotonic_now_ns() + UINT64_C(4) * 1000000000ULL;
    while (!atomic_load_explicit(&early_ctx.fired, memory_order_acquire)) {
        check(monotonic_now_ns() < early_limit);
        keel_reactor_sleep_ns(reactor, 5ULL * 1000000ULL, NULL);
    }
    int32_t early_status = atomic_load_explicit(&early_ctx.status, memory_order_relaxed);
    check(early_status == (int32_t)KEEL_IO_OK);
    keel_io_err_t late_res = KEEL_IO_OTHER;
    check(!keel_reactor_timer_poll(late_timer, &late_res));
    keel_reactor_timer_release(early_timer);
    keel_reactor_timer_release(late_timer);

    /* Phase C: Release all 10,000 long timers and destroy reactor cleanly. */
    for (size_t i = 0; i < MIXED_LONG_COUNT; i++) {
        keel_reactor_timer_release(long_timers[i]);
    }
    free(short_timers);
    free(long_timers);
    keel_reactor_destroy(reactor);
}

int main(void) {
    test_reactor_timer_heap_mixed_and_monotonic();
    return 0;
}
