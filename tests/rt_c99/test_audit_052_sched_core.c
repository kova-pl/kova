/* 0.5.2 Audit Lane 6 (sa-rt-sched-core) verification suite.
 * Covers:
 *   R-S1: sysmon/compensation routes short sleeps off private worker timer wheels
 *   R-S2: sync sleep & sleep_forever preserve w.canceled on inherited cancel token
 *   R-S3: slab reuse avoids plain memset over live atomics & retire_all quiesces in_flight_submits
 *   A4:   striped O(1) timeout trap registry (10,000 active timeouts, O(1) unrelated resume)
 *   A5:   timer wheel skips full min recompute on budget_hit (16,384-timer burst)
 *   A6:   per-worker cache-line-sharded diag counters + ABI parity with kova_sl_stat_storage()
 *   A7:   2-level hierarchical idle bitmap (W=64 / W=256) + TPC deadline & wakeup_gen
 */
#include "kova/runtime/rt_conc.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_keel_abi.h"
#include "kova/runtime/rt_stackless.h"
#include "rt_sched_idle.h"
#include "rt_sched_internal.h"
#include "rt_sched_sysmon.h"
#include "rt_stackless_internal.h"

#include <inttypes.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

extern void* kova_sl_sched_alloc(size_t bytes, size_t workers);
extern void kova_sl_sched_bind_pool(void* sched, void* pool);
extern uintptr_t kova_sl_sched_reg_open(void* sched);
extern bool kova_sl_sched_reg_close(void* raw_slot);
extern void kova_sl_sched_reg_finish(void* raw_slot);
extern void* kova_sl_sched_raw_ptr(uintptr_t handle);
extern void kova_sl_live_reg_insert(void* sched, void* task);
extern void kova_sl_live_reg_remove(void* sched, void* task);
extern size_t kova_sl_live_reg_count(void* sched);
extern void kova_sl_live_reg_retire_all(void* sched);
extern void kova_sl_task_set_wait_mode(void* task, uint8_t mode, uint64_t active_gen);
extern void* kova_sl_stat_storage(void);

#define CHECK(cond)                                                                                \
    do {                                                                                           \
        if (!(cond)) {                                                                             \
            fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);                        \
            abort();                                                                               \
        }                                                                                          \
    } while (0)

#define NS_PER_MS UINT64_C(1000000)

/* ============================================================
 * R-S1: Compensation/sysmon disables private wheel admission
 * ============================================================ */
static void test_rs1_sysmon_wheel_bypass(void) {
    keel_sched_options_t opts = {
        .policy = NULL,
        .compensation_limit = 1u,
        .flags = 0u,
    };
    keel_ws_sched_t* pool_no_sysmon = keel_ws_sched_create(2, 0);
    CHECK(pool_no_sysmon != NULL);
    CHECK(!kova_ws_has_sysmon(pool_no_sysmon));

    keel_ws_sched_t* pool_sysmon = kova_ws_create_with_options(2, 0, &opts);
    CHECK(pool_sysmon != NULL);
    CHECK(kova_ws_has_sysmon(pool_sysmon));

    void* sched = kova_sl_sched_alloc(sizeof(keel_sl_sched_layout_t), 2);
    CHECK(sched != NULL);
    keel_sl_sched_layout_t* sl = (keel_sl_sched_layout_t*)sched;
    sl->pool = (uint64_t)(uintptr_t)pool_sysmon;
    kova_sl_sched_bind_pool(sched, pool_sysmon);
    void* task = kova_sl_task_alloc_for_sched(sched, 256u /* KOVA_T_BYTES */);
    CHECK(task != NULL);
    keel_sl_task_layout_t* tl = (keel_sl_task_layout_t*)task;
    atomic_store_explicit(&tl->run.obs_wait_gen, 1u, memory_order_release);

    uint64_t dl = keel_monotonic_now_ns() + 20u * NS_PER_MS;
    /* Must return false so short sleep routes to shared S_TIMERS! */
    CHECK(!kova_sl_task_tw_arm(sched, task, dl));
    CHECK(!kova_sl_task_tw_has_entry(task));

    kova_sl_task_free(task);
    kova_sl_sched_free(sched);
    keel_ws_sched_destroy(pool_sysmon);
    keel_ws_sched_destroy(pool_no_sysmon);
    printf("  [OK] R-S1 sysmon bypasses private worker timer wheel\n");
}

/* ============================================================
 * R-S2: Synchronous sleep preserves w.canceled on inherited token
 * ============================================================ */
