#include "rt_sched_internal.h"
#include "rt_stackless_internal.h"

#include <inttypes.h>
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
extern bool kova_sl_task_tw_test_arm(void* sched, void* task, kova_timer_wheel_t* tw,
                                     uint64_t deadline_ns, bool atomic_mode);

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

/* P1 #6: Partial cyclic-mask advances (1, 5, 64, 130 ticks across word & wrap boundaries). */
static void test_bitmap_partial_cyclic_advances(void) {
    kova_timer_wheel_t* tw = calloc(1, sizeof(*tw));
    CHECK(tw != NULL);
    uint64_t base = 252ULL * KOVA_TW_TICK_NS; /* slot 252 -> wraps across 255 -> 0 */
    CHECK(kova_timer_wheel_init(tw, base));

    const uint64_t offsets_ms[] = {1, 4, 5, 6, 63, 64, 65, 130, 199, 200};
    enum { M = sizeof(offsets_ms) / sizeof(offsets_ms[0]) };
    kova_tw_entry_t entries[M];
    memset(entries, 0, sizeof(entries));
    raw_tw_ctx_t ctx = {0};
    for (size_t i = 0; i < M; ++i) {
        entries[i].on_fire = raw_fire_cb;
        entries[i].on_reclaim = raw_reclaim_cb;
        entries[i].arg = &ctx;
        kova_timer_wheel_insert_owner(tw, &entries[i], base + offsets_ms[i] * KOVA_TW_TICK_NS, base);
    }

    const struct { uint64_t delta_ms; size_t expect_total; } steps[] = {
        {1, 1},   /* +1   -> 253 (offset 1) */
        {5, 4},   /* +6   -> 258 (wrapped across 255->0, offsets 1,4,5,6) */
        {64, 7},  /* +70  -> 322 (crossed 64-bit word boundary, offsets 1,4,5,6,63,64,65) */
        {130, 10},/* +200 -> 452 (offsets 130,199,200) */
    };
    size_t prev_ms = 0;
    for (size_t s = 0; s < sizeof(steps) / sizeof(steps[0]); ++s) {
        prev_ms += (size_t)steps[s].delta_ms;
        ctx.tick_now = base + (uint64_t)prev_ms * KOVA_TW_TICK_NS;
        (void)kova_timer_wheel_tick(tw, ctx.tick_now);
        CHECK(atomic_load_explicit(&ctx.fired, memory_order_acquire) == steps[s].expect_total);
        CHECK(atomic_load_explicit(&ctx.early, memory_order_acquire) == 0u);
    }
    CHECK(atomic_load_explicit(&ctx.reclaimed, memory_order_acquire) == M);
    CHECK(tw->count == 0u && kova_timer_wheel_next_deadline(tw) == UINT64_MAX);
    kova_timer_wheel_destroy(tw);
    free(tw);
    printf("  [OK] bitmap_partial_cyclic_advances (steps=+1,+5,+64,+130 across wrap)\n");
}

/* P0 #3: 257 simultaneously due wheel timers whose callbacks only increment a
 * counter (zero runnable tasks!). Must NOT park forever with deadline==0. */
static void test_worker_257_due_timers_no_hang(void) {
    keel_ws_sched_t* pool = keel_ws_sched_create(1, 32);
    CHECK(pool != NULL);
    kova_timer_wheel_t* tw = kova_ws_worker_timer_wheel(pool, 0);
    CHECK(tw != NULL);

    enum { N = 257 };
    kova_tw_entry_t* entries = calloc(N, sizeof(*entries));
    CHECK(entries != NULL);
    raw_tw_ctx_t ctx = {.tick_now = UINT64_MAX};
    uint64_t dl = keel_monotonic_now_ns() + 2000000ULL; /* 2 ms */
    for (size_t i = 0; i < N; ++i) {
        entries[i].on_fire = raw_fire_cb;
        entries[i].on_reclaim = raw_reclaim_cb;
        entries[i].arg = &ctx;
        kova_ws_timer_wheel_schedule_remote(pool, 0, &entries[i], dl);
    }
    uint64_t until = keel_monotonic_now_ns() + 5000000000ULL;
    while (atomic_load_explicit(&ctx.reclaimed, memory_order_acquire) < N) {
        CHECK(keel_monotonic_now_ns() < until);
        keel_rt_host_sleep_ms(1);
    }
    CHECK(atomic_load_explicit(&ctx.fired, memory_order_acquire) == N);
    keel_ws_sched_destroy(pool);
    free(entries);
    printf("  [OK] worker_257_due_timers_no_hang (all 257 fired & reclaimed)\n");
}

