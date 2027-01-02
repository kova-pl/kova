#include "rt_sched_idle.h"
#include "rt_sched_sysmon.h"

#include <inttypes.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

extern void kova_ws_attach(keel_ws_sched_t*, void*, void (*)(void*), uint64_t (*)(void*, uint64_t));
extern void kova_ws_detach(keel_ws_sched_t*);
extern void kova_ws_timer_changed(keel_ws_sched_t*);
extern bool kova_sched_set_priority(uint64_t deadline_ns, uint8_t priority);

#define CHECK(cond)                                                                                \
    do {                                                                                           \
        if (!(cond)) {                                                                             \
            fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);                        \
            abort();                                                                               \
        }                                                                                          \
    } while (0)

static unsigned popcount32(uint32_t x) {
    unsigned c = 0u;
    while (x) {
        x &= x - 1u;
        ++c;
    }
    return c;
}

static void check_idle_invariants(const ready_sched_t* sched) {
    uint64_t s = kova_sched_idle_state_load(sched);
    uint32_t mask = KOVA_IDLE_SLEEP_MASK(s);
    uint64_t sleeping = KOVA_IDLE_SLEEPING(s);
    uint64_t searching = KOVA_IDLE_SEARCHING(s);
    CHECK(sleeping == popcount32(mask));
    CHECK(sleeping <= sched->num_workers);
    CHECK(searching <= sched->num_workers);
    CHECK(kova_sched_idle_linear_scans(sched) == 0u);
}

/* ============================================================
 * 1. Last-searching-worker lost-wake torture (100k sparse wakes)
 * ============================================================ */
typedef struct {
    _Atomic uint64_t done;
    _Atomic uint64_t seq;
} sparse_ctx_t;

static void sparse_task(void* arg) {
    sparse_ctx_t* ctx = (sparse_ctx_t*)arg;
    atomic_fetch_add_explicit(&ctx->done, 1u, memory_order_release);
}

static void test_sparse_wake_torture(size_t workers, uint64_t total_tasks) {
    keel_ws_sched_t* pool = keel_ws_sched_create(workers, 0);
    CHECK(pool != NULL);
    sparse_ctx_t ctx = {0};
    atomic_init(&ctx.done, 0u);
    atomic_init(&ctx.seq, 0u);

    uint64_t start = keel_monotonic_now_ns();
    uint64_t limit = start + 30000000000ULL;
    for (uint64_t i = 1u; i <= total_tasks; ++i) {
        CHECK(keel_ws_sched_spawn(pool, sparse_task, &ctx) == KEEL_SPAWN_OK);
        /* Periodically wait until the single task finishes so workers repeatedly
         * cycle through searching -> last-searcher -> sleeping -> wake! */
        if ((i & 31u) == 0u) {
            while (atomic_load_explicit(&ctx.done, memory_order_acquire) < i) {
                CHECK(keel_monotonic_now_ns() < limit);
                keel_wait_spin_pause();
            }
            if ((i & 1023u) == 0u) {
                check_idle_invariants(&pool->ready);
            }
        }
    }
    CHECK(keel_ws_sched_wait_idle(pool, limit));
    CHECK(atomic_load_explicit(&ctx.done, memory_order_acquire) == total_tasks);
    check_idle_invariants(&pool->ready);
    uint64_t ms = (keel_monotonic_now_ns() - start) / 1000000ULL;
    printf("  [OK] sparse_wake_torture W=%zu N=%" PRIu64 " ms=%" PRIu64 "\n",
           workers, total_tasks, ms);
    keel_ws_sched_destroy(pool);
}

/* ============================================================
 * 2. Batched global injection drain + multi-worker fairness
 * ============================================================ */
enum { INJECT_N = 512, INJECT_W = 4 };

typedef struct {
    _Atomic uint64_t done;
    _Atomic uint32_t seen[INJECT_N];
    _Atomic uint64_t per_worker[INJECT_W];
} inject_ctx_t;

static inject_ctx_t g_inject_ctx;

static void inject_task_fn(void* arg) {
    uint32_t id = (uint32_t)(uintptr_t)arg;
    CHECK(id < INJECT_N);
    CHECK(atomic_fetch_add_explicit(&g_inject_ctx.seen[id], 1u, memory_order_relaxed) == 0u);
    int64_t wi = keel_vthread_worker_index();
    if (wi >= 0 && wi < INJECT_W) {
        atomic_fetch_add_explicit(&g_inject_ctx.per_worker[wi], 1u, memory_order_relaxed);
    }
    uint64_t until = keel_monotonic_now_ns() + 100000ULL;
    while (keel_monotonic_now_ns() < until) keel_wait_spin_pause();
    atomic_fetch_add_explicit(&g_inject_ctx.done, 1u, memory_order_release);
}