typedef struct {
    keel_cancel_state_t* token;
    uint64_t delay_ns;
} cancel_later_arg_t;

static void cancel_later_thread(void* raw) {
    cancel_later_arg_t* a = (cancel_later_arg_t*)raw;
    uint64_t until = keel_monotonic_now_ns() + a->delay_ns;
    while (keel_monotonic_now_ns() < until) {
        keel_wait_spin_yield();
    }
    keel_cancel_trigger(a->token);
}

static void test_rs2_sync_sleep_inherited_cancel(void) {
    /* Verify with NO stackless ctx (ctx == NULL) and NO local exec cancellation! */
    CHECK(keel_sl_current_ctx() == NULL);
    keel_context_frame_t* frame = keel_current_frame();
    keel_cancel_state_t* saved_cs = frame->cancel_state;

    /* Case 1: Pre-canceled inherited ambient token. */
    keel_cancel_state_t cs1 = {0};
    keel_cancel_trigger(&cs1);
    frame->cancel_state = &cs1;
    CHECK(keel_task_is_cancelled());
    CHECK(keel_task_sleep_ns((int64_t)(50 * NS_PER_MS)) == (int32_t)KEEL_IO_CANCELED);
    CHECK(keel_task_sleep_forever() == (int32_t)KEEL_IO_CANCELED);

    /* Case 2: Mid-sleep cancellation on inherited token (triggers w.canceled = true). */
    keel_cancel_state_t cs2 = {0};
    frame->cancel_state = &cs2;
    cancel_later_arg_t a2 = {.token = &cs2, .delay_ns = 15 * NS_PER_MS};
    keel_os_thread_t th2;
    CHECK(keel_os_thread_start(&th2, cancel_later_thread, &a2));
    uint64_t t0 = keel_monotonic_now_ns();
    int32_t st2 = keel_task_sleep_ns((int64_t)(500 * NS_PER_MS));
    uint64_t el2 = keel_monotonic_now_ns() - t0;
    keel_os_thread_join(th2);
    CHECK(st2 == (int32_t)KEEL_IO_CANCELED);
    CHECK(el2 < 400 * NS_PER_MS);

    /* Case 3: Unbounded sleep_forever canceled mid-sleep on inherited token. */
    keel_cancel_state_t cs3 = {0};
    frame->cancel_state = &cs3;
    cancel_later_arg_t a3 = {.token = &cs3, .delay_ns = 15 * NS_PER_MS};
    keel_os_thread_t th3;
    CHECK(keel_os_thread_start(&th3, cancel_later_thread, &a3));
    t0 = keel_monotonic_now_ns();
    int32_t st3 = keel_task_sleep_forever();
    uint64_t el3 = keel_monotonic_now_ns() - t0;
    keel_os_thread_join(th3);
    CHECK(st3 == (int32_t)KEEL_IO_CANCELED);
    CHECK(el3 < 400 * NS_PER_MS);

    /* Case 4: Expired ambient deadline on inherited token. */
    keel_cancel_state_t cs4 = {0};
    cs4.deadline_ns = (int64_t)(keel_monotonic_now_ns() - NS_PER_MS);
    frame->cancel_state = &cs4;
    CHECK(keel_task_is_cancelled());
    CHECK(keel_task_sleep_ns((int64_t)(20 * NS_PER_MS)) == (int32_t)KEEL_IO_CANCELED);

    /* Case 4b (R1 #4): Active passive ambient deadline wakes sleep_forever promptly! */
    keel_cancel_state_t cs4b = {0};
    cs4b.deadline_ns = (int64_t)(keel_monotonic_now_ns() + 15 * NS_PER_MS);
    frame->cancel_state = &cs4b;
    t0 = keel_monotonic_now_ns();
    int32_t st4b = keel_task_sleep_forever();
    uint64_t el4b = keel_monotonic_now_ns() - t0;
    CHECK(st4b == (int32_t)KEEL_IO_CANCELED);
    CHECK(el4b >= 10 * NS_PER_MS && el4b < 400 * NS_PER_MS);

    /* Case 5: Uncanceled sleep succeeds. */
    keel_cancel_state_t cs5 = {0};
    frame->cancel_state = &cs5;
    CHECK(!keel_task_is_cancelled());
    CHECK(keel_task_sleep_ns((int64_t)(5 * NS_PER_MS)) == 0);

    frame->cancel_state = saved_cs;
    printf("  [OK] R-S2 sync sleep & sleep_forever preserve inherited cancellation\n");
}

