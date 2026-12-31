#include "rt_sched_idle.h"
#include "rt_sched_internal.h"
#include "rt_stackless_internal.h"
#include "kova/runtime/rt_stackless.h"
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

#define CHECK(x) do { \
    if (!(x)) { \
        fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #x); \
        abort(); \
    } \
} while (0)

extern keel_sl_sched_t* kova_sl_attach(keel_ws_sched_t* pool, size_t max_tasks);
extern void kova_ws_submit(keel_ws_sched_t* pool, keel_sl_task_layout_t* task, bool wake);

static void test_edf_try_steal_order(void) {
    ready_sched_t sched = {.num_workers = 2};
    ws_worker_t workers[2] = {{.sched = &sched, .index = 0}, {.sched = &sched, .index = 1}};
    sched.workers = workers;
    CHECK(kova_sched_idle_init(&workers[0]) && kova_sched_idle_init(&workers[1]));
    CHECK(kova_sched_policy_init(&sched, &(keel_sched_options_t){.flags = 1}));

    keel_sl_task_layout_t early = {.sched_deadline_ns = 10};
    keel_sl_task_layout_t late = {.sched_deadline_ns = 50};
    keel_sl_task_layout_t normal = {0};
    keel_sl_task_layout_t cleanup = {.run.destroying = 1};

    CHECK(kova_sched_edf_enqueue(&workers[0], &late));
    CHECK(kova_sched_edf_enqueue(&workers[0], &early));
    CHECK(kova_sched_edf_enqueue(&workers[0], &normal));
    CHECK(kova_sched_edf_enqueue(&workers[0], &cleanup));

    /* Owner-only take on worker 1 still sees nothing in worker 1's own EDF queue. */
    CHECK(kova_sched_edf_try_take(&workers[1]) == NULL);

    /* Cross-worker steal from victim worker 0 drains cleanup, then deadlines, then normal. */
    CHECK(kova_sched_edf_try_steal(&workers[0]) == &cleanup);
    CHECK(kova_sched_edf_try_steal(&workers[0]) == &early);
    CHECK(kova_sched_edf_try_steal(&workers[0]) == &late);
    CHECK(kova_sched_edf_try_steal(&workers[0]) == &normal);
    CHECK(kova_sched_edf_try_steal(&workers[0]) == NULL);

    kova_sched_policy_destroy(&sched);
    kova_sched_idle_destroy(&workers[1]);
    kova_sched_idle_destroy(&workers[0]);
}

static uint32_t route_all_to_worker0(void* ctx, const keel_sched_submit_view_t* view);

static void test_edf_no_duplicate_idle_publish(void) {
    keel_ws_sched_t ws = {0};
    ready_sched_t* sched = &ws.ready;
    sched->num_workers = 2;
    ws_worker_t workers[2] = {{.sched = sched, .index = 0}, {.sched = sched, .index = 1}};
    sched->workers = workers;
    CHECK(kova_sched_idle_init(&workers[0]) && kova_sched_idle_init(&workers[1]));
    keel_sched_policy_t pol = {
        .abi_version = 1,
        .struct_size = sizeof(pol),
        .choose_target = route_all_to_worker0,
    };
    CHECK(kova_sched_policy_init(sched, &(keel_sched_options_t){.flags = 1, .policy = &pol}));

    /* Simulate both workers parked in idle wait (Wave 4B packed idle_state). */
    atomic_store_explicit(&workers[0].idle->word, KOVA_IDLE_PARKED, memory_order_release);
    atomic_store_explicit(&workers[1].idle->word, KOVA_IDLE_PARKED, memory_order_release);
    workers[0].idle->in_sleep_mask = true;
    workers[1].idle->in_sleep_mask = true;
    atomic_store_explicit(&sched->idle_state,
                          (2ULL * KOVA_IDLE_SLEEP_ONE) | 0x3ULL,
                          memory_order_release);

    /* Real kova_ws_submit must enqueue on worker 0's EDF queue and emit exactly
     * ONE idle wakeup on worker 0 (zero duplicate wakeups, zero sibling wakes). */
    keel_sl_task_layout_t task = {.sched_deadline_ns = 100};
    kova_ws_submit(&ws, &task, false);
    CHECK(atomic_load_explicit(&workers[0].idle->wake_calls, memory_order_acquire) == 1);
    CHECK(atomic_load_explicit(&workers[1].idle->wake_calls, memory_order_acquire) == 0);

    CHECK(kova_sched_edf_try_take(&workers[0]) == &task);
    kova_sched_policy_destroy(sched);
    kova_sched_idle_destroy(&workers[1]);
    kova_sched_idle_destroy(&workers[0]);
}

typedef struct {
    keel_ws_sched_t* pool;
    _Atomic int blocker_entered;
    _Atomic int edf_task_ran;
    _Atomic int64_t blocker_worker;
    _Atomic int64_t stealee_worker;
} edf_steal_sync_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    edf_steal_sync_t* sync;
} edf_frame_t;

static _Atomic uint32_t g_edf_route_target;

