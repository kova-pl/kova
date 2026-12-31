#include "rt_sched_internal.h"
#include "kova/runtime/rt_stackless.h"

#include <stdio.h>
#include <stdlib.h>

#define CHECK(c) do { if (!(c)) { fprintf(stderr, "%s:%d: %s\n", __FILE__, __LINE__, #c); abort(); } } while (0)

keel_sl_sched_t* kova_sl_attach(keel_ws_sched_t* pool, size_t max_tasks);

typedef struct {
    atomic_uint reclaimed;
    atomic_uint fired;
} tw_stats_t;

static void tw_fire(kova_tw_entry_t* e, void* arg) {
    (void)e;
    tw_stats_t* s = arg;
    atomic_fetch_add_explicit(&s->fired, 1u, memory_order_relaxed);
}

static void tw_reclaim(kova_tw_entry_t* e, void* arg) {
    (void)e;
    tw_stats_t* s = arg;
    atomic_fetch_add_explicit(&s->reclaimed, 1u, memory_order_release);
}

static void test_timer_wheel_remote_min_reset_race(void) {
    kova_timer_wheel_t tw = {0};
    uint64_t now = keel_monotonic_now_ns();
    CHECK(kova_timer_wheel_init(&tw, now));

    /* Initially empty: sentinel must be UINT64_MAX. */
    CHECK(kova_timer_wheel_next_deadline(&tw) == UINT64_MAX);

    tw_stats_t stats = {0};
    kova_tw_entry_t e = {
        .on_fire = tw_fire,
        .on_reclaim = tw_reclaim,
        .arg = &stats,
    };

    /* Exact Finding 6 interleaving: remote producer paused between
     * tw_atomic_store_min and remote_head CAS while owner drained remote_min_ns
     * back to UINT64_MAX; producer then linked entry into remote_head. */
    kova_timer_wheel_insert_remote(&tw, &e, now + 50000000ULL);
    atomic_store_explicit(&tw.remote_min_ns, UINT64_MAX, memory_order_seq_cst);
    CHECK(atomic_load_explicit(&tw.remote_head, memory_order_acquire) == &e);
    CHECK(kova_timer_wheel_next_deadline(&tw) == 0ULL);

    /* Draining must reclaim the queued entry cleanly. */
    CHECK(kova_timer_wheel_drain(&tw) == 1u);
    CHECK(atomic_load_explicit(&stats.reclaimed, memory_order_acquire) == 1u);
    CHECK(kova_timer_wheel_next_deadline(&tw) == UINT64_MAX);
    kova_timer_wheel_destroy(&tw);
}

/* Stress Finding 2: concurrent cancel racing wave-3 atomic timer sleep park. */
typedef struct {
    keel_coro_frame_hdr_t hdr;
    atomic_uint started;
    atomic_uint canceled;
    atomic_uint finished;
} sleeper_t;

static int32_t sleep_poll(keel_coro_frame_hdr_t* frame, keel_task_ctx_t* ctx) {
    sleeper_t* s = (sleeper_t*)frame;
    if (frame->state == 0) {
        frame->state = 1;
        atomic_store_explicit(&s->started, 1u, memory_order_release);
        ctx->park_kind = KEEL_SL_PARK_TIMER;
        ctx->park_deadline_ns = keel_monotonic_now_ns() + 100000000ULL; /* 100ms */
        return KEEL_POLL_PENDING;
    }
    atomic_store_explicit(&s->finished, 1u, memory_order_release);
    return KEEL_POLL_READY;
}

static int32_t sleep_cancel(keel_coro_frame_hdr_t* frame, keel_task_ctx_t* ctx) {
    (void)ctx;
    sleeper_t* s = (sleeper_t*)frame;
    atomic_store_explicit(&s->canceled, 1u, memory_order_release);
    atomic_store_explicit(&s->finished, 1u, memory_order_release);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* sleep_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    keel_coro_frame_link(ctx, arg, sleep_poll, sleep_cancel, "weakmem_sleep",
                         sizeof(keel_coro_frame_hdr_t), 0);
    return arg;
}

static void test_cancel_wait_mode_order(void) {
    for (unsigned round = 0; round < 32; ++round) {
        keel_ws_sched_t* pool = keel_ws_sched_create(2, 16);
        CHECK(pool);
        keel_sl_sched_t* sl = kova_sl_attach(pool, 16);
        CHECK(sl);
        sleeper_t sleepers[8];
        for (unsigned i = 0; i < 8; ++i) {
            sleepers[i] = (sleeper_t){0};
            CHECK(keel_sl_sched_spawn_frame(sl, sleep_init, &sleepers[i], NULL) == KEEL_SPAWN_OK);
        }
        uint64_t limit = keel_monotonic_now_ns() + 2000000000ULL;
        for (unsigned i = 0; i < 8; ++i) {
            while (!atomic_load_explicit(&sleepers[i].started, memory_order_acquire)) {
                CHECK(keel_monotonic_now_ns() < limit);
                keel_wait_spin_yield();
            }
        }
        /* Destroy cancels all sleeping tasks concurrently with worker parks. */
        keel_sl_sched_destroy(sl);
        for (unsigned i = 0; i < 8; ++i) {
            CHECK(atomic_load_explicit(&sleepers[i].finished, memory_order_acquire) == 1u);
        }
        keel_ws_sched_destroy(pool);
    }
}

int main(void) {
    test_timer_wheel_remote_min_reset_race();
    test_cancel_wait_mode_order();
    return 0;
}