/* ============================================================
 * R-S3: Slab reuse vs concurrent retire_all / live_reg_count + in_flight_submits quiesce
 * ============================================================ */
typedef struct {
    void* sched;
    _Atomic bool stop;
    _Atomic bool retired_early;
    _Atomic bool gate_released;
} rs3_ctx_t;

static void rs3_retire_thread(void* arg) {
    rs3_ctx_t* c = (rs3_ctx_t*)arg;
    while (!atomic_load_explicit(&c->stop, memory_order_acquire)) {
        kova_sl_live_reg_retire_all(c->sched);
        (void)kova_sl_live_reg_count(c->sched);
    }
}

static void rs3_gate_thread(void* arg) {
    rs3_ctx_t* c = (rs3_ctx_t*)arg;
    kova_sl_live_reg_retire_all(c->sched);
    if (!atomic_load_explicit(&c->gate_released, memory_order_acquire)) {
        atomic_store_explicit(&c->retired_early, true, memory_order_release);
    }
}

static void test_rs3_slab_reuse_race_and_quiesce(void) {
    void* sched = kova_sl_sched_alloc(sizeof(keel_sl_sched_layout_t), 4);
    CHECK(sched != NULL);
    keel_sl_sched_layout_t* sl = (keel_sl_sched_layout_t*)sched;

    /* Part A: verify in_flight_submits quiesces retire_all. */
    rs3_ctx_t gate = {.sched = sched};
    atomic_init(&gate.stop, false);
    atomic_init(&gate.retired_early, false);
    atomic_init(&gate.gate_released, false);
    atomic_store_explicit(&sl->in_flight_submits, 1u, memory_order_release);
    keel_os_thread_t gth;
    CHECK(keel_os_thread_start(&gth, rs3_gate_thread, &gate));
    uint64_t wait_until = keel_monotonic_now_ns() + 10u * NS_PER_MS;
    while (keel_monotonic_now_ns() < wait_until) keel_wait_spin_yield();
    atomic_store_explicit(&gate.gate_released, true, memory_order_release);
    atomic_store_explicit(&sl->in_flight_submits, 0u, memory_order_release);
    keel_os_thread_join(gth);
    CHECK(!atomic_load_explicit(&gate.retired_early, memory_order_acquire));

    /* Part B: concurrent slab alloc/recycle vs retire_all + live_reg_count (TSan torture). */
    rs3_ctx_t c = {.sched = sched};
    atomic_init(&c.stop, false);
    keel_os_thread_t rth;
    CHECK(keel_os_thread_start(&rth, rs3_retire_thread, &c));
    for (int iter = 0; iter < 5000; ++iter) {
        void* t = kova_sl_task_alloc_for_sched(sched, 256u /* KOVA_T_BYTES */);
        CHECK(t != NULL);
        kova_sl_live_reg_insert(sched, t);
        if ((iter & 1) == 0) {
            kova_sl_task_set_wait_mode(t, 1u /* ATOMIC */, 1u);
            kova_sl_task_set_wait_mode(t, 0u /* LEGACY */, 0u);
        }
        kova_sl_task_free(t);
    }
    atomic_store_explicit(&c.stop, true, memory_order_release);
    keel_os_thread_join(rth);

    kova_sl_sched_free(sched);
    printf("  [OK] R-S3 slab reuse TSan-clean + in_flight_submits quiesce\n");
}

/* ============================================================
 * A4: Striped O(1) timeout trap registry with 10,000 active timeouts
 * ============================================================ */
typedef struct {
    _Atomic int64_t trapped;
    uintptr_t scope_handle;
    void* next;
} test_trap_node_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    int calls;
} noop_frame_t;

static int32_t noop_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)ctx;
    noop_frame_t* f = (noop_frame_t*)h;
    ++f->calls;
    return KEEL_POLL_READY;
}

static int32_t noop_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static int32_t trap_boom_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)h;
    (void)ctx;
    keel_trap("a4 isolated boom");
    return KEEL_POLL_READY;
}

