#include "rt_sched_internal.h"
#include "rt_sched_mail.h"

#include <inttypes.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

extern uintptr_t kova_ws_owner(void);
extern void kova_ws_attach(keel_ws_sched_t*, void*, void (*)(void*), uint64_t (*)(void*, uint64_t));
extern void kova_ws_detach(keel_ws_sched_t*);

#define CHECK(cond)                                                                                \
    do {                                                                                           \
        if (!(cond)) {                                                                             \
            fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);                        \
            abort();                                                                               \
        }                                                                                          \
    } while (0)

/* ============================================================
 * 1. Batch Work-Stealing: asymmetric producer/consumer + fairness
 * ============================================================ */

enum { STEAL_WORKERS = 4, STEAL_TASKS = 512 };

typedef struct {
    keel_ws_sched_t* pool;
    _Atomic uint64_t done;
    _Atomic uint64_t worker_hits[STEAL_WORKERS];
    _Atomic uint32_t seen[STEAL_TASKS];
    _Atomic bool release;
    uint32_t ids[STEAL_TASKS];
} steal_ctx_t;

static void steal_child(void* raw) {
    uint32_t* id_ptr = (uint32_t*)raw;
    steal_ctx_t* ctx = (steal_ctx_t*)((char*)id_ptr - offsetof(steal_ctx_t, ids[*id_ptr]));
    uint32_t id = *id_ptr;
    CHECK(id < STEAL_TASKS);
    CHECK(atomic_fetch_add_explicit(&ctx->seen[id], 1u, memory_order_relaxed) == 0u);
    int64_t w = keel_vthread_worker_index();
    if (w >= 0 && w < STEAL_WORKERS) {
        atomic_fetch_add_explicit(&ctx->worker_hits[w], 1u, memory_order_relaxed);
    }
    /* Tiny busy-wait so the producer fills its deque while peers steal batches. */
    uint64_t until = keel_monotonic_now_ns() + 200000ULL;
    while (keel_monotonic_now_ns() < until) {
        keel_wait_spin_pause();
    }
    atomic_fetch_add_explicit(&ctx->done, 1u, memory_order_release);
}

static void steal_producer(void* raw) {
    steal_ctx_t* ctx = (steal_ctx_t*)raw;
    /* Push a large burst from worker 0 so sibling workers steal in batches. */
    for (uint32_t i = 0; i < STEAL_TASKS; ++i) {
        ctx->ids[i] = i;
        CHECK(keel_ws_sched_spawn(ctx->pool, steal_child, &ctx->ids[i]) == KEEL_SPAWN_OK);
    }
    atomic_store_explicit(&ctx->release, true, memory_order_release);
}

static void test_batch_steal_asymmetric(void) {
    keel_ws_sched_t* pool = keel_ws_sched_create(STEAL_WORKERS, 2048);
    CHECK(pool != NULL);
    steal_ctx_t* ctx = calloc(1, sizeof(*ctx));
    CHECK(ctx != NULL);
    ctx->pool = pool;
    CHECK(keel_ws_sched_spawn(pool, steal_producer, ctx) == KEEL_SPAWN_OK);
    CHECK(keel_ws_sched_wait_idle(pool, keel_monotonic_now_ns() + 15000000000ULL));
    CHECK(atomic_load_explicit(&ctx->done, memory_order_acquire) == STEAL_TASKS);
    for (uint32_t i = 0; i < STEAL_TASKS; ++i) {
        CHECK(atomic_load_explicit(&ctx->seen[i], memory_order_relaxed) == 1u);
    }
    unsigned active_workers = 0;
    for (unsigned i = 0; i < STEAL_WORKERS; ++i) {
        if (atomic_load_explicit(&ctx->worker_hits[i], memory_order_relaxed) > 0u)
            ++active_workers;
    }
    kova_ws_batch_metrics_t m;
    kova_ws_get_batch_metrics(pool, &m);
    CHECK(m.steal_batch_calls > 0u);
    CHECK(m.steal_batch_max <= KOVA_STEAL_BATCH_MAX);
    CHECK(m.steal_batch_max > 1u);
    CHECK(m.steal_batch_items >= m.steal_batch_calls);
    CHECK(active_workers >= 3u);
    CHECK(m.poll_epochs >= STEAL_TASKS + 1u);
    printf("  [OK] batch steal: calls=%" PRIu64 " items=%" PRIu64 " max=%" PRIu64
           " active_workers=%u/%d\n",
           m.steal_batch_calls, m.steal_batch_items, m.steal_batch_max,
           active_workers, STEAL_WORKERS);
    free(ctx);
    keel_ws_sched_destroy(pool);
}

/* ============================================================
 * 2. Batch Mail Drain: stealable + pinned affinity, 0 lost/dup
 * ============================================================ */

enum { MAIL_STEALABLE_N = 96, MAIL_PINNED_N = 32 };

typedef struct {
    keel_sl_task_layout_t layout;
    _Atomic uint32_t hits;
    bool pinned;
    uint32_t id;
} mail_task_t;

typedef struct {
    keel_ws_sched_t* pool;
    ws_worker_t* owner;
    _Atomic bool owner_ready;
    _Atomic bool gate_open;
    _Atomic uint64_t stealable_done;
    _Atomic uint64_t pinned_done;
    _Atomic uint64_t total_done;
    mail_task_t stealable[MAIL_STEALABLE_N];
    mail_task_t pinned[MAIL_PINNED_N];
} mail_ctx_t;

static mail_ctx_t* g_mail_ctx;

static uint64_t mail_test_tick(void* raw, uint64_t now) {
    (void)raw;
    (void)now;
    return 0;
}

static void mail_test_poll(void* raw) {
    mail_ctx_t* ctx = g_mail_ctx;
    mail_task_t* mt = (mail_task_t*)raw;
    CHECK(atomic_fetch_add_explicit(&mt->hits, 1u, memory_order_relaxed) == 0u);
    if (mt->pinned) {
        CHECK(kova_ws_owner() == (uintptr_t)ctx->owner);
        atomic_fetch_add_explicit(&ctx->pinned_done, 1u, memory_order_release);
    } else {
        atomic_fetch_add_explicit(&ctx->stealable_done, 1u, memory_order_release);
    }
    atomic_fetch_add_explicit(&ctx->total_done, 1u, memory_order_release);
}

static void mail_hold_owner(void* raw) {
    mail_ctx_t* ctx = (mail_ctx_t*)raw;
    ctx->owner = kova_sched_active_worker();
    CHECK(ctx->owner != NULL);
    atomic_store_explicit(&ctx->owner_ready, true, memory_order_release);
    while (!atomic_load_explicit(&ctx->gate_open, memory_order_acquire)) {
        keel_wait_spin_yield();
    }
}