static void test_batch_inject_fairness(void) {
    /* Unit check kova_sched_ready_pop_batch directly first. */
    ready_queue_t q;
    memset(&q, 0, sizeof(q));
    atomic_init(&q.has_tasks, false);
    atomic_init(&q.len, 0u);
    CHECK(keel_lightlock_init(&q.gate));
    ready_task_t nodes[100];
    memset(nodes, 0, sizeof(nodes));
    for (size_t i = 0; i < 100; ++i) {
        nodes[i].task_id = i;
        kova_sched_ready_push(&q, &nodes[i], false);
    }
    CHECK(atomic_load(&q.len) == 100u);
    ready_task_t* out[KOVA_INJECT_BATCH_MAX];
    size_t got = kova_sched_ready_pop_batch(&q, out, KOVA_INJECT_BATCH_MAX, 4);
    CHECK(got == 25u); /* 100 / 4 == 25 */
    for (size_t i = 0; i < got; ++i) CHECK(out[i]->task_id == i);
    CHECK(atomic_load(&q.len) == 75u);
    size_t total = got;
    while ((got = kova_sched_ready_pop_batch(&q, out, KOVA_INJECT_BATCH_MAX, 4)) > 0u) {
        total += got;
    }
    CHECK(total == 100u);
    CHECK(atomic_load(&q.len) == 0u);
    CHECK(!atomic_load(&q.has_tasks));
    keel_lightlock_destroy(&q.gate);

    /* End-to-end pool batch inject fairness across 4 workers. */
    memset(&g_inject_ctx, 0, sizeof(g_inject_ctx));
    keel_ws_sched_t* pool = keel_ws_sched_create(INJECT_W, 0);
    CHECK(pool != NULL);
    for (uint32_t i = 0; i < INJECT_N; ++i) {
        CHECK(keel_ws_sched_spawn(pool, inject_task_fn, (void*)(uintptr_t)i) == KEEL_SPAWN_OK);
    }
    CHECK(keel_ws_sched_wait_idle(pool, keel_monotonic_now_ns() + 15000000000ULL));
    CHECK(atomic_load(&g_inject_ctx.done) == INJECT_N);
    for (uint32_t i = 0; i < INJECT_N; ++i) {
        CHECK(atomic_load(&g_inject_ctx.seen[i]) == 1u);
    }
    unsigned active = 0u;
    for (unsigned w = 0; w < INJECT_W; ++w) {
        if (atomic_load(&g_inject_ctx.per_worker[w]) > 0u) ++active;
    }
    CHECK(active >= 3u);
    CHECK(atomic_load(&pool->ready.injection.len) == 0u);
    check_idle_invariants(&pool->ready);
    keel_ws_sched_destroy(pool);
    printf("  [OK] batch_inject_fairness active=%u/%d\n", active, INJECT_W);
}

/* ============================================================
 * 3. EWMA adaptive global-queue poll interval bounds
 * ============================================================ */
static _Atomic uint32_t g_ewma_sampled_iv;

static void ewma_short_fn(void* arg) {
    atomic_fetch_add_explicit((_Atomic uint64_t*)arg, 1u, memory_order_release);
}

static void ewma_sample_fn(void* arg) {
    ws_worker_t* cw = kova_sched_active_worker();
    if (cw) {
        atomic_store_explicit(&g_ewma_sampled_iv, cw->global_poll_interval, memory_order_release);
    }
    atomic_fetch_add_explicit((_Atomic uint64_t*)arg, 1u, memory_order_release);
}

static void ewma_long_fn(void* arg) {
    uint64_t until = keel_monotonic_now_ns() + 80000ULL; /* 80 us -> 200/80 = 2 -> clamp 16 */
    while (keel_monotonic_now_ns() < until) keel_wait_spin_pause();
    atomic_fetch_add_explicit((_Atomic uint64_t*)arg, 1u, memory_order_release);
}

