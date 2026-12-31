#include "rt_sched_internal.h"
#include "rt_stackless_internal.h"

#include <inttypes.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(__APPLE__)
#include <malloc/malloc.h>
#endif

extern void keel_rt_host_sleep_ms(int64_t ms);
extern void kova_sl_tw_stats_reset(void);
extern void kova_sl_tw_stats_read(uint64_t* armed, uint64_t* fired, uint64_t* canceled);
extern void kova_sl_tw_pool_stats_read(uint64_t* hits, uint64_t* slab_allocs,
                                       uint64_t* remote_frees, size_t* retained_bytes);
extern size_t kova_sl_tw_pool_live_count(void);

#define CHECK(cond)                                                                                \
    do {                                                                                           \
        if (!(cond)) {                                                                             \
            fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);                        \
            abort();                                                                               \
        }                                                                                          \
    } while (0)

typedef struct {
    _Atomic size_t fired;
    _Atomic size_t reclaimed;
    _Atomic size_t early;
    uint64_t tick_now;
} raw_tw_ctx_t;

static void raw_fire_cb(kova_tw_entry_t* e, void* arg) {
    raw_tw_ctx_t* c = (raw_tw_ctx_t*)arg;
    if (e->deadline_ns > c->tick_now) {
        atomic_fetch_add_explicit(&c->early, 1u, memory_order_relaxed);
    }
    atomic_fetch_add_explicit(&c->fired, 1u, memory_order_relaxed);
}

static void raw_reclaim_cb(kova_tw_entry_t* e, void* arg) {
    (void)e;
    raw_tw_ctx_t* c = (raw_tw_ctx_t*)arg;
    atomic_fetch_add_explicit(&c->reclaimed, 1u, memory_order_relaxed);
}

/* 1. Verify occupied[4] cyclic masked scan, WakeList[32] batching, and budgeted slices. */
static void test_bitmap_wrap_and_budgeted_tick(void) {
    kova_timer_wheel_t* tw = calloc(1, sizeof(*tw));
    CHECK(tw != NULL);
    /* Start near slot 250 so 1..20ms deadlines wrap cleanly across 255 -> 0. */
    uint64_t base = 250ULL * KOVA_TW_TICK_NS;
    CHECK(kova_timer_wheel_init(tw, base));

    enum { N = 400 };
    kova_tw_entry_t* entries = calloc(N, sizeof(*entries));
    CHECK(entries != NULL);
    raw_tw_ctx_t ctx = {.tick_now = base + 300ULL * KOVA_TW_TICK_NS};

    for (size_t i = 0; i < N; ++i) {
        entries[i].on_fire = raw_fire_cb;
        entries[i].on_reclaim = raw_reclaim_cb;
        entries[i].arg = &ctx;
        uint64_t dl;
        if (i < 250) {
            /* Burst on wrapped slot 2 (12ms ahead across 255 -> 0). */
            dl = base + 12ULL * KOVA_TW_TICK_NS;
        } else if (i < 350) {
            /* Sparse slots spanning wrap boundary. */
            dl = base + (uint64_t)((i - 250) % 20 + 1) * KOVA_TW_TICK_NS;
        } else {
            /* Overflow deadlines beyond 256ms horizon. */
            dl = base + 280ULL * KOVA_TW_TICK_NS + (uint64_t)(i - 350) * 100000ULL;
        }
        kova_timer_wheel_insert_owner(tw, &entries[i], dl, base);
    }

    /* Cancel every 5th entry before ticking to test mixed reclaim/due WakeList[32]. */
    size_t canceled = 0;
    for (size_t i = 0; i < N; i += 5) {
        if (kova_timer_wheel_cancel(&entries[i])) ++canceled;
    }
    size_t expect_fire = N - canceled;

    /* Drain with max_batches = 2 (64 entries per slice). */
    size_t total_fired = 0;
    size_t slices = 0;
    bool more_due = false;
    do {
        total_fired += kova_timer_wheel_tick_budgeted(tw, ctx.tick_now, 2u, &more_due);
        ++slices;
        if (more_due) {
            CHECK(kova_timer_wheel_next_deadline(tw) == 0ULL);
        }
        CHECK(slices < 64u);
    } while (more_due);

    CHECK(slices >= 3u);
    CHECK(total_fired == expect_fire);
    CHECK(atomic_load_explicit(&ctx.fired, memory_order_acquire) == expect_fire);
    CHECK(atomic_load_explicit(&ctx.reclaimed, memory_order_acquire) == N);
    CHECK(atomic_load_explicit(&ctx.early, memory_order_acquire) == 0u);
    CHECK(tw->count == 0u && tw->overflow_count == 0u);
    CHECK(tw->occupied[0] == 0ULL && tw->occupied[1] == 0ULL &&
          tw->occupied[2] == 0ULL && tw->occupied[3] == 0ULL);
    CHECK(kova_timer_wheel_next_deadline(tw) == UINT64_MAX);

    kova_timer_wheel_destroy(tw);
    free(entries);
    free(tw);
    printf("  [OK] bitmap_wrap_and_budgeted_tick (slices=%zu fired=%zu canceled=%zu)\n",
           slices, total_fired, canceled);
}