static void test_batch_mail_drain(void) {
    keel_ws_sched_t* pool = keel_ws_sched_create(2, 512);
    CHECK(pool != NULL);
    mail_ctx_t* ctx = calloc(1, sizeof(*ctx));
    CHECK(ctx != NULL);
    ctx->pool = pool;
    g_mail_ctx = ctx;

    kova_ws_attach(pool, ctx, mail_test_poll, mail_test_tick);
    CHECK(keel_ws_sched_spawn(pool, mail_hold_owner, ctx) == KEEL_SPAWN_OK);
    while (!atomic_load_explicit(&ctx->owner_ready, memory_order_acquire)) {
        keel_wait_spin_yield();
    }

    for (uint32_t i = 0; i < MAIL_STEALABLE_N; ++i) {
        ctx->stealable[i].id = i;
        ctx->stealable[i].pinned = false;
        atomic_init(&ctx->stealable[i].hits, 0u);
        kova_sched_mail_push(ctx->owner, KEEL_MAIL_STEALABLE, &ctx->stealable[i].layout);
    }
    for (uint32_t i = 0; i < MAIL_PINNED_N; ++i) {
        ctx->pinned[i].id = i;
        ctx->pinned[i].pinned = true;
        ctx->pinned[i].layout.run.pin = (uintptr_t)ctx->owner;
        atomic_init(&ctx->pinned[i].hits, 0u);
        kova_sched_mail_push(ctx->owner, KEEL_MAIL_PINNED, &ctx->pinned[i].layout);
    }
    /* Release owner and wake both owner and peer so batch drains race cleanly. */
    atomic_store_explicit(&ctx->gate_open, true, memory_order_release);
    kova_sched_idle_publish(&pool->ready, ctx->owner, true);

    uint64_t limit = keel_monotonic_now_ns() + 10000000000ULL;
    while (atomic_load_explicit(&ctx->total_done, memory_order_acquire) <
           (uint64_t)(MAIL_STEALABLE_N + MAIL_PINNED_N)) {
        CHECK(keel_monotonic_now_ns() < limit);
        keel_wait_spin_yield();
    }
    CHECK(keel_ws_sched_wait_idle(pool, limit));
    for (uint32_t i = 0; i < MAIL_STEALABLE_N; ++i) {
        CHECK(atomic_load_explicit(&ctx->stealable[i].hits, memory_order_relaxed) == 1u);
    }
    for (uint32_t i = 0; i < MAIL_PINNED_N; ++i) {
        CHECK(atomic_load_explicit(&ctx->pinned[i].hits, memory_order_relaxed) == 1u);
    }

    kova_ws_batch_metrics_t m;
    kova_ws_get_batch_metrics(pool, &m);
    CHECK(m.mail_drain_calls > 0u);
    CHECK(m.mail_drain_max <= KOVA_MAIL_BATCH_MAX);
    CHECK(m.mail_drain_max > 1u);
    CHECK(m.mail_drain_items >= (uint64_t)(MAIL_STEALABLE_N + MAIL_PINNED_N));
    printf("  [OK] batch mail drain: calls=%" PRIu64 " items=%" PRIu64 " max=%" PRIu64
           " (stealable=%d pinned=%d)\n",
           m.mail_drain_calls, m.mail_drain_items, m.mail_drain_max,
           MAIL_STEALABLE_N, MAIL_PINNED_N);

    kova_ws_detach(pool);
    keel_ws_sched_destroy(pool);
    g_mail_ctx = NULL;
    free(ctx);
}

/* ============================================================
 * 3. Clock-Free Ordinary Polling Toggle
 * ============================================================ */

static void test_clock_free_toggle(void) {
    kova_heartbeat_set_flight_active(false);
    kova_sl_set_stall_warn(false);
    CHECK(!kova_sl_poll_needs_clock());
    kova_sl_set_stall_warn(true);
    CHECK(kova_sl_poll_needs_clock());
    kova_sl_set_stall_warn(false);
    CHECK(!kova_sl_poll_needs_clock());
    /* P1 #6: flight-recorder/watchdog activity forces non-zero poll timestamps. */
    kova_heartbeat_set_flight_active(true);
    CHECK(kova_sl_poll_needs_clock());
    kova_heartbeat_set_flight_active(false);
    CHECK(!kova_sl_poll_needs_clock());
    printf("  [OK] clock-free poll gate toggle + flight watchdog requirement\n");
}

/* ============================================================
 * 4. Owner-Local Timer Wheel: precision, wrap, overflow, re-entry
 * ============================================================ */

typedef struct {
    kova_tw_entry_t entry;
    kova_timer_wheel_t* tw;
    uint64_t expected_deadline;
    uint64_t current_now;
    _Atomic uint32_t fired;
    _Atomic uint32_t reclaimed;
    bool reschedule;
    kova_tw_entry_t* child;
} tw_probe_t;

static uint64_t g_test_now;

static void tw_probe_fire(kova_tw_entry_t* e, void* raw) {
    (void)e;
    tw_probe_t* p = (tw_probe_t*)raw;
    CHECK(g_test_now >= p->expected_deadline);
    CHECK(atomic_fetch_add_explicit(&p->fired, 1u, memory_order_relaxed) == 0u);
    if (p->reschedule && p->child && p->tw) {
        p->reschedule = false;
        tw_probe_t* c = (tw_probe_t*)p->child->arg;
        kova_timer_wheel_insert_owner(p->tw, p->child, c->expected_deadline, g_test_now);
    }
}

static void tw_probe_reclaim(kova_tw_entry_t* e, void* raw) {
    (void)e;
    tw_probe_t* p = (tw_probe_t*)raw;
    CHECK(atomic_fetch_add_explicit(&p->reclaimed, 1u, memory_order_relaxed) == 0u);
}