static void test_ewma_adaptive_poll(void) {
    keel_ws_sched_t* pool = keel_ws_sched_create(1, 0);
    CHECK(pool != NULL);
    atomic_store_explicit(&g_ewma_sampled_iv, 0u, memory_order_release);

    _Atomic uint64_t done = 0u;
    CHECK(keel_ws_sched_spawn(pool, ewma_sample_fn, &done) == KEEL_SPAWN_OK);
    CHECK(keel_ws_sched_wait_idle(pool, keel_monotonic_now_ns() + 10000000000ULL));
    CHECK(atomic_load_explicit(&g_ewma_sampled_iv, memory_order_acquire) == KOVA_GLOBAL_POLL_INIT);

    atomic_store(&done, 0u);
    for (int i = 0; i < 600; ++i) {
        CHECK(keel_ws_sched_spawn(pool, ewma_short_fn, &done) == KEEL_SPAWN_OK);
    }
    /* Wait for the burst to complete before sampling; otherwise LIFO deque
     * drain can execute ewma_sample_fn ahead of queued burst tasks. */
    CHECK(keel_ws_sched_wait_idle(pool, keel_monotonic_now_ns() + 10000000000ULL));
    CHECK(keel_ws_sched_spawn(pool, ewma_sample_fn, &done) == KEEL_SPAWN_OK);
    CHECK(keel_ws_sched_wait_idle(pool, keel_monotonic_now_ns() + 10000000000ULL));
    uint32_t short_iv = atomic_load_explicit(&g_ewma_sampled_iv, memory_order_acquire);
    CHECK(short_iv >= KOVA_GLOBAL_POLL_MIN && short_iv <= KOVA_GLOBAL_POLL_MAX);

    atomic_store(&done, 0u);
    for (int i = 0; i < 400; ++i) {
        CHECK(keel_ws_sched_spawn(pool, ewma_long_fn, &done) == KEEL_SPAWN_OK);
    }
    CHECK(keel_ws_sched_wait_idle(pool, keel_monotonic_now_ns() + 10000000000ULL));
    CHECK(keel_ws_sched_spawn(pool, ewma_sample_fn, &done) == KEEL_SPAWN_OK);
    CHECK(keel_ws_sched_wait_idle(pool, keel_monotonic_now_ns() + 10000000000ULL));
    uint32_t long_iv = atomic_load_explicit(&g_ewma_sampled_iv, memory_order_acquire);
    CHECK(long_iv >= KOVA_GLOBAL_POLL_MIN && long_iv <= KOVA_GLOBAL_POLL_MAX);
    CHECK(long_iv <= short_iv);
    keel_ws_sched_destroy(pool);
    printf("  [OK] ewma_adaptive_poll short_iv=%" PRIu32 " long_iv=%" PRIu32 "\n",
           short_iv, long_iv);
}

/* ============================================================
 * 4. Shutdown under all-sleeping and mixed-searching workers
 * ============================================================ */
static void test_shutdown_modes(void) {
    const size_t counts[] = {1, 2, 4, 8};
    for (size_t c = 0; c < sizeof(counts) / sizeof(counts[0]); ++c) {
        size_t nw = counts[c];
        /* All-sleeping shutdown */
        for (int r = 0; r < 8; ++r) {
            keel_ws_sched_t* pool = keel_ws_sched_create(nw, 0);
            CHECK(pool != NULL);
            uint64_t limit = keel_monotonic_now_ns() + 2000000000ULL;
            while (KOVA_IDLE_SLEEPING(kova_sched_idle_state_load(&pool->ready)) < nw &&
                   keel_monotonic_now_ns() < limit) {
                keel_wait_spin_yield();
            }
            check_idle_invariants(&pool->ready);
            keel_ws_sched_destroy(pool);
        }
        /* Mixed-searching/active shutdown */
        for (int r = 0; r < 8; ++r) {
            keel_ws_sched_t* pool = keel_ws_sched_create(nw, 0);
            CHECK(pool != NULL);
            _Atomic uint64_t done = 0u;
            for (int i = 0; i < 64; ++i) {
                CHECK(keel_ws_sched_spawn(pool, ewma_short_fn, &done) == KEEL_SPAWN_OK);
            }
            keel_ws_sched_destroy(pool);
            CHECK(atomic_load(&done) == 64u);
        }
    }
    printf("  [OK] shutdown_modes (W=1,2,4,8 all-sleeping & mixed-searching)\n");
}

/* ============================================================
 * 5. Zero-lock miss path for attached stackless sched (no timers)
 * ============================================================ */
static _Atomic uint64_t g_mock_ticks;
static _Atomic uint64_t g_mock_deadline;

static uint64_t mock_sl_tick(void* arg, uint64_t now) {
    (void)arg;
    atomic_fetch_add_explicit(&g_mock_ticks, 1u, memory_order_relaxed);
    uint64_t dl = atomic_load_explicit(&g_mock_deadline, memory_order_acquire);
    if (dl && dl <= now) {
        atomic_store_explicit(&g_mock_deadline, 0u, memory_order_release);
        return 0u;
    }
    return dl;
}

static void test_zero_lock_miss_path(void) {
    atomic_store(&g_mock_ticks, 0u);
    atomic_store(&g_mock_deadline, 0u);
    keel_ws_sched_t* pool = keel_ws_sched_create(4, 0);
    CHECK(pool != NULL);
    kova_ws_attach(pool, &pool->ready, NULL, mock_sl_tick);
    kova_sched_idle_publish(&pool->ready, NULL, true);

    /* Let workers sync once, then run 500 sparse wakes with NO timers.
     * mock_sl_tick MUST NOT be called on every worker miss! */
    _Atomic uint64_t done = 0u;
    uint64_t limit = keel_monotonic_now_ns() + 10000000000ULL;
    for (uint64_t i = 1u; i <= 500u; ++i) {
        CHECK(keel_ws_sched_spawn(pool, ewma_short_fn, &done) == KEEL_SPAWN_OK);
        while (atomic_load_explicit(&done, memory_order_acquire) < i) {
            CHECK(keel_monotonic_now_ns() < limit);
            keel_wait_spin_pause();
        }
    }
    uint64_t ticks = atomic_load(&g_mock_ticks);
    CHECK(ticks >= 1u && ticks <= 16u);

    /* Timer change still wakes immediately and fires. */
    atomic_store(&g_mock_deadline, keel_monotonic_now_ns() + 500000ULL);
    kova_ws_timer_changed(pool);
    while (atomic_load(&g_mock_deadline) != 0u) {
        CHECK(keel_monotonic_now_ns() < limit);
        keel_wait_spin_yield();
    }
    kova_ws_detach(pool);
    keel_ws_sched_destroy(pool);
    printf("  [OK] zero_lock_miss_path (mock_ticks=%" PRIu64 " across 500 sparse misses)\n",
           ticks);
}