static int32_t trap_boom_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static void test_a4_timeout_trap_o1(void) {
    enum { N = 10000, RESUMES = 1000 };
    test_trap_node_t* nodes = calloc(N, sizeof(*nodes));
    CHECK(nodes != NULL);
    for (int i = 0; i < N; ++i) {
        int64_t sh = (int64_t)(uintptr_t)&nodes[i];
        CHECK(keel_task_timeout_trap_register(sh, sh));
    }
    CHECK(kova_sl_timeout_trap_count() == N);

    /* Measure probes for 1,000 unrelated scoped resumes (old code: ~10,000,000 probes!). */
    kova_sl_timeout_trap_probe_reset();
    keel_task_ctx_t* ctx = keel_task_ctx_create(KEEL_ASYNC_FRAME_LIMIT);
    CHECK(ctx != NULL);
    uint64_t t0 = keel_monotonic_now_ns();
    for (int i = 0; i < RESUMES; ++i) {
        uintptr_t fake_unrelated = (uintptr_t)0x10000000ULL + ((uintptr_t)i << 4);
        ctx->vthread_scope = (struct keel_vscope*)fake_unrelated;
        uint32_t fl = 0;
        noop_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &fl);
        f->calls = 0;
        keel_coro_frame_link(ctx, &f->hdr, noop_resume, noop_destroy, "a4.noop", sizeof(*f), fl);
        CHECK(keel_sl_trampoline_run(ctx) == KEEL_POLL_READY);
    }
    uint64_t elapsed_us = (keel_monotonic_now_ns() - t0) / 1000ULL;
    uint64_t probes = kova_sl_timeout_trap_probe_count();
    CHECK(probes < (uint64_t)RESUMES * 4u);

    /* Verify a REGISTERED scope still isolates its trap and sets trapped = 1. */
    int target = N / 2;
    int64_t target_scope = (int64_t)(uintptr_t)&nodes[target];
    ctx->vthread_scope = (struct keel_vscope*)(uintptr_t)target_scope;
    uint32_t fl = 0;
    noop_frame_t* bf = keel_task_frame_alloc(ctx, sizeof(*bf), &fl);
    bf->calls = 0;
    keel_coro_frame_link(ctx, &bf->hdr, trap_boom_resume, trap_boom_destroy, "a4.boom", sizeof(*bf), fl);
    CHECK(keel_sl_trampoline_run(ctx) == KEEL_POLL_READY);
    CHECK(atomic_load_explicit(&nodes[target].trapped, memory_order_acquire) == 1);

    ctx->vthread_scope = NULL;
    keel_task_ctx_free(ctx);

    for (int i = 0; i < N; ++i) {
        keel_task_timeout_trap_unregister((int64_t)(uintptr_t)&nodes[i]);
    }
    CHECK(kova_sl_timeout_trap_count() == 0u);
    free(nodes);
    printf("  [OK] A4 10k timeouts: %d unrelated resumes used %" PRIu64 " probes (%" PRIu64 " us)\n",
           RESUMES, probes, elapsed_us);
}

/* ============================================================
 * A5: Timer wheel skips min recompute on budget_hit (16,384 burst)
 * ============================================================ */
static _Atomic uint64_t g_a5_fired;
static void a5_fire_cb(kova_tw_entry_t* e, void* arg) {
    (void)e;
    (void)arg;
    atomic_fetch_add_explicit(&g_a5_fired, 1u, memory_order_relaxed);
}

