#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif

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
    IO_STATUS_OK = 0,
    IO_STATUS_OTHER = 10,
};

typedef void (*timer_cb_t)(void* ctx, int32_t status);

extern uintptr_t kova_fn_rt_sync_io_reactor__reactor_create(void);
extern void kova_fn_rt_sync_io_reactor__reactor_destroy(uintptr_t reactor);
extern int32_t kova_fn_rt_sync_io_reactor__reactor_sleep(uintptr_t reactor, uint64_t ns, uintptr_t cancel);
extern int32_t kova_fn_rt_sync_io_reactor__reactor_sleep_async(
    uintptr_t reactor, uint64_t ns, uintptr_t cancel, uintptr_t cb, uintptr_t ctx, uintptr_t out);
extern bool kova_fn_rt_sync_io_reactor__reactor_timer_poll(uintptr_t timer, uintptr_t result);
extern void kova_fn_rt_sync_io_reactor__reactor_timer_release(uintptr_t timer);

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

static void noop_timer_cb(void* ctx, int32_t status) {
    (void)ctx;
    (void)status;
}

typedef struct {
    _Atomic size_t fired_count;
    _Atomic size_t canceled_fired;
    atomic_flag lock;
    size_t order[MONOTONIC_COUNT];
    size_t order_len;
} monotonic_ctx_t;

typedef struct {
    monotonic_ctx_t* shared;
    size_t rank;
    bool canceled;
} monotonic_slot_t;

static void monotonic_timer_cb(void* ctx, int32_t status) {
    monotonic_slot_t* slot = (monotonic_slot_t*)ctx;
    if (slot->canceled) {
        atomic_fetch_add_explicit(&slot->shared->canceled_fired, 1, memory_order_relaxed);
        return;
    }
    check(status == IO_STATUS_OK);
    while (atomic_flag_test_and_set_explicit(&slot->shared->lock, memory_order_acquire)) {}
    slot->shared->order[slot->shared->order_len++] = slot->rank;
    atomic_flag_clear_explicit(&slot->shared->lock, memory_order_release);
    atomic_fetch_add_explicit(&slot->shared->fired_count, 1, memory_order_release);
}

static void test_reactor_timer_heap_mixed_and_monotonic(void) {
    uintptr_t reactor = kova_fn_rt_sync_io_reactor__reactor_create();
    check(reactor != 0);

    /* Phase A: 10,000 long (30s) timers + 10,000 scrambled short (10ms-100ms) timers
     * registered and canceled in non-trivial order (exercises root + non-root pairing heap removal). */
    uintptr_t* long_timers = calloc(MIXED_LONG_COUNT, sizeof(*long_timers));
    uintptr_t* short_timers = calloc(MIXED_SHORT_COUNT, sizeof(*short_timers));
    check(long_timers != NULL && short_timers != NULL);

    const uint64_t long_ns = UINT64_C(30) * 1000000000ULL;
    const uintptr_t noop_cb = (uintptr_t)(timer_cb_t)noop_timer_cb;
    for (size_t i = 0; i < MIXED_LONG_COUNT; i++) {
        int32_t rc = kova_fn_rt_sync_io_reactor__reactor_sleep_async(
            reactor, long_ns, 0, noop_cb, 0, (uintptr_t)&long_timers[i]);
        check(rc == IO_STATUS_OK && long_timers[i] != 0);
    }

    uint64_t rng = 0x9e3779b97f4a7c15ULL;
    for (size_t i = 0; i < MIXED_SHORT_COUNT; i++) {
        rng ^= rng >> 12;
        rng ^= rng << 25;
        rng ^= rng >> 27;
        uint64_t ms = 10 + ((rng * 2685821657736338717ULL) % 91);
        int32_t rc = kova_fn_rt_sync_io_reactor__reactor_sleep_async(
            reactor, ms * 1000000ULL, 0, noop_cb, 0, (uintptr_t)&short_timers[i]);
        check(rc == IO_STATUS_OK && short_timers[i] != 0);
    }

    /* Cancel short timers in scrambled stride order so arbitrary interior/root nodes are unlinked. */
    for (size_t step = 0; step < MIXED_SHORT_COUNT; step++) {
        size_t idx = (step * 7919) % MIXED_SHORT_COUNT;
        kova_fn_rt_sync_io_reactor__reactor_timer_release(short_timers[idx]);
        short_timers[idx] = 0;
    }

    /* Phase B: Verify strictly monotonic expiration order and zero UAF on canceled timers
     * while 10,000 long timers remain resident in the same heap. */
    monotonic_ctx_t mctx = {
        .fired_count = 0,
        .canceled_fired = 0,
        .lock = ATOMIC_FLAG_INIT,
        .order_len = 0,
    };

    monotonic_slot_t slots[MONOTONIC_COUNT];
    uintptr_t mtimers[MONOTONIC_COUNT];
    size_t expected_fired = 0;
    const uintptr_t mono_cb = (uintptr_t)(timer_cb_t)monotonic_timer_cb;
    /* Insert in reverse order to force heap re-rooting on every insertion. */
    for (size_t k = MONOTONIC_COUNT; k > 0; k--) {
        size_t i = k - 1;
        slots[i].shared = &mctx;
        slots[i].rank = i;
        slots[i].canceled = (i % 2 == 1);
        uint64_t delay_ns = (uint64_t)(i + 1) * 15ULL * 1000000ULL;
        int32_t rc = kova_fn_rt_sync_io_reactor__reactor_sleep_async(
            reactor, delay_ns, 0, mono_cb, (uintptr_t)&slots[i], (uintptr_t)&mtimers[i]);
        check(rc == IO_STATUS_OK && mtimers[i] != 0);
        if (!slots[i].canceled) expected_fired++;
    }
    /* Cancel odd-indexed timers immediately before they can expire. */
    for (size_t i = 1; i < MONOTONIC_COUNT; i += 2) {
        kova_fn_rt_sync_io_reactor__reactor_timer_release(mtimers[i]);
        mtimers[i] = 0;
    }

    uint64_t wait_limit = monotonic_now_ns() + UINT64_C(5) * 1000000000ULL;
    while (atomic_load_explicit(&mctx.fired_count, memory_order_acquire) < expected_fired) {
        check(monotonic_now_ns() < wait_limit);
        kova_fn_rt_sync_io_reactor__reactor_sleep(reactor, 5ULL * 1000000ULL, 0);
    }
    check(atomic_load_explicit(&mctx.canceled_fired, memory_order_relaxed) == 0);
    check(mctx.order_len == expected_fired);
    for (size_t i = 1; i < mctx.order_len; i++) {
        check(mctx.order[i - 1] < mctx.order[i]);
    }
    for (size_t i = 0; i < MONOTONIC_COUNT; i += 2) {
        int32_t res = IO_STATUS_OTHER;
        check(kova_fn_rt_sync_io_reactor__reactor_timer_poll(mtimers[i], (uintptr_t)&res) &&
              res == IO_STATUS_OK);
        kova_fn_rt_sync_io_reactor__reactor_timer_release(mtimers[i]);
    }

    /* Phase C: Release all 10,000 long timers and destroy reactor cleanly. */
    for (size_t i = 0; i < MIXED_LONG_COUNT; i++) {
        kova_fn_rt_sync_io_reactor__reactor_timer_release(long_timers[i]);
    }
    free(short_timers);
    free(long_timers);
    kova_fn_rt_sync_io_reactor__reactor_destroy(reactor);
}

int main(void) {
    test_reactor_timer_heap_mixed_and_monotonic();
    return 0;
}
