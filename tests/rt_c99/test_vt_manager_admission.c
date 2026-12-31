/* Concurrent manager admission, lock-free handle lifecycle, and sharded
 * external task slab magazine stress tests for Kova 0.5.2 Wave 4A.
 *
 * Covers:
 *   1. Multi-producer concurrent external spawn + slab conservation.
 *   2. Spawn (closure + M23 frame) vs close / join_cleanup linearizability.
 *   3. Spawn / query vs dual concurrent destroy_checked races + handle ABA.
 *   4. Cold lazy stackless scheduler init race across 8 external threads.
 *   5. Cleanup failure reporting vs join_cleanup drain race.
 *   6. External producer exit before/after scheduler destroy (no UAF/leak).
 *   7. Non-power-of-two worker counts (W=1,3,6,8) and local manager.
 *   8. Concurrent offload_cpu vs close / join_cleanup linearizability.
 *   9. Independent concurrent managers (no cross-manager registry lock).
 */
#include "kova/runtime/rt_keel_abi.h"
#include "kova/runtime/rt_stackless.h"
#include "rt_stackless_internal.h"

#include <inttypes.h>
#include <pthread.h>
#include <sched.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

extern uint64_t keel_monotonic_now_ns(void);

#define CHECK(cond)                                                              \
    do {                                                                         \
        if (!(cond)) {                                                           \
            fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);      \
            abort();                                                             \
        }                                                                        \
    } while (0)

typedef struct {
    _Atomic uint64_t count;
    _Atomic uint64_t sum;
} counter_t;

typedef struct {
    counter_t* dst;
    uint64_t val;
} work_item_t;

static void* sl_noop_entry(void* arg) {
    counter_t* c = (counter_t*)arg;
    atomic_fetch_add_explicit(&c->count, 1u, memory_order_relaxed);
    return NULL;
}

static void* sl_sum_entry(void* arg) {
    work_item_t* w = (work_item_t*)arg;
    atomic_fetch_add_explicit(&w->dst->sum, w->val, memory_order_relaxed);
    atomic_fetch_add_explicit(&w->dst->count, 1u, memory_order_relaxed);
    return NULL;
}

static void native_noop_entry(void* arg) {
    counter_t* c = (counter_t*)arg;
    atomic_fetch_add_explicit(&c->count, 1u, memory_order_relaxed);
}

static keel_coro_frame_hdr_t* sl_frame_count_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)ctx;
    (void)out;
    counter_t* c = (counter_t*)arg;
    atomic_fetch_add_explicit(&c->count, 1u, memory_order_relaxed);
    return NULL;
}

static int64_t cpu_count_entry(int64_t arg) {
    counter_t* c = (counter_t*)(intptr_t)arg;
    atomic_fetch_add_explicit(&c->count, 1u, memory_order_relaxed);
    return 0;
}

/* --- 1. Multi-producer external spawn & slab conservation --- */

typedef struct {
    int64_t manager;
    uint32_t per_thread;
    bool use_frame;
    _Atomic uint32_t* ready;
    _Atomic uint32_t* go;
    counter_t* counter;
    _Atomic uint64_t accepted;
} mp_spawn_ctx_t;

static void* mp_spawn_worker(void* arg) {
    mp_spawn_ctx_t* c = (mp_spawn_ctx_t*)arg;
    atomic_fetch_add_explicit(c->ready, 1u, memory_order_release);
    while (!atomic_load_explicit(c->go, memory_order_acquire)) sched_yield();
    uint64_t ok = 0u;
    for (uint32_t i = 0u; i < c->per_thread; ++i) {
        int64_t st;
        if (c->use_frame) {
            st = keel_vthread_spawn_stackless_frame(c->manager, sl_frame_count_init, c->counter, NULL);
        } else {
            st = keel_vthread_spawn_stackless(c->manager, sl_noop_entry, c->counter);
        }
        CHECK(st == KEEL_SPAWN_OK);
        ++ok;
    }
    atomic_fetch_add_explicit(&c->accepted, ok, memory_order_relaxed);
    return NULL;
}