static void test_a5_timer_wheel_burst(void) {
    enum { N = 16384 };
    kova_timer_wheel_t* tw = aligned_alloc(64, sizeof(*tw));
    CHECK(tw != NULL);
    uint64_t base = 1000u * NS_PER_MS;
    CHECK(kova_timer_wheel_init(tw, base));

    kova_tw_entry_t* entries = calloc(N, sizeof(*entries));
    CHECK(entries != NULL);
    atomic_store_explicit(&g_a5_fired, 0u, memory_order_relaxed);

    uint64_t due = base + 10u * NS_PER_MS;
    for (int i = 0; i < N; ++i) {
        entries[i].on_fire = a5_fire_cb;
        kova_timer_wheel_insert_owner(tw, &entries[i], due, base);
    }

    size_t turns = 0;
    size_t total = 0;
    bool more_due = false;
    do {
        total += kova_timer_wheel_tick_budgeted(tw, due, KOVA_TW_MAX_BATCHES_PER_TICK, &more_due);
        ++turns;
        CHECK(turns <= 256);
    } while (more_due);

    CHECK(total == N);
    CHECK(atomic_load_explicit(&g_a5_fired, memory_order_relaxed) == N);
    size_t expected_turns = N / (KOVA_TW_WAKE_BATCH_CAP * KOVA_TW_MAX_BATCHES_PER_TICK);
    CHECK(turns == expected_turns || turns == expected_turns + 1u);
    CHECK(tw->min_recompute_calls == 1u);
    CHECK(tw->min_scan_visits == 0u);
    CHECK(kova_timer_wheel_next_deadline(tw) == UINT64_MAX);
    uint64_t burst_recomputes = tw->min_recompute_calls;
    uint64_t burst_visits = tw->min_scan_visits;

    /* Mixed-slot test: surviving future slot must keep exact min with 0 scans of untouched slot. */
    uint64_t future1 = due + 50u * NS_PER_MS;
    uint64_t future2 = due + 80u * NS_PER_MS;
    kova_tw_entry_t f1 = {.on_fire = a5_fire_cb};
    kova_tw_entry_t f2 = {.on_fire = a5_fire_cb};
    kova_timer_wheel_insert_owner(tw, &entries[0], due, due);
    kova_timer_wheel_insert_owner(tw, &f1, future1, due);
    kova_timer_wheel_insert_owner(tw, &f2, future2, due);
    tw->min_scan_visits = 0u;
    CHECK(kova_timer_wheel_tick_budgeted(tw, due, KOVA_TW_MAX_BATCHES_PER_TICK, &more_due) == 1u);
    CHECK(!more_due);
    CHECK(kova_timer_wheel_next_deadline(tw) == future1);
    CHECK(tw->min_scan_visits == 0u);

    kova_timer_wheel_destroy(tw);
    free(entries);
    free(tw);
    printf("  [OK] A5 16,384 burst: %zu turns, min_recompute_calls=%" PRIu64 ", min_scan_visits=%" PRIu64 "\n",
           turns, burst_recomputes, burst_visits);
}

/* ============================================================
 * A6: Sharded diag counters parity + ABI compat with kova_sl_stat_storage()
 * ============================================================ */
static void a6_worker_fn(void* arg) {
    (void)arg;
    for (int i = 0; i < 100000; ++i) {
        kova_sl_stat_add(0, 1);
        kova_sl_stat_add(1, 2);
        kova_sl_inline_frame_record(true, false);
        kova_sl_inline_frame_record(true, true);
    }
}

static void test_a6_sharded_counters(void) {
    kova_sl_stat_reset_all();
    kova_sl_slab_stats_reset();

    enum { T = 8 };
    keel_os_thread_t threads[T];
    for (int i = 0; i < T; ++i) {
        CHECK(keel_os_thread_start(&threads[i], a6_worker_fn, NULL));
    }
    for (int i = 0; i < T; ++i) {
        keel_os_thread_join(threads[i]);
    }

    /* Direct write to legacy kova_sl_stat_storage() base pointer (shard 0) must also sum in! */
    _Atomic int64_t* raw = (_Atomic int64_t*)kova_sl_stat_storage();
    atomic_fetch_add_explicit(&raw[0], 42, memory_order_relaxed);

    int64_t all[5] = {0};
    kova_sl_stat_read_all(all);
    CHECK(all[0] == (int64_t)T * 100000 + 42);
    CHECK(all[1] == (int64_t)T * 200000);
    CHECK(kova_sl_stat_sum(0) == all[0]);
    CHECK(kova_sl_stat_sum(1) == all[1]);

    kova_sl_slab_stats_t sst;
    kova_sl_slab_stats_read(&sst);
    CHECK(sst.inline_frame_hits == (uint64_t)T * 100000u);
    CHECK(sst.inline_frame_frees == (uint64_t)T * 100000u);
    CHECK(kova_sl_inline_frame_hits() == (uint64_t)T * 100000u);
    printf("  [OK] A6 sharded diag counters exact parity across %d threads\n", T);
}

/* ============================================================
 * A7: Hierarchical idle bitmap (W=64, no 32-core cliff) + TPC accessors
 * ============================================================ */
static _Atomic uint64_t g_a7_done;
static void a7_task(void* arg) {
    (void)arg;
    atomic_fetch_add_explicit(&g_a7_done, 1u, memory_order_release);
}