/* 2. Zero-S_GATE atomic timer sleep burst + repeat sleeps + no early expiry. */
typedef struct {
    keel_coro_frame_hdr_t hdr;
    int64_t dur_ns;
    int repeats;
    uint64_t deadline_ns;
    int32_t out;
    uint8_t step;
    _Atomic size_t* done;
    _Atomic size_t* early;
} sleep_probe_t;

static int32_t sleep_probe_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sleep_probe_t* t = (sleep_probe_t*)h;
    for (;;) {
        if (t->step == 1) {
            uint64_t now = keel_monotonic_now_ns();
            if (t->out == 0 && now < t->deadline_ns) {
                atomic_fetch_add_explicit(t->early, 1u, memory_order_relaxed);
            }
            t->step = 0;
            --t->repeats;
            if (t->repeats <= 0) break;
        }
        t->step = 1;
        t->deadline_ns = keel_monotonic_now_ns() + (uint64_t)t->dur_ns;
        keel_coro_frame_hdr_t* c = keel_sl_sleep_init(ctx, t->dur_ns, &t->out);
        if (c) return KEEL_POLL_TAILCALL;
    }
    atomic_fetch_add_explicit(t->done, 1u, memory_order_release);
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t noop_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)h; (void)ctx;
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* sleep_probe_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    sleep_probe_t* t = (sleep_probe_t*)arg;
    t->step = 0;
    keel_coro_frame_link(ctx, &t->hdr, sleep_probe_resume, noop_destroy,
                         "w3_sleep", sizeof(t->hdr), 0);
    return &t->hdr;
}

static void test_atomic_timer_zero_sgate_burst(void) {
    const size_t worker_counts[] = {1, 2, 4, 8};
    for (size_t wi = 0; wi < sizeof(worker_counts) / sizeof(worker_counts[0]); ++wi) {
        size_t workers = worker_counts[wi];
        enum { N = 1024 };
        sleep_probe_t* tasks = calloc(N, sizeof(*tasks));
        CHECK(tasks != NULL);
        _Atomic size_t done = 0;
        _Atomic size_t early = 0;

        kova_sl_tw_stats_reset();
        kova_sl_wave2_stats_reset();
        kova_sl_wave2_stats_enable(true);

        keel_sl_sched_t* sched = keel_sl_sched_create(workers, N + 16);
        CHECK(sched != NULL);
        for (size_t i = 0; i < N; ++i) {
            tasks[i] = (sleep_probe_t){
                .dur_ns = 1000000LL, /* 1 ms */
                .repeats = 3,        /* test clean atomic arm -> fire -> re-arm lifecycle */
                .done = &done,
                .early = &early,
            };
            CHECK(keel_sl_sched_spawn_frame(sched, sleep_probe_init, &tasks[i], NULL) == 0);
        }
        CHECK(keel_sl_sched_wait_idle(sched, keel_monotonic_now_ns() + 15000000000ULL) == 1);
        CHECK(atomic_load_explicit(&done, memory_order_acquire) == N);
        CHECK(atomic_load_explicit(&early, memory_order_acquire) == 0u);

        kova_sl_wave2_stats_t ws;
        kova_sl_wave2_stats_read(&ws);
        kova_sl_wave2_stats_enable(false);
        uint64_t armed = 0, fired = 0, canceled = 0;
        kova_sl_tw_stats_read(&armed, &fired, &canceled);
        keel_sl_sched_destroy(sched);
        free(tasks);

        CHECK(armed == N * 3u && fired == N * 3u && canceled == 0u);
        CHECK(ws.sched_gate_park == 0u);
        CHECK(ws.sched_gate_wake == 0u);
        CHECK(ws.sched_gate_resume_drain == 0u);
    }
    printf("  [OK] atomic_timer_zero_sgate_burst (W=1,2,4,8 repeats=3, 0 S_GATE)\n");
}