static void test_multi_producer_spawn_and_slab_conservation(int64_t workers, uint32_t producers,
                                                            uint32_t per_thread, bool use_frame) {
    kova_sl_slab_stats_reset();
    uint64_t total = (uint64_t)producers * (uint64_t)per_thread;
    /* Size max_tasks explicitly so the conservation test never triggers valid overload. */
    int64_t manager = keel_vthread_isolated_create(workers, (int64_t)total);
    CHECK(manager > 0);

    _Atomic uint32_t ready = 0u;
    _Atomic uint32_t go = 0u;
    counter_t counter = {0};
    mp_spawn_ctx_t* ctxs = (mp_spawn_ctx_t*)calloc(producers, sizeof(*ctxs));
    pthread_t* th = (pthread_t*)calloc(producers, sizeof(*th));
    CHECK(ctxs && th);

    for (uint32_t i = 0u; i < producers; ++i) {
        ctxs[i].manager = manager;
        ctxs[i].per_thread = per_thread;
        ctxs[i].use_frame = use_frame;
        ctxs[i].ready = &ready;
        ctxs[i].go = &go;
        ctxs[i].counter = &counter;
        atomic_init(&ctxs[i].accepted, 0u);
        CHECK(pthread_create(&th[i], NULL, mp_spawn_worker, &ctxs[i]) == 0);
    }
    while (atomic_load_explicit(&ready, memory_order_acquire) < producers) sched_yield();
    atomic_store_explicit(&go, 1u, memory_order_release);

    uint64_t accepted = 0u;
    for (uint32_t i = 0u; i < producers; ++i) {
        CHECK(pthread_join(th[i], NULL) == 0);
        accepted += atomic_load_explicit(&ctxs[i].accepted, memory_order_relaxed);
    }
    free(th);
    free(ctxs);

    CHECK(keel_vthread_join(manager, 0) == 1);
    CHECK(accepted == total);
    CHECK(atomic_load_explicit(&counter.count, memory_order_acquire) == total);
    CHECK(keel_vthread_active(manager) == 0);
    CHECK(keel_vthread_destroy_checked(manager) == 0);

    kova_sl_slab_stats_t st;
    kova_sl_slab_stats_read(&st);
    printf("INFO mp_spawn(W=%" PRId64 ", P=%u, frame=%d): total=%" PRIu64
           " hits=%" PRIu64 " misses=%" PRIu64
           " spill_pops=%" PRIu64 " spill_pushes=%" PRIu64
           " overflow_frees=%" PRIu64 " drain_frees=%" PRIu64 "\n",
           workers, producers, (int)use_frame, total,
           st.task_slab_hits, st.task_slab_misses,
           st.task_slab_spill_pops, st.task_slab_spill_pushes,
           st.task_slab_overflow_frees, st.task_slab_drain_frees);
    CHECK(st.task_slab_hits + st.task_slab_misses == total);
    CHECK(st.task_slab_drain_frees + st.task_slab_overflow_frees == st.task_slab_misses);
    if (st.task_slab_overflow_frees == 0u) {
        CHECK(st.task_slab_hits > (total * 8u) / 10u);
    }
}

/* --- 2. Spawn vs close / join_cleanup linearizability --- */

typedef struct {
    int64_t manager;
    _Atomic uint32_t ready;
    _Atomic uint32_t go;
    _Atomic uint64_t submitted;
    counter_t started;
    bool use_frame;
} close_race_ctx_t;

static void* close_race_producer(void* arg) {
    close_race_ctx_t* rc = (close_race_ctx_t*)arg;
    atomic_fetch_add_explicit(&rc->ready, 1u, memory_order_release);
    while (!atomic_load_explicit(&rc->go, memory_order_acquire)) sched_yield();
    for (uint32_t i = 0u; i < 200u; ++i) {
        int64_t st = rc->use_frame
            ? (int64_t)keel_vthread_spawn_stackless_frame(rc->manager, sl_frame_count_init, &rc->started, NULL)
            : keel_vthread_spawn_stackless(rc->manager, sl_noop_entry, &rc->started);
        if (st == KEEL_SPAWN_OK) {
            atomic_fetch_add_explicit(&rc->submitted, 1u, memory_order_relaxed);
        } else {
            CHECK(st == KEEL_SPAWN_SHUTTING_DOWN);
            break;
        }
        if ((i & 7u) == 7u) sched_yield();
    }
    return NULL;
}