static uint32_t route_all_to_worker0(void* ctx, const keel_sched_submit_view_t* view) {
    (void)ctx;
    (void)view;
    return 0u;
}

static uint32_t route_to_dynamic_target(void* ctx, const keel_sched_submit_view_t* view) {
    (void)ctx;
    (void)view;
    return atomic_load_explicit(&g_edf_route_target, memory_order_acquire);
}

static int32_t edf_blocker_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)ctx;
    edf_frame_t* f = (edf_frame_t*)h;
    atomic_store_explicit(&f->sync->blocker_worker,
                          kova_ws_physical_worker_index(f->sync->pool),
                          memory_order_release);
    atomic_store_explicit(&f->sync->blocker_entered, 1, memory_order_release);
    /* Hold worker 0 until worker 1 steals and runs the EDF task queued on worker 0. */
    uint64_t deadline = keel_monotonic_now_ns() + 5000000000ULL;
    while (!atomic_load_explicit(&f->sync->edf_task_ran, memory_order_acquire)) {
        CHECK(keel_monotonic_now_ns() < deadline);
        keel_carrier_yield();
    }
    return KEEL_POLL_READY;
}

static int32_t edf_stealee_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)ctx;
    edf_frame_t* f = (edf_frame_t*)h;
    atomic_store_explicit(&f->sync->stealee_worker,
                          kova_ws_physical_worker_index(f->sync->pool),
                          memory_order_release);
    atomic_store_explicit(&f->sync->edf_task_ran, 1, memory_order_release);
    return KEEL_POLL_READY;
}

static int32_t edf_noop_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)h;
    (void)ctx;
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* edf_blocker_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    edf_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(f != NULL);
    f->sync = (edf_steal_sync_t*)arg;
    keel_coro_frame_link(ctx, &f->hdr, edf_blocker_resume, edf_noop_destroy,
                         "edf_blocker", sizeof(*f), flags);
    return &f->hdr;
}

static keel_coro_frame_hdr_t* edf_stealee_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    edf_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(f != NULL);
    f->sync = (edf_steal_sync_t*)arg;
    keel_coro_frame_link(ctx, &f->hdr, edf_stealee_resume, edf_noop_destroy,
                         "edf_stealee", sizeof(*f), flags);
    return &f->hdr;
}

static void test_edf_cross_worker_steal_live(void) {
    atomic_store_explicit(&g_edf_route_target, 0u, memory_order_release);
    keel_sched_policy_t pol = {
        .abi_version = 1,
        .struct_size = sizeof(pol),
        .choose_target = route_to_dynamic_target,
    };
    keel_sched_options_t opts = {.flags = 1, .policy = &pol};
    keel_ws_sched_t* pool = kova_ws_create_with_options(2, 64, &opts);
    CHECK(pool != NULL);
    keel_sl_sched_t* sl = kova_sl_attach(pool, 64);
    CHECK(sl != NULL);

    edf_steal_sync_t sync = {
        .pool = pool,
        .blocker_worker = -1,
        .stealee_worker = -1,
    };
    /* R2 P1 #5: Wait for the blocker to start executing on its actual worker,
     * sample steals_before AFTER blocker placement, then dynamically route the
     * second EDF task onto that occupied worker so the peer worker MUST steal it. */
    CHECK(keel_sl_sched_spawn_frame(sl, edf_blocker_init, &sync, NULL) == 0);
    uint64_t deadline = keel_monotonic_now_ns() + 5000000000ULL;
    while (!atomic_load_explicit(&sync.blocker_entered, memory_order_acquire)) {
        CHECK(keel_monotonic_now_ns() < deadline);
        keel_carrier_yield();
    }
    const int64_t observed_worker = atomic_load_explicit(&sync.blocker_worker, memory_order_acquire);
    CHECK(observed_worker == 0 || observed_worker == 1);
    atomic_store_explicit(&g_edf_route_target, (uint32_t)observed_worker, memory_order_release);
    const uint64_t steals_before = keel_ws_sched_stats(pool).steal_count;

    CHECK(keel_sl_sched_spawn_frame(sl, edf_stealee_init, &sync, NULL) == 0);

    while (!atomic_load_explicit(&sync.edf_task_ran, memory_order_acquire)) {
        CHECK(keel_monotonic_now_ns() < deadline);
        keel_carrier_yield();
    }

    CHECK(keel_sl_sched_wait_idle(sl, 0) == 1);
    const int64_t sw = atomic_load_explicit(&sync.stealee_worker, memory_order_acquire);
    const uint64_t steals_after = keel_ws_sched_stats(pool).steal_count;
    CHECK(sw >= 0 && sw != observed_worker);
    CHECK(steals_after > steals_before);
    keel_sl_sched_destroy(sl);
    keel_ws_sched_destroy(pool);
}

int main(void) {
    test_edf_try_steal_order();
    test_edf_no_duplicate_idle_publish();
    test_edf_cross_worker_steal_live();
    printf("ALL test_vtn_edf_steal_m5b PASS\n");
    return 0;
}