static void test_timer_wheel_exact_wrap_overflow(void) {
    kova_timer_wheel_t* tw = keel_task_aligned_alloc(sizeof(*tw));
    CHECK(tw != NULL && ((uintptr_t)tw & 63u) == 0u);
    memset(tw, 0, sizeof(*tw));
    const uint64_t base = 10000000ULL; /* 10 ms */
    CHECK(kova_timer_wheel_init(tw, base));
    CHECK(kova_timer_wheel_next_deadline(tw) == UINT64_MAX);

    /* A. Boundary timer at exact horizon (base + 256ms) routes safely without slot aliasing. */
    tw_probe_t same_slot;
    memset(&same_slot, 0, sizeof(same_slot));
    same_slot.expected_deadline = base + KOVA_TW_HORIZON_NS;
    same_slot.entry.on_fire = tw_probe_fire;
    same_slot.entry.on_reclaim = tw_probe_reclaim;
    same_slot.entry.arg = &same_slot;
    kova_timer_wheel_insert_owner(tw, &same_slot.entry, same_slot.expected_deadline, base);
    CHECK(atomic_load(&same_slot.fired) == 0u);
    g_test_now = same_slot.expected_deadline - 1ULL;
    CHECK(kova_timer_wheel_tick(tw, g_test_now) == 0u);
    g_test_now = same_slot.expected_deadline;
    CHECK(kova_timer_wheel_tick(tw, g_test_now) == 1u);
    CHECK(atomic_load(&same_slot.reclaimed) == 1u);
    CHECK(tw->count == 0u && kova_timer_wheel_next_deadline(tw) == UINT64_MAX);
    CHECK(kova_timer_wheel_init(tw, base));

    /* A2. Exact precision across all 256 slots (including sub-ms offsets):
     * never fire early; fire at actionable ceil tick boundary. */
    enum { EXACT_N = 256 };
    tw_probe_t exact[EXACT_N];
    memset(exact, 0, sizeof(exact));
    for (unsigned i = 0; i < EXACT_N; ++i) {
        uint64_t d = base + (uint64_t)(i + 1u) * KOVA_TW_TICK_NS - (i & 1u ? 500000ULL : 123ULL);
        if (d <= base) d = base + 1ULL;
        exact[i].expected_deadline = d;
        exact[i].entry.on_fire = tw_probe_fire;
        exact[i].entry.on_reclaim = tw_probe_reclaim;
        exact[i].entry.arg = &exact[i];
        kova_timer_wheel_insert_owner(tw, &exact[i].entry, d, base);
    }

    /* Must NOT fire even 1 ns early! */
    for (unsigned i = 0; i < EXACT_N; ++i) {
        g_test_now = exact[i].expected_deadline - 1ULL;
        size_t n = kova_timer_wheel_tick(tw, g_test_now);
        CHECK(n == 0u);
        CHECK(atomic_load(&exact[i].fired) == 0u);
        uint64_t q = exact[i].expected_deadline / KOVA_TW_TICK_NS;
        uint64_t r = exact[i].expected_deadline % KOVA_TW_TICK_NS;
        uint64_t boundary = (r ? q + 1ULL : q) * KOVA_TW_TICK_NS;
        g_test_now = boundary;
        n = kova_timer_wheel_tick(tw, g_test_now);
        CHECK(n == 1u);
        CHECK(atomic_load(&exact[i].fired) == 1u);
        CHECK(atomic_load(&exact[i].reclaimed) == 1u);
    }
    CHECK(tw->count == 0u && kova_timer_wheel_next_deadline(tw) == UINT64_MAX);

    /* B. Already-elapsed timer fires immediately on next tick. */
    tw_probe_t past;
    memset(&past, 0, sizeof(past));
    past.expected_deadline = base - 5000000ULL;
    past.entry.on_fire = tw_probe_fire;
    past.entry.on_reclaim = tw_probe_reclaim;
    past.entry.arg = &past;
    g_test_now = base + 300000000ULL;
    kova_timer_wheel_insert_owner(tw, &past.entry, past.expected_deadline, g_test_now);
    CHECK(kova_timer_wheel_tick(tw, g_test_now) == 1u);
    CHECK(atomic_load(&past.fired) == 1u && atomic_load(&past.reclaimed) == 1u);

    /* C. Multi-wheel wrap jump (7+ full wraps) & far-future overflow heap (>256ms). */
    enum { FAR_N = 512 };
    tw_probe_t* far = calloc(FAR_N, sizeof(*far));
    CHECK(far != NULL);
    for (unsigned i = 0; i < FAR_N; ++i) {
        uint64_t d = g_test_now + KOVA_TW_HORIZON_NS + (uint64_t)(i + 1u) * 50000000ULL;
        far[i].expected_deadline = d;
        far[i].entry.on_fire = tw_probe_fire;
        far[i].entry.on_reclaim = tw_probe_reclaim;
        far[i].entry.arg = &far[i];
        kova_timer_wheel_insert_owner(tw, &far[i].entry, d, g_test_now);
    }
    CHECK(tw->overflow_count == FAR_N && tw->count == 0u);
    CHECK(kova_timer_wheel_next_deadline(tw) == far[0].expected_deadline);
    /* Advance halfway: exact first half fires, second half stays in overflow. */
    g_test_now = far[FAR_N / 2 - 1].expected_deadline;
    CHECK(kova_timer_wheel_tick(tw, g_test_now) == FAR_N / 2);
    CHECK(tw->overflow_count == FAR_N / 2);
    /* Advance past all remaining far timers. */
    g_test_now = far[FAR_N - 1].expected_deadline + 1000000000ULL;
    CHECK(kova_timer_wheel_tick(tw, g_test_now) == FAR_N / 2);
    CHECK(tw->overflow_count == 0u && kova_timer_wheel_next_deadline(tw) == UINT64_MAX);
    for (unsigned i = 0; i < FAR_N; ++i) {
        CHECK(atomic_load(&far[i].fired) == 1u && atomic_load(&far[i].reclaimed) == 1u);
    }
    free(far);

    /* D. Re-entrant on_fire rescheduling. */
    tw_probe_t parent, child;
    memset(&parent, 0, sizeof(parent));
    memset(&child, 0, sizeof(child));
    child.expected_deadline = g_test_now + 5000000ULL;
    child.entry.on_fire = tw_probe_fire;
    child.entry.on_reclaim = tw_probe_reclaim;
    child.entry.arg = &child;
    parent.expected_deadline = g_test_now + 1000000ULL;
    parent.entry.on_fire = tw_probe_fire;
    parent.entry.on_reclaim = tw_probe_reclaim;
    parent.entry.arg = &parent;
    parent.tw = tw;
    parent.reschedule = true;
    parent.child = &child.entry;
    kova_timer_wheel_insert_owner(tw, &parent.entry, parent.expected_deadline, g_test_now);
    g_test_now = parent.expected_deadline;
    CHECK(kova_timer_wheel_tick(tw, g_test_now) == 1u);
    CHECK(atomic_load(&child.fired) == 0u);
    g_test_now = child.expected_deadline;
    CHECK(kova_timer_wheel_tick(tw, g_test_now) == 1u);
    CHECK(atomic_load(&child.fired) == 1u && atomic_load(&child.reclaimed) == 1u);

    kova_timer_wheel_destroy(tw);
    keel_task_aligned_free(tw);
    printf("  [OK] timer wheel: exact precision, multi-wrap, overflow (%d), re-entry\n", FAR_N);
}