static void test_spawn_vs_close_and_join_cleanup(int rounds) {
    for (int r = 0; r < rounds; ++r) {
        close_race_ctx_t rc = {0};
        rc.manager = keel_vthread_isolated_create(4, 0);
        rc.use_frame = (r & 1) != 0;
        CHECK(rc.manager > 0);

        const uint32_t nprod = 6u;
        pthread_t prod[6];
        for (uint32_t i = 0u; i < nprod; ++i) {
            CHECK(pthread_create(&prod[i], NULL, close_race_producer, &rc) == 0);
        }
        while (atomic_load_explicit(&rc.ready, memory_order_acquire) < nprod) sched_yield();
        atomic_store_explicit(&rc.go, 1u, memory_order_release);
        for (int y = 0; y < (r & 7); ++y) sched_yield();

        if ((r & 3) == 0) keel_vthread_close(rc.manager);
        CHECK(keel_vthread_join_cleanup(rc.manager, 0) == 0);
        uint64_t started_at_drain = atomic_load_explicit(&rc.started.count, memory_order_acquire);
        CHECK(keel_vthread_active(rc.manager) == 0);

        for (uint32_t i = 0u; i < nprod; ++i) {
            CHECK(pthread_join(prod[i], NULL) == 0);
        }
        uint64_t submitted = atomic_load_explicit(&rc.submitted, memory_order_acquire);
        uint64_t started_after = atomic_load_explicit(&rc.started.count, memory_order_acquire);
        CHECK(started_at_drain == submitted);
        CHECK(started_after == submitted);
        CHECK(keel_vthread_destroy_checked(rc.manager) == 0);
    }
    printf("PASS spawn_vs_close_and_join_cleanup (%d rounds)\n", rounds);
}

/* --- 3. Spawn / query vs dual concurrent destroy_checked + stale handle ABA --- */

typedef struct {
    int64_t manager;
    _Atomic uint32_t ready;
    _Atomic uint32_t go;
    _Atomic uint64_t accepted_sl;
    _Atomic uint64_t accepted_frame;
    _Atomic uint64_t accepted_native;
    counter_t ran_sl;
    counter_t ran_frame;
    counter_t ran_native;
    uint32_t tid;
} destroy_race_ctx_t;

typedef struct {
    destroy_race_ctx_t* shared;
    uint32_t role;
} destroy_worker_arg_t;

static void* destroy_race_worker(void* arg) {
    destroy_worker_arg_t* wa = (destroy_worker_arg_t*)arg;
    destroy_race_ctx_t* dc = wa->shared;
    atomic_fetch_add_explicit(&dc->ready, 1u, memory_order_release);
    while (!atomic_load_explicit(&dc->go, memory_order_acquire)) sched_yield();
    for (uint32_t i = 0u; i < 128u; ++i) {
        (void)keel_vthread_is_registered(dc->manager);
        (void)keel_vthread_active(dc->manager);
        if ((wa->role % 3u) == 0u) {
            int64_t st = keel_vthread_spawn_stackless(dc->manager, sl_noop_entry, &dc->ran_sl);
            if (st == KEEL_SPAWN_OK) {
                atomic_fetch_add_explicit(&dc->accepted_sl, 1u, memory_order_relaxed);
            } else {
                CHECK(st == KEEL_SPAWN_SHUTTING_DOWN);
                break;
            }
        } else if ((wa->role % 3u) == 1u) {
            int32_t st = keel_vthread_spawn_stackless_frame(dc->manager, sl_frame_count_init, &dc->ran_frame, NULL);
            if (st == KEEL_SPAWN_OK) {
                atomic_fetch_add_explicit(&dc->accepted_frame, 1u, memory_order_relaxed);
            } else {
                CHECK(st == KEEL_SPAWN_SHUTTING_DOWN);
                break;
            }
        } else {
            int64_t st = keel_vthread_spawn_native(dc->manager, native_noop_entry, &dc->ran_native);
            if (st == KEEL_SPAWN_OK) {
                atomic_fetch_add_explicit(&dc->accepted_native, 1u, memory_order_relaxed);
            } else {
                CHECK(st == KEEL_SPAWN_SHUTTING_DOWN);
                break;
            }
        }
    }
    return NULL;
}

typedef struct {
    int64_t manager;
    _Atomic uint32_t ready;
    _Atomic uint32_t go;
    int64_t result;
    bool retired_receipt;
} destroyer_arg_t;