/* P0 #4 + P1 #5: Direct keel_sl_park_commit(..., KEEL_SL_PARK_TIMER, ...) resets
 * ATOMIC mode cleanly at common dispatch boundary, and custom park_cancel_fn
 * forces legacy fallback without overwriting the caller's hook. */
static _Atomic int g_custom_cancel_calls;
static void custom_cancel_hook(void* arg) {
    (void)arg;
    atomic_fetch_add_explicit(&g_custom_cancel_calls, 1, memory_order_relaxed);
}

typedef struct {
    keel_coro_frame_hdr_t hdr;
    int step;
    bool with_custom_hook;
    _Atomic bool* done;
    bool saw_legacy_on_resume;
} direct_timer_t;

static int32_t direct_timer_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    direct_timer_t* t = (direct_timer_t*)h;
    void* task = ctx->sched_task_view;
    if (t->step == 0) {
        t->step = 1;
        uint64_t dl = keel_monotonic_now_ns() + 2000000ULL;
        return keel_sl_park_commit(ctx, KEEL_SL_PARK_TIMER, dl,
                                   t->with_custom_hook ? custom_cancel_hook : NULL,
                                   t->with_custom_hook ? t : NULL);
    }
    if (t->step == 1) {
        /* P0 #4: Common dispatch boundary MUST already have reset ATOMIC -> LEGACY! */
        t->saw_legacy_on_resume = (kova_sl_task_get_wait_mode(task) == KOVA_WAIT_MODE_LEGACY);
        if (t->with_custom_hook) {
            CHECK(ctx->park_cancel_fn == custom_cancel_hook);
            ctx->park_cancel_fn = NULL;
            ctx->park_cancel_arg = NULL;
        }
        t->step = 2;
        uint64_t dl2 = keel_monotonic_now_ns() + 2000000ULL;
        return keel_sl_park_commit(ctx, KEEL_SL_PARK_TIMER, dl2, NULL, NULL);
    }
    CHECK(kova_sl_task_get_wait_mode(task) == KOVA_WAIT_MODE_LEGACY);
    atomic_store_explicit(t->done, true, memory_order_release);
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* direct_timer_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    direct_timer_t* t = (direct_timer_t*)arg;
    t->step = 0;
    keel_coro_frame_link(ctx, &t->hdr, direct_timer_resume, noop_destroy,
                         "w3_direct_timer", sizeof(t->hdr), 0);
    return &t->hdr;
}

static void test_direct_timer_park_and_custom_cancel_hook(void) {
    atomic_store_explicit(&g_custom_cancel_calls, 0, memory_order_release);
    keel_sl_sched_t* sched = keel_sl_sched_create(2, 16);
    CHECK(sched != NULL);
    _Atomic bool d1 = false, d2 = false;
    direct_timer_t t1 = {.with_custom_hook = false, .done = &d1};
    direct_timer_t t2 = {.with_custom_hook = true, .done = &d2};
    CHECK(keel_sl_sched_spawn_frame(sched, direct_timer_init, &t1, NULL) == 0);
    CHECK(keel_sl_sched_spawn_frame(sched, direct_timer_init, &t2, NULL) == 0);
    CHECK(keel_sl_sched_wait_idle(sched, keel_monotonic_now_ns() + 5000000000ULL) == 1);
    CHECK(atomic_load_explicit(&d1, memory_order_acquire) && t1.saw_legacy_on_resume);
    CHECK(atomic_load_explicit(&d2, memory_order_acquire) && t2.saw_legacy_on_resume);
    keel_sl_sched_destroy(sched);
    printf("  [OK] direct_timer_park_and_custom_cancel_hook\n");
}