/* ============================================================
 * 6. sysmon and EDF compatibility
 * ============================================================ */
static void test_sysmon_and_edf_compat(void) {
    /* sysmon enabled */
    keel_sched_options_t sys_opts = {.compensation_limit = 2};
    keel_ws_sched_t* spool = kova_ws_create_with_options(4, 0, &sys_opts);
    CHECK(spool != NULL && spool->ready.sysmon != NULL);
    _Atomic uint64_t done = 0u;
    for (int i = 0; i < 200; ++i) {
        CHECK(keel_ws_sched_spawn(spool, ewma_short_fn, &done) == KEEL_SPAWN_OK);
    }
    CHECK(keel_ws_sched_wait_idle(spool, keel_monotonic_now_ns() + 10000000000ULL));
    CHECK(atomic_load(&done) == 200u);
    keel_ws_sched_destroy(spool);

    /* EDF enabled */
    keel_sched_options_t edf_opts = {.flags = 1u};
    keel_ws_sched_t* epool = kova_ws_create_with_options(4, 0, &edf_opts);
    CHECK(epool != NULL && epool->ready.edf != NULL);
    atomic_store(&done, 0u);
    for (int i = 0; i < 200; ++i) {
        CHECK(keel_ws_sched_spawn(epool, ewma_short_fn, &done) == KEEL_SPAWN_OK);
    }
    CHECK(keel_ws_sched_wait_idle(epool, keel_monotonic_now_ns() + 10000000000ULL));
    CHECK(atomic_load(&done) == 200u);
    keel_ws_sched_destroy(epool);
    printf("  [OK] sysmon_and_edf_compat\n");
}

/* ============================================================
 * 7. R2 Regression: P0-1 REAL worker_wait_for_work() final-probe handoff (W=2)
 * ============================================================ */
#ifdef KOVA_RT_TEST_HOOKS
typedef void (*kova_wave4b_hook_fn_t)(ws_worker_t* worker);
extern void kova_wave4b_set_test_hooks(kova_wave4b_hook_fn_t pre_prepare,
                                       kova_wave4b_hook_fn_t help_one_miss);
#endif
extern bool kova_sched_help_one(void);

typedef struct {
    keel_ws_sched_t* pool;
    _Atomic bool task2_ran;
    _Atomic uint64_t done;
    _Atomic bool fired;
    _Atomic bool submitted;
    _Atomic uint64_t task1_worker;
    _Atomic uint64_t task2_worker;
} p01_ctx_t;

#ifdef KOVA_RT_TEST_HOOKS
static _Atomic(p01_ctx_t*) g_p01_ctx;
static _Atomic int g_p01_inflight;
#endif

static void p01_task2(void* arg) {
    p01_ctx_t* ctx = (p01_ctx_t*)arg;
    atomic_store_explicit(&ctx->task2_worker, (uint64_t)keel_vthread_worker_index(),
                          memory_order_release);
    atomic_store_explicit(&ctx->task2_ran, true, memory_order_release);
    atomic_fetch_add_explicit(&ctx->done, 1u, memory_order_release);
}

static void p01_task1(void* arg) {
    p01_ctx_t* ctx = (p01_ctx_t*)arg;
    atomic_store_explicit(&ctx->task1_worker, (uint64_t)keel_vthread_worker_index(),
                          memory_order_release);
    uint64_t limit = keel_monotonic_now_ns() + 2000000000ULL;
    while (!atomic_load_explicit(&ctx->task2_ran, memory_order_acquire)) {
        CHECK(keel_monotonic_now_ns() < limit);
        keel_wait_spin_yield();
    }
    atomic_fetch_add_explicit(&ctx->done, 1u, memory_order_release);
}