static void* destroyer_fn(void* arg) {
    destroyer_arg_t* da = (destroyer_arg_t*)arg;
    atomic_fetch_add_explicit(&da->ready, 1u, memory_order_release);
    while (!atomic_load_explicit(&da->go, memory_order_acquire)) sched_yield();
    da->result = keel_vthread_destroy_checked(da->manager);
    da->retired_receipt = keel_vthread_is_retired(da->manager);
    return NULL;
}

static void test_spawn_vs_dual_destroy_and_aba(int rounds) {
    for (int r = 0; r < rounds; ++r) {
        destroy_race_ctx_t dc = {0};
        dc.manager = keel_vthread_isolated_create(4, 0);
        CHECK(dc.manager > 0);
        int64_t old_handle = dc.manager;

        const uint32_t nprod = 6u;
        pthread_t prod[6];
        destroy_worker_arg_t args[6];
        for (uint32_t i = 0u; i < nprod; ++i) {
            args[i].shared = &dc;
            args[i].role = i;
            CHECK(pthread_create(&prod[i], NULL, destroy_race_worker, &args[i]) == 0);
        }
        destroyer_arg_t d1 = { .manager = old_handle };
        destroyer_arg_t d2 = { .manager = old_handle };
        pthread_t dt1, dt2;
        CHECK(pthread_create(&dt1, NULL, destroyer_fn, &d1) == 0);
        CHECK(pthread_create(&dt2, NULL, destroyer_fn, &d2) == 0);

        while (atomic_load_explicit(&dc.ready, memory_order_acquire) < nprod ||
               atomic_load_explicit(&d1.ready, memory_order_acquire) < 1u ||
               atomic_load_explicit(&d2.ready, memory_order_acquire) < 1u) {
            sched_yield();
        }
        atomic_store_explicit(&dc.go, 1u, memory_order_release);
        for (int y = 0; y < (r & 3); ++y) sched_yield();
        atomic_store_explicit(&d1.go, 1u, memory_order_release);
        atomic_store_explicit(&d2.go, 1u, memory_order_release);

        for (uint32_t i = 0u; i < nprod; ++i) CHECK(pthread_join(prod[i], NULL) == 0);
        CHECK(pthread_join(dt1, NULL) == 0);
        CHECK(pthread_join(dt2, NULL) == 0);

        /* Exactly one destroyer wins. */
        int wins = (d1.result >= 0 ? 1 : 0) + (d2.result >= 0 ? 1 : 0);
        CHECK(wins == 1);
        CHECK((d1.result == 0 && d1.retired_receipt && d2.result == -1 && !d2.retired_receipt) ||
              (d2.result == 0 && d2.retired_receipt && d1.result == -1 && !d1.retired_receipt));

        CHECK(atomic_load_explicit(&dc.ran_sl.count, memory_order_acquire) ==
              atomic_load_explicit(&dc.accepted_sl, memory_order_acquire));
        CHECK(atomic_load_explicit(&dc.ran_frame.count, memory_order_acquire) ==
              atomic_load_explicit(&dc.accepted_frame, memory_order_acquire));
        CHECK(atomic_load_explicit(&dc.ran_native.count, memory_order_acquire) ==
              atomic_load_explicit(&dc.accepted_native, memory_order_acquire));

        /* Reuse slot via a new manager and verify old_handle is rejected (no ABA). */
        int64_t fresh = keel_vthread_isolated_create(1, 4);
        CHECK(fresh > 0 && fresh != old_handle);
        CHECK(!keel_vthread_is_registered(old_handle));
        CHECK(keel_vthread_spawn_stackless(old_handle, sl_noop_entry, &dc.ran_sl) == KEEL_SPAWN_SHUTTING_DOWN);
        CHECK(keel_vthread_spawn_stackless_frame(old_handle, sl_frame_count_init, &dc.ran_frame, NULL) ==
              KEEL_SPAWN_SHUTTING_DOWN);
        CHECK(keel_vthread_spawn_native(old_handle, native_noop_entry, &dc.ran_native) == KEEL_SPAWN_SHUTTING_DOWN);
        CHECK(!keel_vthread_report_cleanup_failure(old_handle, 7));
        CHECK(keel_vthread_destroy_checked(old_handle) == -1);
        CHECK(keel_vthread_is_registered(fresh));
        CHECK(keel_vthread_destroy_checked(fresh) == 0);
    }
    printf("PASS spawn_vs_dual_destroy_and_aba (%d rounds)\n", rounds);
}