/* 3. Shutdown + concurrent cancellation during long atomic timer sleeps. */
static void test_atomic_timer_cancel_and_shutdown(void) {
    size_t live_before = kova_sl_tw_pool_live_count();
    for (int round = 0; round < 8; ++round) {
        enum { N = 256 };
        sleep_probe_t* tasks = calloc(N, sizeof(*tasks));
        CHECK(tasks != NULL);
        _Atomic size_t done = 0;
        _Atomic size_t early = 0;
        keel_sl_sched_t* sched = keel_sl_sched_create(4, N + 16);
        CHECK(sched != NULL);
        for (size_t i = 0; i < N; ++i) {
            tasks[i] = (sleep_probe_t){
                .dur_ns = (i % 2 == 0) ? 200000000LL : 2000000LL, /* mix 200ms and 2ms */
                .repeats = 1,
                .done = &done,
                .early = &early,
            };
            CHECK(keel_sl_sched_spawn_frame(sched, sleep_probe_init, &tasks[i], NULL) == 0);
        }
        keel_rt_host_sleep_ms(2);
        /* Destroy while some timers are actively firing and others are still armed! */
        keel_sl_sched_destroy(sched);
        CHECK(atomic_load_explicit(&early, memory_order_acquire) == 0u);
        free(tasks);
    }
    CHECK(kova_sl_tw_pool_live_count() == live_before);
    uint64_t hits = 0, slabs = 0, remote = 0;
    size_t retained = 999;
    kova_sl_tw_pool_stats_read(&hits, &slabs, &remote, &retained);
    CHECK(retained == 0u);
    printf("  [OK] atomic_timer_cancel_and_shutdown (8 rounds, live=%zu retained=%zu)\n",
           kova_sl_tw_pool_live_count(), retained);
}

/* 4. Exact 1024B task base allocation & Darwin malloc_size check. */
static void test_task_allocation_1024b(void) {
    kova_sl_slab_stats_t ss;
    kova_sl_slab_stats_read(&ss);
    CHECK(ss.task_alloc_bytes == 1024u);
    CHECK(ss.sizeof_task_platform == 768u);
#if defined(__APPLE__)
    void* p = NULL;
    CHECK(posix_memalign(&p, 64, ss.task_alloc_bytes) == 0 && p != NULL);
    size_t actual = malloc_size(p);
    free(p);
    CHECK(actual == 1024u);
    printf("  [OK] task_allocation_1024b (req=%zuB plat=%zuB darwin_malloc_size=%zuB)\n",
           ss.task_alloc_bytes, ss.sizeof_task_platform, actual);
#else
    printf("  [OK] task_allocation_1024b (req=%zuB plat=%zuB)\n",
           ss.task_alloc_bytes, ss.sizeof_task_platform);
#endif
}

int main(void) {
    printf("test_vt_timer_batch:\n");
    test_task_allocation_1024b();
    test_bitmap_wrap_and_budgeted_tick();
    test_atomic_timer_zero_sgate_burst();
    test_atomic_timer_cancel_and_shutdown();
    printf("ALL test_vt_timer_batch PASS\n");
    return 0;
}