/* ============================================================
 * 4b. P1 #2: Stale remote_min_ns reconciliation on empty inbox
 * ============================================================ */

static void test_timer_wheel_stale_remote_min(void) {
    kova_timer_wheel_t* tw = keel_task_aligned_alloc(sizeof(*tw));
    CHECK(tw != NULL && ((uintptr_t)tw & 63u) == 0u);
    memset(tw, 0, sizeof(*tw));
    const uint64_t base = 50000000ULL;
    CHECK(kova_timer_wheel_init(tw, base));

    /* Simulate a delayed stale remote_min_ns update with an empty remote_head. */
    atomic_store_explicit(&tw->remote_min_ns, base - 1000000ULL, memory_order_release);
    CHECK(atomic_load_explicit(&tw->remote_head, memory_order_acquire) == NULL);
    CHECK(kova_timer_wheel_next_deadline(tw) == base - 1000000ULL);
    /* A single tick must reconcile remote_min_ns back to UINT64_MAX. */
    CHECK(kova_timer_wheel_tick(tw, base) == 0u);
    CHECK(kova_timer_wheel_next_deadline(tw) == UINT64_MAX);
    CHECK(atomic_load_explicit(&tw->remote_min_ns, memory_order_acquire) == UINT64_MAX);

    kova_timer_wheel_destroy(tw);
    keel_task_aligned_free(tw);
    printf("  [OK] timer wheel: stale remote_min_ns reconciled to UINT64_MAX\n");
}

/* ============================================================
 * 4c. P1 #4: Batched mail redistribution starvation freedom
 * ============================================================ */

typedef struct {
    keel_ws_sched_t* pool;
    ws_worker_t* owner;
    _Atomic bool owner_ready;
    _Atomic bool start_work;
    _Atomic bool b_ran;
    _Atomic uint32_t c_yields;
    _Atomic uint32_t mail_seq;
    _Atomic uint32_t mail_done;
    keel_sl_task_layout_t a, b, c;
    keel_sl_task_layout_t extra_mail[64];
} starve_ctx_t;

static starve_ctx_t* g_starve_ctx;

static uint64_t starve_tick(void* raw, uint64_t now) {
    (void)raw;
    (void)now;
    return 0;
}

static void starve_poll(void* raw) {
    starve_ctx_t* ctx = g_starve_ctx;
    keel_sl_task_layout_t* task = (keel_sl_task_layout_t*)raw;
    if (task == &ctx->b) {
        atomic_store_explicit(&ctx->b_ran, true, memory_order_release);
        return;
    }
    if (task == &ctx->c) {
        /* While B has not yet run, C keeps self-yielding onto the bottom AND
         * pushing fresh stealable mail so mailbox is perpetually non-empty. */
        if (!atomic_load_explicit(&ctx->b_ran, memory_order_acquire) &&
            atomic_fetch_add_explicit(&ctx->c_yields, 1u, memory_order_relaxed) < 256u) {
            uint32_t idx = atomic_fetch_add_explicit(&ctx->mail_seq, 1u, memory_order_relaxed);
            if (idx < 64u) {
                kova_sched_mail_push(ctx->owner, KEEL_MAIL_STEALABLE, &ctx->extra_mail[idx]);
            }
            CHECK(kova_sched_deque_push(&ctx->owner->deque, (uintptr_t)sl_item(&ctx->c)));
        }
        return;
    }
    if (task == &ctx->a) {
        /* A executes first; B and C were already redistributed onto deque! */
        return;
    }
    atomic_fetch_add_explicit(&ctx->mail_done, 1u, memory_order_release);
}

static void starve_hold(void* raw) {
    starve_ctx_t* ctx = (starve_ctx_t*)raw;
    ctx->owner = kova_sched_active_worker();
    CHECK(ctx->owner != NULL);
    atomic_store_explicit(&ctx->owner_ready, true, memory_order_release);
    while (!atomic_load_explicit(&ctx->start_work, memory_order_acquire)) {
        keel_wait_spin_yield();
    }
}

static void test_mail_redistribution_no_starvation(void) {
    keel_ws_sched_t* pool = keel_ws_sched_create(1, 256);
    CHECK(pool != NULL);
    starve_ctx_t* ctx = calloc(1, sizeof(*ctx));
    CHECK(ctx != NULL);
    ctx->pool = pool;
    g_starve_ctx = ctx;

    kova_ws_attach(pool, ctx, starve_poll, starve_tick);
    CHECK(keel_ws_sched_spawn(pool, starve_hold, ctx) == KEEL_SPAWN_OK);
    while (!atomic_load_explicit(&ctx->owner_ready, memory_order_acquire)) {
        keel_wait_spin_yield();
    }

    /* Enqueue A, B, C into stealable mailbox so one batch drain redistributes
     * B (older, top) then C (newer, bottom) onto the single worker's deque. */
    kova_sched_mail_push(ctx->owner, KEEL_MAIL_STEALABLE, &ctx->a);
    kova_sched_mail_push(ctx->owner, KEEL_MAIL_STEALABLE, &ctx->b);
    kova_sched_mail_push(ctx->owner, KEEL_MAIL_STEALABLE, &ctx->c);
    atomic_store_explicit(&ctx->start_work, true, memory_order_release);
    kova_sched_idle_publish(&pool->ready, ctx->owner, true);

    uint64_t limit = keel_monotonic_now_ns() + 5000000000ULL;
    while (!atomic_load_explicit(&ctx->b_ran, memory_order_acquire)) {
        CHECK(keel_monotonic_now_ns() < limit);
        keel_wait_spin_yield();
    }
    CHECK(atomic_load_explicit(&ctx->c_yields, memory_order_relaxed) <= 32u);
    /* Wait for any in-flight extra mail queued before B ran. */
    uint32_t queued = atomic_load_explicit(&ctx->mail_seq, memory_order_acquire);
    if (queued > 64u) queued = 64u;
    while (atomic_load_explicit(&ctx->mail_done, memory_order_acquire) < queued) {
        CHECK(keel_monotonic_now_ns() < limit);
        keel_wait_spin_yield();
    }
    CHECK(keel_ws_sched_wait_idle(pool, limit));
    kova_ws_detach(pool);
    keel_ws_sched_destroy(pool);
    g_starve_ctx = NULL;
    printf("  [OK] mail redistribution fairness: B ran after %" PRIu32 " C-yields (mail=%" PRIu32 ")\n",
           atomic_load(&ctx->c_yields), queued);
    free(ctx);
}