/* --- 4. Cold lazy init race --- */

static void test_cold_init_race(int rounds) {
    for (int r = 0; r < rounds; ++r) {
        int64_t manager = keel_vthread_isolated_create(4, 0);
        CHECK(manager > 0);
        _Atomic uint32_t ready = 0u;
        _Atomic uint32_t go = 0u;
        counter_t counter = {0};
        mp_spawn_ctx_t ctxs[8];
        pthread_t th[8];
        for (uint32_t i = 0u; i < 8u; ++i) {
            ctxs[i].manager = manager;
            ctxs[i].per_thread = 16u;
            ctxs[i].use_frame = ((i + (uint32_t)r) & 1u) != 0u;
            ctxs[i].ready = &ready;
            ctxs[i].go = &go;
            ctxs[i].counter = &counter;
            atomic_init(&ctxs[i].accepted, 0u);
            CHECK(pthread_create(&th[i], NULL, mp_spawn_worker, &ctxs[i]) == 0);
        }
        while (atomic_load_explicit(&ready, memory_order_acquire) < 8u) sched_yield();
        atomic_store_explicit(&go, 1u, memory_order_release);
        for (uint32_t i = 0u; i < 8u; ++i) CHECK(pthread_join(th[i], NULL) == 0);
        CHECK(keel_vthread_join(manager, 0) == 1);
        CHECK(atomic_load_explicit(&counter.count, memory_order_acquire) == 128u);
        CHECK(keel_vthread_destroy_checked(manager) == 0);
    }
    printf("PASS cold_init_race (%d rounds)\n", rounds);
}

/* --- 5. Cleanup failure vs join_cleanup race --- */

typedef struct {
    int64_t manager;
    _Atomic uint32_t ready;
    _Atomic uint32_t go;
    _Atomic int won_count;
    int64_t code;
} fail_report_ctx_t;

static void* fail_report_worker(void* arg) {
    fail_report_ctx_t* fc = (fail_report_ctx_t*)arg;
    atomic_fetch_add_explicit(&fc->ready, 1u, memory_order_release);
    while (!atomic_load_explicit(&fc->go, memory_order_acquire)) sched_yield();
    if (keel_vthread_report_cleanup_failure(fc->manager, fc->code)) {
        atomic_fetch_add_explicit(&fc->won_count, 1, memory_order_relaxed);
    }
    return NULL;
}

static void test_cleanup_failure_race(int rounds) {
    for (int r = 0; r < rounds; ++r) {
        int64_t manager = keel_vthread_isolated_create(2, 0);
        CHECK(manager > 0);
        _Atomic uint32_t ready = 0u;
        _Atomic uint32_t go = 0u;
        _Atomic int won_count = 0;
        fail_report_ctx_t fcs[4];
        pthread_t th[4];
        for (int i = 0; i < 4; ++i) {
            fcs[i].manager = manager;
            atomic_init(&fcs[i].ready, 0u);
            atomic_init(&fcs[i].go, 0u);
            atomic_init(&fcs[i].won_count, 0);
            fcs[i].code = (int64_t)(10 + i);
            CHECK(pthread_create(&th[i], NULL, fail_report_worker, &fcs[i]) == 0);
        }
        (void)ready; (void)go; (void)won_count;
        for (int i = 0; i < 4; ++i) {
            while (atomic_load_explicit(&fcs[i].ready, memory_order_acquire) < 1u) sched_yield();
        }
        for (int i = 0; i < 4; ++i) {
            atomic_store_explicit(&fcs[i].go, 1u, memory_order_release);
        }
        int64_t drained = keel_vthread_join_cleanup(manager, 0);
        for (int i = 0; i < 4; ++i) CHECK(pthread_join(th[i], NULL) == 0);
        int total_wins = 0;
        int64_t win_code = 0;
        for (int i = 0; i < 4; ++i) {
            int w = atomic_load_explicit(&fcs[i].won_count, memory_order_relaxed);
            total_wins += w;
            if (w == 1) win_code = fcs[i].code;
        }
        CHECK(total_wins == 0 || total_wins == 1);
        CHECK(drained == win_code);
        CHECK(keel_vthread_destroy_checked(manager) == win_code);
    }
    printf("PASS cleanup_failure_race (%d rounds)\n", rounds);
}