#ifdef KOVA_RT_TEST_HOOKS
static void p01_pre_prepare_hook(ws_worker_t* self) {
    /* Pair seq_cst increment with teardown's seq_cst NULL store + drain so
     * ctx can never be destroyed while this callback holds a non-NULL ptr. */
    atomic_fetch_add_explicit(&g_p01_inflight, 1, memory_order_acq_rel);
    atomic_thread_fence(memory_order_seq_cst);
    p01_ctx_t* ctx = atomic_load_explicit(&g_p01_ctx, memory_order_acquire);
    if (!ctx || self->sched != &ctx->pool->ready) goto out;
    /* Only fire when self is the sole searcher, peer is parked, and the
     * upcoming final probe will perform a LIFO pop (not oldest-deque steal). */
    uint64_t s = kova_sched_idle_state_load(self->sched);
    ws_worker_t* peer = &self->sched->workers[1u - self->index];
    if (KOVA_IDLE_SEARCHING(s) != 1u || KOVA_IDLE_SLEEPING(s) != 1u) goto out;
    if (!(s & (1ULL << peer->index))) goto out;
    if (((self->pops + 1u) & 15u) == 0u) goto out;
    bool expected = false;
    if (!atomic_compare_exchange_strong_explicit(&ctx->fired, &expected, true,
                                                 memory_order_acq_rel, memory_order_relaxed)) {
        goto out;
    }
    /* Clear hook before spawning so recursive calls cannot re-enter. */
    kova_wave4b_set_test_hooks(NULL, NULL);
    /* Inject task #2 then task #1 while num_searching == 1:
     * publish() skips waking peer, so peer stays parked.
     * The REAL worker_wait_for_work() prepare() drops 1 -> 0,
     * its final probe LIFO-pops task #1 (leaving task #2 queued),
     * and the P0-1 fix MUST wake peer before dispatching task #1! */
    CHECK(keel_ws_sched_spawn(ctx->pool, p01_task2, ctx) == KEEL_SPAWN_OK);
    CHECK(keel_ws_sched_spawn(ctx->pool, p01_task1, ctx) == KEEL_SPAWN_OK);
    uint64_t s_after = kova_sched_idle_state_load(self->sched);
    CHECK((s_after & (1ULL << peer->index)) != 0ULL);
    CHECK(KOVA_IDLE_SEARCHING(s_after) == 1u);
    /* Publish submitted strictly AFTER both spawns complete. */
    atomic_store_explicit(&ctx->submitted, true, memory_order_release);
out:
    atomic_fetch_sub_explicit(&g_p01_inflight, 1, memory_order_acq_rel);
}
#endif

#ifdef KOVA_RT_TEST_HOOKS
static void p01_seed_task(void* arg) {
    (void)arg;
    /* Brief yield/noop so one worker parks while the other misses and enters
     * worker_wait_for_work() holding the sole search token. */
    keel_wait_spin_pause();
}
#endif

static void test_p0_1_final_probe_last_searcher_handoff(void) {
#ifdef KOVA_RT_TEST_HOOKS
    for (int round = 0; round < 16; ++round) {
        keel_ws_sched_t* pool = keel_ws_sched_create(2, 0);
        CHECK(pool != NULL);
        p01_ctx_t ctx = {.pool = pool};
        atomic_init(&ctx.task2_ran, false);
        atomic_init(&ctx.done, 0u);
        atomic_init(&ctx.fired, false);
        atomic_init(&ctx.submitted, false);
        atomic_init(&ctx.task1_worker, UINT64_MAX);
        atomic_init(&ctx.task2_worker, UINT64_MAX);
        atomic_store_explicit(&g_p01_ctx, &ctx, memory_order_release);
        kova_wave4b_set_test_hooks(p01_pre_prepare_hook, NULL);
        uint64_t limit = keel_monotonic_now_ns() + 3000000000ULL;
        while (!atomic_load_explicit(&ctx.fired, memory_order_acquire)) {
            CHECK(keel_monotonic_now_ns() < limit);
            CHECK(keel_ws_sched_spawn(pool, p01_seed_task, NULL) == KEEL_SPAWN_OK);
            keel_wait_spin_yield();
        }
        /* Wait until BOTH spawns inside the hook have completed before wait_idle(). */
        while (!atomic_load_explicit(&ctx.submitted, memory_order_acquire)) {
            CHECK(keel_monotonic_now_ns() < limit);
            keel_wait_spin_yield();
        }
        CHECK(keel_ws_sched_wait_idle(pool, limit));
        CHECK(atomic_load(&ctx.task2_ran));
        CHECK(atomic_load(&ctx.done) == 2u);
        CHECK(atomic_load(&ctx.task1_worker) != atomic_load(&ctx.task2_worker));
        check_idle_invariants(&pool->ready);
        kova_wave4b_set_test_hooks(NULL, NULL);
        atomic_store_explicit(&g_p01_ctx, NULL, memory_order_release);
        atomic_thread_fence(memory_order_seq_cst);
        while (atomic_load_explicit(&g_p01_inflight, memory_order_acquire) != 0) {
            keel_wait_spin_yield();
        }
        keel_ws_sched_destroy(pool);
    }
    printf("  [OK] p0_1_final_probe_last_searcher_handoff (16 hooked rounds, real worker_wait_for_work)\n");
#else
    /* Non-hooked build: run real multi-worker scheduler pairs without touching
     * internal handoff logic (deterministic hooked proof runs with -DKOVA_RT_TEST_HOOKS). */
    for (int round = 0; round < 32; ++round) {
        keel_ws_sched_t* pool = keel_ws_sched_create(2, 0);
        CHECK(pool != NULL);
        p01_ctx_t ctx = {.pool = pool};
        atomic_init(&ctx.task2_ran, false);
        atomic_init(&ctx.done, 0u);
        CHECK(keel_ws_sched_spawn(pool, p01_task2, &ctx) == KEEL_SPAWN_OK);
        CHECK(keel_ws_sched_spawn(pool, p01_task1, &ctx) == KEEL_SPAWN_OK);
        CHECK(keel_ws_sched_wait_idle(pool, keel_monotonic_now_ns() + 5000000000ULL));
        CHECK(atomic_load(&ctx.task2_ran));
        CHECK(atomic_load(&ctx.done) == 2u);
        check_idle_invariants(&pool->ready);
        keel_ws_sched_destroy(pool);
    }
    printf("  [OK] p0_1_final_probe_last_searcher_handoff (32 real-path rounds)\n");
#endif
}