/* ============================================================
 * 4d. P1 #1: Production stackless short-duration timer wheel E2E
 * ============================================================ */

typedef struct {
    keel_sl_sched_t* sched;
    _Atomic uint64_t done;
    _Atomic uint64_t woke_early;
    _Atomic uint64_t slept_ok;
} sl_tw_e2e_ctx_t;

typedef struct {
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    sl_tw_e2e_ctx_t* ctx;
    keel_sl_task_layout_t* task;
    uint64_t deadline_ns;
    int step;
    bool cancel_early;
    bool destroyed;
} sl_tw_probe_t;

static void sl_tw_resume(void* raw) {
    sl_tw_probe_t* p = (sl_tw_probe_t*)raw;
    if (p->step == 0) {
        keel_task_ctx_t* tctx = keel_sl_current_ctx();
        p->task = tctx->sched_task_view;
        p->step = 1;
        /* Sleep 10..40 ms (inside [1 ms, 256 ms] wheel horizon). */
        uint64_t now = keel_monotonic_now_ns();
        p->deadline_ns = now + (p->cancel_early ? 180000000ULL : 12000000ULL);
        keel_sl_park_commit(tctx, KEEL_SL_PARK_TIMER, p->deadline_ns, NULL, NULL);
        return;
    }
    if (!p->cancel_early) {
        CHECK(keel_monotonic_now_ns() >= p->deadline_ns);
        atomic_fetch_add_explicit(&p->ctx->slept_ok, 1u, memory_order_relaxed);
    } else {
        atomic_fetch_add_explicit(&p->ctx->woke_early, 1u, memory_order_relaxed);
    }
    p->resume = NULL;
}

static void sl_tw_destroy(void* raw) {
    sl_tw_probe_t* p = (sl_tw_probe_t*)raw;
    p->destroyed = true;
    atomic_fetch_add_explicit(&p->ctx->done, 1u, memory_order_release);
}

static void* sl_tw_entry(void* raw) { return raw; }

static void test_stackless_prod_timer_wheel(void) {
    kova_sl_tw_stats_reset();
    keel_sl_sched_t* s = keel_sl_sched_create(4, 128);
    CHECK(s != NULL);
    sl_tw_e2e_ctx_t ctx = {.sched = s};
    enum { SLEEP_N = 16, CANCEL_N = 16, TOTAL = SLEEP_N + CANCEL_N };
    sl_tw_probe_t probes[TOTAL];
    memset(probes, 0, sizeof(probes));
    for (unsigned i = 0; i < TOTAL; ++i) {
        probes[i] = (sl_tw_probe_t){
            .resume = sl_tw_resume,
            .destroy = sl_tw_destroy,
            .ctx = &ctx,
            .cancel_early = (i >= SLEEP_N),
        };
        CHECK(keel_sl_sched_spawn(s, sl_tw_entry, &probes[i]) == 0);
    }

    /* Wait for cancel-early tasks to arm on the worker wheel, then cancel via
     * destroy (proving immediate task recycle + zero UAF + zero 180ms wait). */
    uint64_t armed_deadline = keel_monotonic_now_ns() + 2000000000ULL;
    uint64_t armed = 0, fired = 0, canceled = 0;
    while (armed < TOTAL && keel_monotonic_now_ns() < armed_deadline) {
        kova_sl_tw_stats_read(&armed, &fired, &canceled);
        keel_wait_spin_yield();
    }
    CHECK(armed >= SLEEP_N);

    /* Wait for the SLEEP_N normal wheel timers to expire cleanly. */
    uint64_t sleep_deadline = keel_monotonic_now_ns() + 5000000000ULL;
    while (atomic_load_explicit(&ctx.slept_ok, memory_order_acquire) < SLEEP_N) {
        CHECK(keel_monotonic_now_ns() < sleep_deadline);
        keel_wait_spin_yield();
    }

    /* Destroy scheduler while CANCEL_N long-ish (180ms) wheel timers are armed. */
    uint64_t destroy_start = keel_monotonic_now_ns();
    keel_sl_sched_destroy(s);
    uint64_t destroy_elapsed = keel_monotonic_now_ns() - destroy_start;

    kova_sl_tw_stats_read(&armed, &fired, &canceled);
    CHECK(armed > 0u && fired >= SLEEP_N);
    CHECK(atomic_load(&ctx.done) == TOTAL);
    CHECK(destroy_elapsed < 150000000ULL);
    for (unsigned i = 0; i < TOTAL; ++i) CHECK(probes[i].destroyed);
    printf("  [OK] prod stackless timer wheel: armed=%" PRIu64 " fired=%" PRIu64
           " canceled=%" PRIu64 " destroy_ms=%" PRIu64 "\n",
           armed, fired, canceled, destroy_elapsed / 1000000ULL);
}

/* ============================================================
 * 4e. R2 P1 #2: Single task performing multiple consecutive wheel sleeps
 * ============================================================ */

enum { REPEAT_SLEEPS = 5 };

typedef struct {
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    int sleeps_done;
    uint64_t deadline_ns;
    _Atomic bool finished;
    bool destroyed;
} repeat_sleep_probe_t;

static void repeat_sleep_resume(void* raw) {
    repeat_sleep_probe_t* p = (repeat_sleep_probe_t*)raw;
    if (p->sleeps_done > 0) {
        CHECK(keel_monotonic_now_ns() >= p->deadline_ns);
    }
    if (p->sleeps_done < REPEAT_SLEEPS) {
        keel_task_ctx_t* tctx = keel_sl_current_ctx();
        ++p->sleeps_done;
        p->deadline_ns = keel_monotonic_now_ns() + 5000000ULL;
        keel_sl_park_commit(tctx, KEEL_SL_PARK_TIMER, p->deadline_ns, NULL, NULL);
        return;
    }
    p->resume = NULL;
}

static void repeat_sleep_destroy(void* raw) {
    repeat_sleep_probe_t* p = (repeat_sleep_probe_t*)raw;
    p->destroyed = true;
    atomic_store_explicit(&p->finished, true, memory_order_release);
}