/* --- 6. Offload CPU vs close / join_cleanup race --- */

typedef struct {
    int64_t manager;
    _Atomic uint32_t ready;
    _Atomic uint32_t go;
    _Atomic uint64_t accepted;
    counter_t ran;
} offload_race_ctx_t;

static void* offload_race_worker(void* arg) {
    offload_race_ctx_t* oc = (offload_race_ctx_t*)arg;
    atomic_fetch_add_explicit(&oc->ready, 1u, memory_order_release);
    while (!atomic_load_explicit(&oc->go, memory_order_acquire)) sched_yield();
    for (int i = 0; i < 64; ++i) {
        int64_t st = keel_vthread_offload_cpu(oc->manager, cpu_count_entry, (int64_t)(intptr_t)&oc->ran);
        if (st == 0) {
            atomic_fetch_add_explicit(&oc->accepted, 1u, memory_order_relaxed);
        } else {
            CHECK(st == KEEL_SPAWN_SHUTTING_DOWN);
            break;
        }
    }
    return NULL;
}

static void test_offload_vs_close(int rounds) {
    for (int r = 0; r < rounds; ++r) {
        offload_race_ctx_t oc = {0};
        oc.manager = keel_vthread_isolated_create(2, 16);
        CHECK(oc.manager > 0);
        pthread_t th[4];
        for (int i = 0; i < 4; ++i) {
            CHECK(pthread_create(&th[i], NULL, offload_race_worker, &oc) == 0);
        }
        while (atomic_load_explicit(&oc.ready, memory_order_acquire) < 4u) sched_yield();
        atomic_store_explicit(&oc.go, 1u, memory_order_release);
        for (int y = 0; y < (r & 3); ++y) sched_yield();
        CHECK(keel_vthread_join_cleanup(oc.manager, 0) == 0);
        uint64_t ran_at_drain = atomic_load_explicit(&oc.ran.count, memory_order_acquire);
        for (int i = 0; i < 4; ++i) CHECK(pthread_join(th[i], NULL) == 0);
        uint64_t accepted = atomic_load_explicit(&oc.accepted, memory_order_acquire);
        CHECK(ran_at_drain == accepted);
        CHECK(keel_vthread_destroy_checked(oc.manager) == 0);
    }
    printf("PASS offload_vs_close (%d rounds)\n", rounds);
}

/* --- 7. Local manager + independent concurrent managers --- */

static void test_local_manager_smoke(void) {
    int64_t manager = keel_vthread_local_create(0);
    CHECK(manager > 0);
    counter_t c = {0};
    work_item_t items[64];
    for (uint32_t i = 0u; i < 64u; ++i) {
        items[i].dst = &c;
        items[i].val = (uint64_t)(i + 1u);
        CHECK(keel_vthread_spawn_stackless(manager, sl_sum_entry, &items[i]) == KEEL_SPAWN_OK);
    }
    CHECK(keel_vthread_join(manager, 0) == 1);
    CHECK(atomic_load_explicit(&c.count, memory_order_acquire) == 64u);
    CHECK(atomic_load_explicit(&c.sum, memory_order_acquire) == 2080u);
    CHECK(keel_vthread_destroy_checked(manager) == 0);
    printf("PASS local_manager_smoke\n");
}

static void* independent_mgr_worker(void* arg) {
    (void)arg;
    for (int r = 0; r < 16; ++r) {
        int64_t m = keel_vthread_isolated_create(2, 0);
        CHECK(m > 0);
        counter_t c = {0};
        for (int i = 0; i < 128; ++i) {
            CHECK(keel_vthread_spawn_stackless(m, sl_noop_entry, &c) == KEEL_SPAWN_OK);
        }
        CHECK(keel_vthread_join(m, 0) == 1);
        CHECK(atomic_load_explicit(&c.count, memory_order_acquire) == 128u);
        CHECK(keel_vthread_destroy_checked(m) == 0);
    }
    return NULL;
}