/* ============================================================
 * 8. R2 Regression: P0-2 REAL kova_sched_help_one() miss replacement wake (W=2)
 * ============================================================ */
typedef struct {
    keel_ws_sched_t* pool;
    _Atomic bool ran_on_peer;
    _Atomic bool hook_fired;
} p02_ctx_t;

#ifdef KOVA_RT_TEST_HOOKS
static _Atomic(p02_ctx_t*) g_p02_ctx;
static _Atomic int g_p02_inflight;
#endif

static void p02_peer_task(void* arg) {
    p02_ctx_t* ctx = (p02_ctx_t*)arg;
    atomic_store_explicit(&ctx->ran_on_peer, true, memory_order_release);
}

#ifdef KOVA_RT_TEST_HOOKS
static void p02_help_one_miss_hook(ws_worker_t* self) {
    atomic_fetch_add_explicit(&g_p02_inflight, 1, memory_order_acq_rel);
    atomic_thread_fence(memory_order_seq_cst);
    p02_ctx_t* ctx = atomic_load_explicit(&g_p02_ctx, memory_order_acquire);
    if (!ctx || self->sched != &ctx->pool->ready) goto out;
    /* Fires inside REAL kova_sched_help_one() strictly after worker_take()
     * missed (holding sole search token) and strictly before releasing it. */
    ws_worker_t* peer = &self->sched->workers[1u - self->index];
    uint64_t s = kova_sched_idle_state_load(self->sched);
    CHECK(KOVA_IDLE_SEARCHING(s) == 1u);
    CHECK((s & (1ULL << peer->index)) != 0ULL);
    kova_wave4b_set_test_hooks(NULL, NULL);
    /* Inject work while num_searching == 1: publish() skips waking peer. */
    CHECK(keel_ws_sched_spawn(ctx->pool, p02_peer_task, ctx) == KEEL_SPAWN_OK);
    uint64_t s_after = kova_sched_idle_state_load(self->sched);
    CHECK((s_after & (1ULL << peer->index)) != 0ULL);
    CHECK(KOVA_IDLE_SEARCHING(s_after) == 1u);
    atomic_store_explicit(&ctx->hook_fired, true, memory_order_release);
out:
    atomic_fetch_sub_explicit(&g_p02_inflight, 1, memory_order_acq_rel);
}
#endif

static void p02_holder(void* arg) {
    p02_ctx_t* ctx = (p02_ctx_t*)arg;
    ws_worker_t* self = kova_sched_active_worker();
    ws_worker_t* peer = &ctx->pool->ready.workers[1u - self->index];
    uint64_t limit = keel_monotonic_now_ns() + 2000000000ULL;
    while (!(kova_sched_idle_state_load(&ctx->pool->ready) & (1ULL << peer->index))) {
        CHECK(keel_monotonic_now_ns() < limit);
        keel_wait_spin_yield();
    }
#ifdef KOVA_RT_TEST_HOOKS
    atomic_store_explicit(&g_p02_ctx, ctx, memory_order_release);
    kova_wave4b_set_test_hooks(NULL, p02_help_one_miss_hook);
    /* Calls the REAL production kova_sched_help_one()! */
    (void)kova_sched_help_one();
    kova_wave4b_set_test_hooks(NULL, NULL);
    atomic_store_explicit(&g_p02_ctx, NULL, memory_order_release);
    atomic_thread_fence(memory_order_seq_cst);
    while (atomic_load_explicit(&g_p02_inflight, memory_order_acquire) != 0) {
        keel_wait_spin_yield();
    }
    CHECK(atomic_load_explicit(&ctx->hook_fired, memory_order_acquire));
#else
    (void)kova_sched_help_one();
    CHECK(keel_ws_sched_spawn(ctx->pool, p02_peer_task, ctx) == KEEL_SPAWN_OK);
#endif
    while (!atomic_load_explicit(&ctx->ran_on_peer, memory_order_acquire)) {
        CHECK(keel_monotonic_now_ns() < limit);
        keel_wait_spin_yield();
    }
}