static void test_stackless_repeated_wheel_sleeps(void) {
    kova_sl_tw_stats_reset();
    keel_sl_sched_t* s = keel_sl_sched_create(2, 16);
    CHECK(s != NULL);
    repeat_sleep_probe_t probe = {
        .resume = repeat_sleep_resume,
        .destroy = repeat_sleep_destroy,
    };
    CHECK(keel_sl_sched_spawn(s, sl_tw_entry, &probe) == 0);
    uint64_t limit = keel_monotonic_now_ns() + 5000000000ULL;
    while (!atomic_load_explicit(&probe.finished, memory_order_acquire)) {
        CHECK(keel_monotonic_now_ns() < limit);
        keel_wait_spin_yield();
    }
    keel_sl_sched_destroy(s);
    uint64_t armed = 0, fired = 0, canceled = 0;
    kova_sl_tw_stats_read(&armed, &fired, &canceled);
    CHECK(probe.destroyed && probe.sleeps_done == REPEAT_SLEEPS);
    CHECK(armed == REPEAT_SLEEPS && fired == REPEAT_SLEEPS && canceled == 0u);
    printf("  [OK] repeated single-task wheel sleeps: armed=%" PRIu64 " fired=%" PRIu64 "\n",
           armed, fired);
}

/* ============================================================
 * 4f. R2 P1 #3: Direct handoffs (run_next) + fresh mail cannot starve deque
 * ============================================================ */

typedef struct {
    keel_ws_sched_t* pool;
    ws_worker_t* owner;
    _Atomic bool owner_ready;
    _Atomic bool start;
    _Atomic bool older_ran;
    _Atomic uint32_t handoffs;
    _Atomic uint32_t mail_seq;
    _Atomic uint32_t mail_done;
    keel_sl_task_layout_t older;
    keel_sl_task_layout_t handoff;
    keel_sl_task_layout_t fresh_mail[64];
} handoff_ctx_t;

static handoff_ctx_t* g_handoff_ctx;

static void handoff_poll(void* raw) {
    handoff_ctx_t* ctx = g_handoff_ctx;
    keel_sl_task_layout_t* t = (keel_sl_task_layout_t*)raw;
    if (t == &ctx->older) {
        atomic_store_explicit(&ctx->older_ran, true, memory_order_release);
        return;
    }
    if (t == &ctx->handoff) {
        /* Keep driving direct run_next handoffs + fresh mail until BOTH the
         * older deque task AND at least one mailbox task have executed! */
        if ((!atomic_load_explicit(&ctx->older_ran, memory_order_acquire) ||
             atomic_load_explicit(&ctx->mail_done, memory_order_acquire) == 0u) &&
            atomic_fetch_add_explicit(&ctx->handoffs, 1u, memory_order_relaxed) < 256u) {
            uint32_t idx = atomic_fetch_add_explicit(&ctx->mail_seq, 1u, memory_order_relaxed);
            if (idx < 64u) {
                kova_sched_mail_push(ctx->owner, KEEL_MAIL_STEALABLE, &ctx->fresh_mail[idx]);
            }
            /* Direct wake-handoff into owner->run_next! */
            ready_task_t* empty = NULL;
            if (!atomic_compare_exchange_strong_explicit(&ctx->owner->run_next, &empty,
                                                         sl_item(&ctx->handoff),
                                                         memory_order_release,
                                                         memory_order_relaxed)) {
                CHECK(kova_sched_deque_push(&ctx->owner->deque, (uintptr_t)sl_item(&ctx->handoff)));
            }
        }
        return;
    }
    atomic_fetch_add_explicit(&ctx->mail_done, 1u, memory_order_release);
}

static void handoff_hold(void* raw) {
    handoff_ctx_t* ctx = (handoff_ctx_t*)raw;
    ctx->owner = kova_sched_active_worker();
    CHECK(ctx->owner != NULL);
    /* Align residue to 9 (Astra R2 exact trigger) before seeding! */
    ctx->owner->pops = 9u;
    CHECK(kova_sched_deque_push(&ctx->owner->deque, (uintptr_t)sl_item(&ctx->older)));
    atomic_store_explicit(&ctx->owner->run_next, sl_item(&ctx->handoff), memory_order_release);
    atomic_store_explicit(&ctx->owner_ready, true, memory_order_release);
    while (!atomic_load_explicit(&ctx->start, memory_order_acquire)) {
        keel_wait_spin_yield();
    }
}

static void test_direct_handoff_no_starvation(void) {
    keel_ws_sched_t* pool = keel_ws_sched_create(1, 256);
    CHECK(pool != NULL);
    handoff_ctx_t* ctx = calloc(1, sizeof(*ctx));
    CHECK(ctx != NULL);
    ctx->pool = pool;
    g_handoff_ctx = ctx;

    kova_ws_attach(pool, ctx, handoff_poll, starve_tick);
    CHECK(keel_ws_sched_spawn(pool, handoff_hold, ctx) == KEEL_SPAWN_OK);
    while (!atomic_load_explicit(&ctx->owner_ready, memory_order_acquire)) {
        keel_wait_spin_yield();
    }
    atomic_store_explicit(&ctx->start, true, memory_order_release);
    kova_sched_idle_publish(&pool->ready, ctx->owner, true);

    uint64_t limit = keel_monotonic_now_ns() + 5000000000ULL;
    while (!atomic_load_explicit(&ctx->older_ran, memory_order_acquire) ||
           atomic_load_explicit(&ctx->mail_done, memory_order_acquire) == 0u) {
        CHECK(keel_monotonic_now_ns() < limit);
        keel_wait_spin_yield();
    }
    CHECK(atomic_load_explicit(&ctx->handoffs, memory_order_relaxed) <= 32u);
    CHECK(atomic_load_explicit(&ctx->mail_done, memory_order_acquire) > 0u);
    uint32_t queued = atomic_load_explicit(&ctx->mail_seq, memory_order_acquire);
    if (queued > 64u) queued = 64u;
    while (atomic_load_explicit(&ctx->mail_done, memory_order_acquire) < queued) {
        CHECK(keel_monotonic_now_ns() < limit);
        keel_wait_spin_yield();
    }
    CHECK(keel_ws_sched_wait_idle(pool, limit));
    kova_ws_detach(pool);
    keel_ws_sched_destroy(pool);
    g_handoff_ctx = NULL;
    printf("  [OK] direct handoff + mail fairness: older ran after %" PRIu32 " handoffs\n",
           atomic_load(&ctx->handoffs));
    free(ctx);
}

/* ============================================================
 * 5. High-Churn Cancel Storm (12,000 timers, MPSC + wait-free cancel)
 * ============================================================ */

enum {
    STORM_OWNER_N  = 4000,
    STORM_REMOTE_N = 4000,
    STORM_FAR_N    = 4000,
    STORM_TOTAL_N  = STORM_OWNER_N + STORM_REMOTE_N + STORM_FAR_N,
    STORM_PRODUCERS = 4,
};

typedef struct {
    kova_tw_entry_t entry;
    uint64_t deadline;
    _Atomic uint32_t fired;
    _Atomic uint32_t reclaimed;
    _Atomic bool canceled_won;
    _Atomic bool published;
} storm_node_t;