/* R2 P0: Deterministic concurrent race between legacy kova_sl_task_tw_detach_locked,
 * atomic kova_sl_task_tw_take_locked/finish_detach, and FIRING -> DONE transitions.
 * Uses Kova's cross-platform OS thread PAL (MSVC-safe, zero <pthread.h>). */
typedef struct {
    void* task;
    _Atomic int* go;
    _Atomic int* detached;
} tw_detach_race_arg_t;

static void tw_detach_race_worker(void* raw) {
    tw_detach_race_arg_t* a = (tw_detach_race_arg_t*)raw;
    while (atomic_load_explicit(a->go, memory_order_acquire) == 0) {
        keel_wait_spin_pause();
    }
    if (kova_sl_task_tw_detach_locked(a->task)) {
        atomic_fetch_add_explicit(a->detached, 1, memory_order_relaxed);
    }
}

typedef struct {
    void* task;
    _Atomic int* go;
    _Atomic int* took;
} tw_take_race_arg_t;

static void tw_take_race_worker(void* raw) {
    tw_take_race_arg_t* a = (tw_take_race_arg_t*)raw;
    while (atomic_load_explicit(a->go, memory_order_acquire) == 0) {
        keel_wait_spin_pause();
    }
    uintptr_t pending = kova_sl_task_tw_take_locked(a->task);
    if (pending) {
        kova_sl_task_tw_finish_detach(pending);
        atomic_fetch_add_explicit(a->took, 1, memory_order_relaxed);
    }
}

typedef struct {
    kova_timer_wheel_t* tw;
    uint64_t fire_now;
    _Atomic int* go;
} tw_fire_race_arg_t;

static void tw_fire_race_worker(void* raw) {
    tw_fire_race_arg_t* a = (tw_fire_race_arg_t*)raw;
    while (atomic_load_explicit(a->go, memory_order_acquire) == 0) {
        keel_wait_spin_pause();
    }
    (void)kova_timer_wheel_tick(a->tw, a->fire_now);
}