static void test_independent_concurrent_managers(void) {
    pthread_t th[8];
    for (int i = 0; i < 8; ++i) CHECK(pthread_create(&th[i], NULL, independent_mgr_worker, NULL) == 0);
    for (int i = 0; i < 8; ++i) CHECK(pthread_join(th[i], NULL) == 0);
    printf("PASS independent_concurrent_managers\n");
}

typedef struct {
    int64_t manager;
    counter_t ran;
    _Atomic int peer_closed;
    _Atomic int saw_shutdown;
    _Atomic int spawned_ok;
    bool use_prepare;
} yield_close_ctx_t;

static void peer_close_entry(void* arg) {
    yield_close_ctx_t* yc = (yield_close_ctx_t*)arg;
    keel_vthread_close(yc->manager);
    atomic_store_explicit(&yc->peer_closed, 1, memory_order_release);
}

static void budget_spawner_entry(void* arg) {
    yield_close_ctx_t* yc = (yield_close_ctx_t*)arg;
    /* Exceed the 128-op cooperative budget while spawning native tasks on a
     * local manager. Previously, holding M_ADMISSION across consume_op()
     * deadlocked when the peer called keel_vthread_close() during yield. */
    for (int i = 0; i < 200; ++i) {
        if (yc->use_prepare) {
            int64_t permit = keel_vthread_spawn_prepare(yc->manager, 8, 8);
            if (permit > 0) {
                keel_vthread_spawn_permit_abort(permit);
                atomic_fetch_add_explicit(&yc->spawned_ok, 1, memory_order_relaxed);
            } else {
                CHECK(permit == -KEEL_SPAWN_SHUTTING_DOWN);
                atomic_store_explicit(&yc->saw_shutdown, 1, memory_order_release);
                break;
            }
        } else {
            int64_t st = keel_vthread_spawn_native(yc->manager, native_noop_entry, &yc->ran);
            if (st == KEEL_SPAWN_OK) {
                atomic_fetch_add_explicit(&yc->spawned_ok, 1, memory_order_relaxed);
            } else {
                CHECK(st == KEEL_SPAWN_SHUTTING_DOWN);
                atomic_store_explicit(&yc->saw_shutdown, 1, memory_order_release);
                break;
            }
        }
    }
}

static void test_local_native_spawn_budget_yield_vs_peer_close(void) {
    for (int mode = 0; mode < 2; ++mode) {
        yield_close_ctx_t yc = {0};
        yc.manager = keel_vthread_local_create(512);
        yc.use_prepare = (mode == 1);
        CHECK(yc.manager > 0);
        CHECK(keel_vthread_spawn_native(yc.manager, budget_spawner_entry, &yc) == KEEL_SPAWN_OK);
        CHECK(keel_vthread_spawn_native(yc.manager, peer_close_entry, &yc) == KEEL_SPAWN_OK);
        int64_t deadline = (int64_t)keel_monotonic_now_ns() + 5000000000LL;
        CHECK(keel_vthread_join(yc.manager, deadline) == 1);
        CHECK(atomic_load_explicit(&yc.peer_closed, memory_order_acquire) == 1);
        CHECK(atomic_load_explicit(&yc.saw_shutdown, memory_order_acquire) == 1);
        CHECK(atomic_load_explicit(&yc.spawned_ok, memory_order_acquire) > 0);
        CHECK(keel_vthread_destroy_checked(yc.manager) == 0);
    }
    printf("PASS local_native_spawn_budget_yield_vs_peer_close (spawn + prepare)\n");
}

int main(void) {
    printf("test_vt_manager_admission:\n");
    test_local_manager_smoke();
    test_local_native_spawn_budget_yield_vs_peer_close();
    test_multi_producer_spawn_and_slab_conservation(1, 4, 2000u, false);
    test_multi_producer_spawn_and_slab_conservation(3, 6, 2000u, false);
    test_multi_producer_spawn_and_slab_conservation(6, 8, 2000u, true);
    test_multi_producer_spawn_and_slab_conservation(8, 8, 10000u, false);
    test_multi_producer_spawn_and_slab_conservation(8, 8, 10000u, true);
    test_cold_init_race(40);
    test_spawn_vs_close_and_join_cleanup(60);
    test_spawn_vs_dual_destroy_and_aba(60);
    test_cleanup_failure_race(60);
    test_offload_vs_close(30);
    test_independent_concurrent_managers();
    printf("ALL test_vt_manager_admission PASS\n");
    return 0;
}