typedef struct {
    kova_timer_wheel_t* tw;
    storm_node_t* nodes;
    _Atomic uint64_t sim_now;
    _Atomic uint64_t total_fired;
    _Atomic uint64_t total_reclaimed;
    _Atomic bool producers_done;
} storm_ctx_t;

typedef struct {
    storm_ctx_t* ctx;
    unsigned idx;
} storm_producer_arg_t;

static void storm_fire(kova_tw_entry_t* e, void* raw) {
    (void)e;
    storm_node_t* n = (storm_node_t*)raw;
    CHECK(atomic_fetch_add_explicit(&n->fired, 1u, memory_order_relaxed) == 0u);
}

static void storm_reclaim(kova_tw_entry_t* e, void* raw) {
    (void)e;
    storm_node_t* n = (storm_node_t*)raw;
    CHECK(atomic_fetch_add_explicit(&n->reclaimed, 1u, memory_order_relaxed) == 0u);
}

static void storm_remote_producer(void* raw) {
    storm_producer_arg_t* a = (storm_producer_arg_t*)raw;
    storm_ctx_t* ctx = a->ctx;
    unsigned per = STORM_REMOTE_N / STORM_PRODUCERS;
    unsigned start = STORM_OWNER_N + a->idx * per;
    uint64_t base = atomic_load_explicit(&ctx->sim_now, memory_order_acquire);
    for (unsigned i = 0; i < per; ++i) {
        storm_node_t* n = &ctx->nodes[start + i];
        n->deadline = base + (uint64_t)((i * 37u) % 250u + 1u) * KOVA_TW_TICK_NS;
        n->entry.on_fire = storm_fire;
        n->entry.on_reclaim = storm_reclaim;
        n->entry.arg = n;
        kova_timer_wheel_insert_remote(ctx->tw, &n->entry, n->deadline);
        atomic_store_explicit(&n->published, true, memory_order_release);
    }
}

static void storm_canceler(void* raw) {
    storm_ctx_t* ctx = (storm_ctx_t*)raw;
    for (unsigned i = 0; i < STORM_TOTAL_N; ++i) {
        bool want_cancel = (i < STORM_OWNER_N + STORM_REMOTE_N) ? ((i & 1u) == 0u)
                                                                : ((i % 4u) != 0u);
        if (!want_cancel) continue;
        storm_node_t* n = &ctx->nodes[i];
        while (!atomic_load_explicit(&n->published, memory_order_acquire)) {
            keel_wait_spin_yield();
        }
        if (kova_timer_wheel_cancel(&n->entry)) {
            atomic_store_explicit(&n->canceled_won, true, memory_order_release);
        }
    }
}

static void test_timer_wheel_cancel_storm(void) {
    kova_timer_wheel_t* tw = keel_task_aligned_alloc(sizeof(*tw));
    storm_node_t* nodes = calloc(STORM_TOTAL_N, sizeof(*nodes));
    CHECK(tw != NULL && nodes != NULL && ((uintptr_t)tw & 63u) == 0u);
    memset(tw, 0, sizeof(*tw));
    const uint64_t base = 100000000ULL;
    CHECK(kova_timer_wheel_init(tw, base));

    storm_ctx_t ctx = {.tw = tw, .nodes = nodes};
    atomic_init(&ctx.sim_now, base);
    atomic_init(&ctx.total_fired, 0u);
    atomic_init(&ctx.total_reclaimed, 0u);
    atomic_init(&ctx.producers_done, false);

    keel_os_thread_t cancel_thr;
    CHECK(keel_os_thread_start(&cancel_thr, storm_canceler, &ctx));

    keel_os_thread_t producers[STORM_PRODUCERS];
    storm_producer_arg_t pargs[STORM_PRODUCERS];
    for (unsigned p = 0; p < STORM_PRODUCERS; ++p) {
        pargs[p] = (storm_producer_arg_t){.ctx = &ctx, .idx = p};
        CHECK(keel_os_thread_start(&producers[p], storm_remote_producer, &pargs[p]));
    }

    /* Insert 4,000 owner short timers + 4,000 far-future overflow timers. */
    for (unsigned i = 0; i < STORM_OWNER_N; ++i) {
        storm_node_t* n = &nodes[i];
        n->deadline = base + (uint64_t)((i * 19u) % 250u + 1u) * KOVA_TW_TICK_NS;
        n->entry.on_fire = storm_fire;
        n->entry.on_reclaim = storm_reclaim;
        n->entry.arg = n;
        kova_timer_wheel_insert_owner(tw, &n->entry, n->deadline, base);
        atomic_store_explicit(&n->published, true, memory_order_release);
    }
    for (unsigned i = 0; i < STORM_FAR_N; ++i) {
        storm_node_t* n = &nodes[STORM_OWNER_N + STORM_REMOTE_N + i];
        n->deadline = base + KOVA_TW_HORIZON_NS + (uint64_t)((i % 500u) + 1u) * 2000000ULL;
        n->entry.on_fire = storm_fire;
        n->entry.on_reclaim = storm_reclaim;
        n->entry.arg = n;
        kova_timer_wheel_insert_owner(tw, &n->entry, n->deadline, base);
        atomic_store_explicit(&n->published, true, memory_order_release);
    }

    /* P1 #3: Actively tick/fire CONCURRENTLY with producers and cancelers! */
    uint64_t max_deadline = base + KOVA_TW_HORIZON_NS + 505ULL * 2000000ULL;
    for (uint64_t now = base; now <= max_deadline; now += 2000000ULL) {
        atomic_store_explicit(&ctx.sim_now, now, memory_order_release);
        (void)kova_timer_wheel_tick(tw, now);
    }

    for (unsigned p = 0; p < STORM_PRODUCERS; ++p) keel_os_thread_join(producers[p]);
    keel_os_thread_join(cancel_thr);

    /* Final sweep to drain any remote items inserted late in the storm. */
    (void)kova_timer_wheel_tick(tw, max_deadline + 1000000000ULL);
    CHECK(tw->count == 0u && tw->overflow_count == 0u);
    CHECK(atomic_load(&tw->remote_head) == NULL);

    uint64_t fired_total = 0u, canceled_total = 0u, reclaimed_total = 0u;
    for (unsigned i = 0; i < STORM_TOTAL_N; ++i) {
        uint32_t f = atomic_load(&nodes[i].fired);
        uint32_t r = atomic_load(&nodes[i].reclaimed);
        bool cw = atomic_load(&nodes[i].canceled_won);
        uint32_t st = atomic_load(&nodes[i].entry.state);
        CHECK(r == 1u);
        CHECK((f == 1u) != cw); /* Exactly one of fire or cancel won! */
        /* P1 #3: Terminal state must match the winner (never overwritten!). */
        CHECK(st == (f == 1u ? KOVA_TW_STATE_FIRED : KOVA_TW_STATE_CANCELED));
        fired_total += f;
        canceled_total += cw ? 1u : 0u;
        reclaimed_total += r;
    }
    CHECK(reclaimed_total == STORM_TOTAL_N);
    CHECK(fired_total + canceled_total == STORM_TOTAL_N);
    printf("  [OK] cancel storm (concurrent tick): total=%d fired=%" PRIu64 " canceled=%" PRIu64
           " reclaimed=%" PRIu64 " overflow_inserts=%" PRIu64 "\n",
           STORM_TOTAL_N, fired_total, canceled_total, reclaimed_total, tw->overflow_inserts);

    kova_timer_wheel_destroy(tw);
    free(nodes);
    keel_task_aligned_free(tw);
}