static void test_r2_detach_vs_take_vs_fire_race(void) {
    extern void* kova_sl_sched_raw_ptr(uintptr_t handle);

    /* Use a standalone timer wheel we tick explicitly (never ticked by pool worker). */
    kova_timer_wheel_t* tw = calloc(1, sizeof(*tw));
    CHECK(tw != NULL);
    uint64_t base = keel_monotonic_now_ns();
    CHECK(kova_timer_wheel_init(tw, base));

    size_t live_before = kova_sl_tw_pool_live_count();
    keel_sl_sched_t* sl_h = keel_sl_sched_create(1, 64);
    CHECK(sl_h != NULL);
    void* sched = kova_sl_sched_raw_ptr((uintptr_t)sl_h);
    CHECK(sched != NULL);

    /* Case A1: 2000 iterations of detach_locked racing directly with take_locked
     * on the EXACT same live armed sl_tw_sleep_entry_t (refs=2), followed by wheel drain. */
    enum { ITERS = 2000 };
    size_t detach_wins = 0, take_wins = 0;
    for (int i = 0; i < ITERS; ++i) {
        void* task = kova_sl_task_alloc(256);
        CHECK(task != NULL);
        keel_sl_task_layout_t* tl = (keel_sl_task_layout_t*)task;
        tl->sched = (uint64_t)(uintptr_t)sched;
        atomic_store_explicit(&tl->run.state, 2u /* RUNNING */, memory_order_release);
        atomic_store_explicit(&tl->run.obs_wait_gen, 1u, memory_order_release);
        kova_sl_tc_init(task, false);
        uint64_t dl = keel_monotonic_now_ns() + 10000000ULL;
        CHECK(kova_sl_task_tw_test_arm(sched, task, tw, dl, (i & 1) != 0));

        _Atomic int go = 0;
        _Atomic int detached = 0;
        _Atomic int took = 0;
        tw_detach_race_arg_t darg = {.task = task, .go = &go, .detached = &detached};
        tw_take_race_arg_t targ = {.task = task, .go = &go, .took = &took};
        keel_os_thread_t t1 = {0}, t2 = {0};
        CHECK(keel_os_thread_start(&t1, tw_detach_race_worker, &darg));
        CHECK(keel_os_thread_start(&t2, tw_take_race_worker, &targ));
        atomic_store_explicit(&go, 1, memory_order_release);
        keel_os_thread_join(t1);
        keel_os_thread_join(t2);

        /* Strictly at most one task-side claimer can succeed; wheel still holds 1 ref. */
        CHECK(atomic_load(&detached) <= 1 && atomic_load(&took) <= 1);
        if (atomic_load(&detached)) ++detach_wins;
        if (atomic_load(&took)) ++take_wins;
        CHECK(!kova_sl_task_tw_has_entry(task));
        (void)kova_timer_wheel_drain(tw);
        kova_sl_task_free(task);
    }

    /* Case A2: 2000 iterations of detach_locked + take_locked + REAL wheel FIRING -> DONE
     * racing simultaneously on the exact same live armed sl_tw_sleep_entry_t! */
    for (int i = 0; i < ITERS; ++i) {
        void* task = kova_sl_task_alloc(256);
        CHECK(task != NULL);
        keel_sl_task_layout_t* tl = (keel_sl_task_layout_t*)task;
        tl->sched = (uint64_t)(uintptr_t)sched;
        atomic_store_explicit(&tl->run.state, 2u /* RUNNING */, memory_order_release);
        atomic_store_explicit(&tl->run.obs_wait_gen, 1u, memory_order_release);
        kova_sl_tc_init(task, false);
        uint64_t dl = keel_monotonic_now_ns() + 1000000ULL;
        CHECK(kova_sl_task_tw_test_arm(sched, task, tw, dl, (i & 1) != 0));

        _Atomic int go = 0;
        _Atomic int detached = 0;
        _Atomic int took = 0;
        tw_detach_race_arg_t darg = {.task = task, .go = &go, .detached = &detached};
        tw_take_race_arg_t targ = {.task = task, .go = &go, .took = &took};
        tw_fire_race_arg_t farg = {.tw = tw, .fire_now = dl + 1000000ULL, .go = &go};
        keel_os_thread_t t1 = {0}, t2 = {0}, t3 = {0};
        CHECK(keel_os_thread_start(&t1, tw_detach_race_worker, &darg));
        CHECK(keel_os_thread_start(&t2, tw_take_race_worker, &targ));
        CHECK(keel_os_thread_start(&t3, tw_fire_race_worker, &farg));
        atomic_store_explicit(&go, 1, memory_order_release);
        keel_os_thread_join(t1);
        keel_os_thread_join(t2);
        keel_os_thread_join(t3);

        /* Ensure task-side ref is drained if fire saw SENTINEL and restored e. */
        uintptr_t rem = kova_sl_task_tw_take_locked(task);
        if (rem) kova_sl_task_tw_finish_detach(rem);
        CHECK(!kova_sl_task_tw_has_entry(task));
        (void)kova_timer_wheel_drain(tw);
        kova_sl_task_free(task);
    }

    kova_timer_wheel_destroy(tw);
    free(tw);
    keel_sl_sched_destroy(sl_h);
    CHECK(kova_sl_tw_pool_live_count() == live_before);
    size_t retained = 999;
    kova_sl_tw_pool_stats_read(NULL, NULL, NULL, &retained);
    CHECK(retained == 0u);
    printf("  [OK] r2_detach_vs_take_vs_fire_race (2000 A1 + 2000 A2, detach=%zu take=%zu retained=0)\n",
           detach_wins, take_wins);
}

int main(void) {
    printf("test_vt_timer_batch:\n");
    test_task_allocation_1024b();
    test_bitmap_wrap_and_budgeted_tick();
    test_bitmap_partial_cyclic_advances();
    test_worker_257_due_timers_no_hang();
    test_direct_timer_park_and_custom_cancel_hook();
    test_atomic_timer_zero_sgate_burst();
    test_atomic_timer_cancel_and_shutdown();
    test_r2_detach_vs_take_vs_fire_race();
    printf("ALL test_vt_timer_batch PASS\n");
    return 0;
}