static void test_p0_2_help_one_miss_replacement_wake(void) {
    for (int round = 0; round < 32; ++round) {
        keel_ws_sched_t* pool = keel_ws_sched_create(2, 0);
        CHECK(pool != NULL);
        p02_ctx_t ctx = {.pool = pool};
        atomic_init(&ctx.ran_on_peer, false);
        atomic_init(&ctx.hook_fired, false);
        CHECK(keel_ws_sched_spawn(pool, p02_holder, &ctx) == KEEL_SPAWN_OK);
        CHECK(keel_ws_sched_wait_idle(pool, keel_monotonic_now_ns() + 5000000000ULL));
        CHECK(atomic_load(&ctx.ran_on_peer));
        check_idle_invariants(&pool->ready);
        keel_ws_sched_destroy(pool);
    }
#ifdef KOVA_RT_TEST_HOOKS
    printf("  [OK] p0_2_help_one_miss_replacement_wake (32 hooked rounds, real kova_sched_help_one)\n");
#else
    printf("  [OK] p0_2_help_one_miss_replacement_wake (32 real-path rounds)\n");
#endif
}

/* ============================================================
 * 9. R1 Regression: P0-3 compensation spare must NOT clear victim sleep bit
 * ============================================================ */
static void test_p0_3_compensation_spare_targeted_wake(void) {
    keel_ws_sched_t* pool = keel_ws_sched_create(2, 0);
    CHECK(pool != NULL);
    uint64_t limit = keel_monotonic_now_ns() + 3000000000ULL;
    while (KOVA_IDLE_SLEEPING(kova_sched_idle_state_load(&pool->ready)) < 2u) {
        CHECK(keel_monotonic_now_ns() < limit);
        keel_wait_spin_yield();
    }
    ws_worker_t* victim = &pool->ready.workers[0];
    uint64_t wakes_before = atomic_load(&victim->idle->wake_calls);
    uint64_t state_before = kova_sched_idle_state_load(&pool->ready);
    CHECK((state_before & 1ULL) != 0ULL);

    /* Construct a stack compensation spare reusing victim->index == 0,
     * identical to rt_sched_compensate.c. */
    ws_worker_t spare;
    memset(&spare, 0, sizeof(spare));
    spare.sched = &pool->ready;
    spare.index = victim->index;
    CHECK(kova_sched_idle_init(&spare));

    kova_sched_idle_publish(&pool->ready, &spare, true);
    uint64_t state_after = kova_sched_idle_state_load(&pool->ready);
    /* Victim's sleep bit MUST stay intact and victim MUST NOT be woken! */
    CHECK((state_after & 1ULL) != 0ULL);
    CHECK(KOVA_IDLE_SLEEPING(state_after) == KOVA_IDLE_SLEEPING(state_before));
    CHECK(atomic_load(&victim->idle->wake_calls) == wakes_before);
    check_idle_invariants(&pool->ready);

    kova_sched_idle_destroy(&spare);
    keel_ws_sched_destroy(pool);
    printf("  [OK] p0_3_compensation_spare_targeted_wake\n");
}

/* ============================================================
 * 10. Wave 3+4B Regression: P0 last-searcher handoff with pending legacy timer
 * ============================================================ */
typedef struct {
    keel_ws_sched_t* pool;
    _Atomic bool armed;
    _Atomic bool hook_fired;
    _Atomic bool peer_serviced_timer;
    _Atomic uint64_t timer_deadline_ns;
} p04_ctx_t;

#ifdef KOVA_RT_TEST_HOOKS
static _Atomic(p04_ctx_t*) g_p04_ctx;
static _Atomic int g_p04_inflight;
#endif

static uint64_t p04_mock_tick(void* sl, uint64_t now_ns) {
    (void)now_ns;
    p04_ctx_t* ctx = (p04_ctx_t*)sl;
    if (!atomic_load_explicit(&ctx->armed, memory_order_acquire)) return 0u;
    atomic_store_explicit(&ctx->peer_serviced_timer, true, memory_order_release);
    return atomic_load_explicit(&ctx->timer_deadline_ns, memory_order_acquire);
}

static void p04_mock_poll(void* sl) {
    (void)sl;
}

#ifdef KOVA_RT_TEST_HOOKS
static void p04_help_one_miss_hook(ws_worker_t* self) {
    atomic_fetch_add_explicit(&g_p04_inflight, 1, memory_order_acq_rel);
    atomic_thread_fence(memory_order_seq_cst);
    p04_ctx_t* ctx = atomic_load_explicit(&g_p04_ctx, memory_order_acquire);
    if (!ctx || self->sched != &ctx->pool->ready) goto out;
    uint64_t s = kova_sched_idle_state_load(self->sched);
    CHECK(KOVA_IDLE_SEARCHING(s) == 1u);
    CHECK(KOVA_IDLE_SLEEPING(s) == 2u);
    kova_wave4b_set_test_hooks(NULL, NULL);
    /* Publish a legacy timer while num_searching == 1: kova_ws_timer_changed()
     * suppresses waking the 2 parked peers. On return from help_one() miss,
     * leave_search_for_work() MUST see next_timer_ns / sl_timer_epoch and wake
     * a peer to service the timer. */
    uint64_t dl = keel_monotonic_now_ns() + 50000000ULL; /* +50 ms */
    atomic_store_explicit(&ctx->timer_deadline_ns, dl, memory_order_release);
    atomic_store_explicit(&ctx->armed, true, memory_order_release);
    kova_ws_set_next_timer(ctx->pool, dl);
    kova_ws_timer_changed(ctx->pool);
    uint64_t s_after = kova_sched_idle_state_load(self->sched);
    CHECK(KOVA_IDLE_SEARCHING(s_after) == 1u);
    CHECK(KOVA_IDLE_SLEEPING(s_after) == 2u);
    atomic_store_explicit(&ctx->hook_fired, true, memory_order_release);
out:
    atomic_fetch_sub_explicit(&g_p04_inflight, 1, memory_order_acq_rel);
}
#endif