static void test_a7_hierarchical_idle_and_tpc(void) {
    /* Part A: live 64-worker pool (W = 64 > 32). */
    enum { W = 64, TASKS = 512 };
    keel_ws_sched_t* pool = keel_ws_sched_create(W, 0);
    CHECK(pool != NULL);
    atomic_store_explicit(&g_a7_done, 0u, memory_order_relaxed);
    uint64_t deadline = keel_monotonic_now_ns() + 30000u * NS_PER_MS;
    for (int i = 0; i < TASKS; ++i) {
        CHECK(keel_ws_sched_spawn(pool, a7_task, NULL) == KEEL_SPAWN_OK);
        if ((i & 63) == 63) {
            while (atomic_load_explicit(&g_a7_done, memory_order_acquire) < (uint64_t)(i + 1)) {
                CHECK(keel_monotonic_now_ns() < deadline);
                keel_wait_spin_yield();
            }
        }
    }
    CHECK(keel_ws_sched_wait_idle(pool, deadline));
    CHECK(atomic_load_explicit(&g_a7_done, memory_order_acquire) == TASKS);
    CHECK(kova_sched_idle_linear_scans(&pool->ready) == 0u);
    keel_ws_sched_destroy(pool);

    /* Part B: unit test 2-level bitmap across all 4 words (W = 256) + searcher cap = 128. */
    enum { HW = 256 };
    ready_sched_t fake = {0};
    fake.num_workers = HW;
    ws_worker_t* workers = calloc(HW, sizeof(*workers));
    CHECK(workers != NULL);
    fake.workers = workers;
    for (size_t i = 0; i < HW; ++i) {
        workers[i].sched = &fake;
        workers[i].index = i;
        CHECK(kova_sched_idle_init(&workers[i]));
    }
    /* Searcher cap must be enforced at W/2 = 128 (not bypassed above 32!). */
    for (size_t i = 0; i < HW / 2; ++i) {
        CHECK(kova_sched_idle_try_search(&workers[i]));
    }
    CHECK(!kova_sched_idle_try_search(&workers[HW / 2]));
    for (size_t i = 0; i < HW / 2; ++i) {
        kova_sched_idle_stop_searching(&workers[i]);
    }
    /* Sleep boundary workers across all 4 64-bit words and wake via hierarchical bitmap. */
    size_t probes[] = {0, 31, 32, 63, 64, 127, 128, 191, 192, 255};
    size_t np = sizeof(probes) / sizeof(probes[0]);
    for (size_t k = 0; k < np; ++k) {
        (void)kova_sched_idle_prepare(&workers[probes[k]]);
        CHECK(kova_sched_idle_hier_is_sleeping(&fake, probes[k]));
    }
    CHECK(KOVA_IDLE_SLEEPING(kova_sched_idle_state_load(&fake)) == np);
    kova_sched_idle_publish(&fake, &workers[128], false);
    CHECK(!kova_sched_idle_hier_is_sleeping(&fake, 128));
    CHECK(KOVA_IDLE_SLEEPING(kova_sched_idle_state_load(&fake)) == np - 1);
    kova_sched_idle_publish(&fake, NULL, true);
    CHECK(KOVA_IDLE_SLEEPING(kova_sched_idle_state_load(&fake)) == 0);
    CHECK(kova_sched_idle_linear_scans(&fake) == 0u);
    for (size_t k = 0; k < np; ++k) {
        kova_sched_idle_cancel(&workers[probes[k]]);
    }
    for (size_t i = 0; i < HW; ++i) {
        kova_sched_idle_destroy(&workers[i]);
    }
    free(workers);

    /* Part C: TPC earliest deadline + monotonic wakeup_gen accessors. */
    keel_local_sched_t* local = keel_local_sched_create(0);
    CHECK(local != NULL);
    CHECK(keel_local_sched_next_deadline_ns(local) == 0u);
    uint64_t g0 = keel_local_sched_wakeup_gen(local);
    atomic_store_explicit(&local->ready.next_timer_ns, 5000000ULL, memory_order_release);
    atomic_store_explicit(&local->ready.sl_timer_next_ns, 3000000ULL, memory_order_release);
    CHECK(keel_local_sched_next_deadline_ns(local) == 3000000ULL);
    kova_sched_idle_publish(&local->ready, NULL, false);
    uint64_t g1 = keel_local_sched_wakeup_gen(local);
    CHECK(g1 > g0);
    keel_local_sched_destroy(local);
    printf("  [OK] A7 hierarchical idle bitmap (W=64 live + W=256 unit) + TPC accessors\n");
}

int main(void) {
    printf("=== 0.5.2 Audit Lane 6: rt_sched_core ===\n");
    test_rs1_sysmon_wheel_bypass();
    test_rs2_sync_sleep_inherited_cancel();
    test_rs3_slab_reuse_race_and_quiesce();
    test_a4_timeout_trap_o1();
    test_a5_timer_wheel_burst();
    test_a6_sharded_counters();
    test_a7_hierarchical_idle_and_tpc();
    printf("=== ALL 7 CHECKS PASSED ===\n");
    return 0;
}