/* ============================================================
 * 6. Live ws_worker Timer Wheel Integration (wake + shutdown drain)
 * ============================================================ */

enum { WS_TW_WORKERS = 4, WS_TW_ACTIVE = 32, WS_TW_CANCELED = 16, WS_TW_FAR_LEAK = 16 };

typedef struct {
    kova_tw_entry_t entry;
    uint64_t deadline;
    _Atomic uint32_t fired;
    _Atomic uint32_t reclaimed;
    _Atomic uint64_t* fired_counter;
} ws_tw_node_t;

static void ws_tw_fire(kova_tw_entry_t* e, void* raw) {
    (void)e;
    ws_tw_node_t* n = (ws_tw_node_t*)raw;
    CHECK(keel_monotonic_now_ns() >= n->deadline);
    CHECK(atomic_fetch_add_explicit(&n->fired, 1u, memory_order_relaxed) == 0u);
    if (n->fired_counter) atomic_fetch_add_explicit(n->fired_counter, 1u, memory_order_release);
}

static void ws_tw_reclaim(kova_tw_entry_t* e, void* raw) {
    (void)e;
    ws_tw_node_t* n = (ws_tw_node_t*)raw;
    CHECK(atomic_fetch_add_explicit(&n->reclaimed, 1u, memory_order_relaxed) == 0u);
}

static void test_ws_worker_timer_wheel_wake(void) {
    keel_ws_sched_t* pool = keel_ws_sched_create(WS_TW_WORKERS, 64);
    CHECK(pool != NULL);
    _Atomic uint64_t fired_count = 0;

    /* Give workers a moment to enter idle wait so remote schedule tests real wakeups. */
    uint64_t wait_idle = keel_monotonic_now_ns() + 2000000ULL;
    while (keel_monotonic_now_ns() < wait_idle) keel_wait_spin_yield();

    const uint64_t now = keel_monotonic_now_ns();
    enum { TOTAL = WS_TW_ACTIVE + WS_TW_CANCELED + WS_TW_FAR_LEAK };
    ws_tw_node_t* nodes = calloc(TOTAL, sizeof(*nodes));
    CHECK(nodes != NULL);

    for (unsigned i = 0; i < WS_TW_ACTIVE; ++i) {
        nodes[i].deadline = now + (uint64_t)(4u + (i % 20u)) * KOVA_TW_TICK_NS;
        nodes[i].fired_counter = &fired_count;
        nodes[i].entry.on_fire = ws_tw_fire;
        nodes[i].entry.on_reclaim = ws_tw_reclaim;
        nodes[i].entry.arg = &nodes[i];
        kova_ws_timer_wheel_schedule_remote(pool, i % WS_TW_WORKERS,
                                            &nodes[i].entry, nodes[i].deadline);
    }
    for (unsigned i = 0; i < WS_TW_CANCELED; ++i) {
        ws_tw_node_t* n = &nodes[WS_TW_ACTIVE + i];
        n->deadline = now + 80000000ULL;
        n->entry.on_fire = ws_tw_fire;
        n->entry.on_reclaim = ws_tw_reclaim;
        n->entry.arg = n;
        kova_ws_timer_wheel_schedule_remote(pool, i % WS_TW_WORKERS, &n->entry, n->deadline);
        CHECK(kova_timer_wheel_cancel(&n->entry));
    }
    /* Far-future timers still armed at pool destroy must be drained & reclaimed (0 leaks!). */
    for (unsigned i = 0; i < WS_TW_FAR_LEAK; ++i) {
        ws_tw_node_t* n = &nodes[WS_TW_ACTIVE + WS_TW_CANCELED + i];
        n->deadline = now + 60000000000ULL;
        n->entry.on_fire = ws_tw_fire;
        n->entry.on_reclaim = ws_tw_reclaim;
        n->entry.arg = n;
        kova_ws_timer_wheel_schedule_remote(pool, i % WS_TW_WORKERS, &n->entry, n->deadline);
    }

    uint64_t limit = keel_monotonic_now_ns() + 5000000000ULL;
    while (atomic_load_explicit(&fired_count, memory_order_acquire) < WS_TW_ACTIVE) {
        CHECK(keel_monotonic_now_ns() < limit);
        keel_wait_spin_yield();
    }

    keel_ws_sched_destroy(pool);

    for (unsigned i = 0; i < WS_TW_ACTIVE; ++i) {
        CHECK(atomic_load(&nodes[i].fired) == 1u);
        CHECK(atomic_load(&nodes[i].reclaimed) == 1u);
    }
    for (unsigned i = WS_TW_ACTIVE; i < TOTAL; ++i) {
        CHECK(atomic_load(&nodes[i].fired) == 0u);
        CHECK(atomic_load(&nodes[i].reclaimed) == 1u);
    }
    free(nodes);
    printf("  [OK] live ws worker timer wheel: fired=%d canceled=%d drained_on_shutdown=%d\n",
           WS_TW_ACTIVE, WS_TW_CANCELED, WS_TW_FAR_LEAK);
}

int main(void) {
    printf("test_vtn_batch_timer:\n");
    test_clock_free_toggle();
    test_batch_steal_asymmetric();
    test_batch_mail_drain();
    test_mail_redistribution_no_starvation();
    test_direct_handoff_no_starvation();
    test_timer_wheel_exact_wrap_overflow();
    test_timer_wheel_stale_remote_min();
    test_timer_wheel_cancel_storm();
    test_ws_worker_timer_wheel_wake();
    test_stackless_prod_timer_wheel();
    test_stackless_repeated_wheel_sleeps();
    printf("ALL test_vtn_batch_timer PASS\n");
    return 0;
}
