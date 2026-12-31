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
static void ewma_short_fn(void* arg) {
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
    ws_worker_t* w = &pool->ready.workers[0];
    CHECK(w->global_poll_interval == KOVA_GLOBAL_POLL_INIT);

    _Atomic uint64_t done = 0u;
    for (int i = 0; i < 600; ++i) {
        CHECK(keel_ws_sched_spawn(pool, ewma_short_fn, &done) == KEEL_SPAWN_OK);
    }
    CHECK(keel_ws_sched_wait_idle(pool, keel_monotonic_now_ns() + 10000000000ULL));
    uint32_t short_iv = w->global_poll_interval;
    CHECK(short_iv >= KOVA_GLOBAL_POLL_MIN && short_iv <= KOVA_GLOBAL_POLL_MAX);

    atomic_store(&done, 0u);
    for (int i = 0; i < 400; ++i) {
        CHECK(keel_ws_sched_spawn(pool, ewma_long_fn, &done) == KEEL_SPAWN_OK);
    }
    CHECK(keel_ws_sched_wait_idle(pool, keel_monotonic_now_ns() + 10000000000ULL));
    uint32_t long_iv = w->global_poll_interval;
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
    printf("ALL test_vtn_idle_wave4b PASS\n");
    return 0;
}