static void p04_holder(void* arg) {
    p04_ctx_t* ctx = (p04_ctx_t*)arg;
    uint64_t limit = keel_monotonic_now_ns() + 2000000000ULL;
    while (KOVA_IDLE_SLEEPING(kova_sched_idle_state_load(&ctx->pool->ready)) < 2u) {
        CHECK(keel_monotonic_now_ns() < limit);
        keel_wait_spin_yield();
    }
#ifdef KOVA_RT_TEST_HOOKS
    atomic_store_explicit(&g_p04_ctx, ctx, memory_order_release);
    kova_wave4b_set_test_hooks(NULL, p04_help_one_miss_hook);
    (void)kova_sched_help_one();
    kova_wave4b_set_test_hooks(NULL, NULL);
    atomic_store_explicit(&g_p04_ctx, NULL, memory_order_release);
    atomic_thread_fence(memory_order_seq_cst);
    while (atomic_load_explicit(&g_p04_inflight, memory_order_acquire) != 0) {
        keel_wait_spin_yield();
    }
    CHECK(atomic_load_explicit(&ctx->hook_fired, memory_order_acquire));
#else
    (void)kova_sched_help_one();
    uint64_t dl = keel_monotonic_now_ns() + 50000000ULL;
    atomic_store_explicit(&ctx->timer_deadline_ns, dl, memory_order_release);
    atomic_store_explicit(&ctx->armed, true, memory_order_release);
    kova_ws_set_next_timer(ctx->pool, dl);
    kova_ws_timer_changed(ctx->pool);
#endif
    while (!atomic_load_explicit(&ctx->peer_serviced_timer, memory_order_acquire)) {
        CHECK(keel_monotonic_now_ns() < limit);
        keel_wait_spin_yield();
    }
}

static void test_p0_4_help_one_miss_pending_timer_wake(void) {
    for (int round = 0; round < 16; ++round) {
        keel_ws_sched_t* pool = keel_ws_sched_create(3, 0);
        CHECK(pool != NULL);
        p04_ctx_t ctx = {.pool = pool};
        atomic_init(&ctx.armed, false);
        atomic_init(&ctx.hook_fired, false);
        atomic_init(&ctx.peer_serviced_timer, false);
        atomic_init(&ctx.timer_deadline_ns, 0u);
        kova_ws_attach(pool, &ctx, p04_mock_poll, p04_mock_tick);
        /* Let workers settle with synced epoch and sl_timer_next_ns == 0. */
        uint64_t limit = keel_monotonic_now_ns() + 2000000000ULL;
        while (KOVA_IDLE_SLEEPING(kova_sched_idle_state_load(&pool->ready)) < 3u) {
            CHECK(keel_monotonic_now_ns() < limit);
            keel_wait_spin_yield();
        }
        CHECK(keel_ws_sched_spawn(pool, p04_holder, &ctx) == KEEL_SPAWN_OK);
        CHECK(keel_ws_sched_wait_idle(pool, keel_monotonic_now_ns() + 5000000000ULL));
        CHECK(atomic_load(&ctx.peer_serviced_timer));
        kova_ws_set_next_timer(pool, 0u);
        kova_ws_detach(pool);
        check_idle_invariants(&pool->ready);
        keel_ws_sched_destroy(pool);
    }
#ifdef KOVA_RT_TEST_HOOKS
    printf("  [OK] p0_4_help_one_miss_pending_timer_wake (16 hooked rounds, W=3)\n");
#else
    printf("  [OK] p0_4_help_one_miss_pending_timer_wake (16 real-path rounds, W=3)\n");
#endif
}

int main(void) {
    printf("test_vtn_idle_wave4b:\n");
    test_sparse_wake_torture(2, 100000u);
    test_sparse_wake_torture(4, 100000u);
    test_sparse_wake_torture(8, 100000u);
    test_batch_inject_fairness();
    test_ewma_adaptive_poll();
    test_shutdown_modes();
    test_zero_lock_miss_path();
    test_sysmon_and_edf_compat();
    test_p0_1_final_probe_last_searcher_handoff();
    test_p0_2_help_one_miss_replacement_wake();
    test_p0_3_compensation_spare_targeted_wake();
    test_p0_4_help_one_miss_pending_timer_wake();
    printf("ALL test_vtn_idle_wave4b PASS\n");
    return 0;
}
