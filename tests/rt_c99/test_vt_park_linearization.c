#include "rt_sched_internal.h"
#include "rt_stackless_internal.h"

#include <inttypes.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

extern void* kova_sl_sched_alloc(size_t bytes, size_t workers);

#define CHECK(cond)                                                                                \
    do {                                                                                           \
        if (!(cond)) {                                                                             \
            fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);                        \
            abort();                                                                               \
        }                                                                                          \
    } while (0)

static void test_tc_bit_layout_and_boundaries(void) {
    /* Verify packing/unpacking of all 4 fields. */
    uint64_t w = kova_tc_pack(KOVA_TC_READY_HELD, true, KOVA_TC_INFLIGHT_MAX, KOVA_TC_GEN_MAX);
    CHECK(kova_tc_phase(w) == KOVA_TC_READY_HELD);
    CHECK(kova_tc_cancel_req(w) == true);
    CHECK(kova_tc_inflight(w) == KOVA_TC_INFLIGHT_MAX);
    CHECK(kova_tc_gen(w) == KOVA_TC_GEN_MAX);
    CHECK(KOVA_TC_INFLIGHT_MAX == 2047u);
    CHECK(KOVA_TC_GEN_MAX == 0xFFFFFFFFFFFFULL);

    void* sched = kova_sl_sched_alloc(176, 1);
    CHECK(sched != NULL);
    void* task = kova_sl_task_alloc_for_sched(sched, 256);
    CHECK(task != NULL);

    /* Initial state: SCHEDULED, gen=1, inflight=0, cancel_req=false. */
    uint64_t init = kova_sl_tc_load(task);
    CHECK(kova_tc_phase(init) == KOVA_TC_SCHEDULED);
    CHECK(kova_tc_gen(init) == 1ULL);
    CHECK(kova_tc_inflight(init) == 0u);
    CHECK(!kova_tc_cancel_req(init));

    /* Claim SCHEDULED -> RUNNING. Duplicate claim must fail. */
    CHECK(kova_sl_tc_claim_scheduled(task));
    CHECK(!kova_sl_tc_claim_scheduled(task));
    CHECK(kova_tc_phase(kova_sl_tc_load(task)) == KOVA_TC_RUNNING);

    /* 48-bit generation exhaustion must fail closed (never wrap). */
    kova_sl_tc_test_set_gen(task, KOVA_TC_GEN_MAX);
    bool creq = true;
    CHECK(kova_sl_tc_begin_arm(task, &creq) == 0ULL);
    CHECK(kova_tc_gen(kova_sl_tc_load(task)) == KOVA_TC_GEN_MAX);
    CHECK(kova_tc_phase(kova_sl_tc_load(task)) == KOVA_TC_RUNNING);

    /* Reset gen, test stale wake rejection. */
    kova_sl_tc_test_set_gen(task, 5ULL);
    uint64_t g = kova_sl_tc_begin_arm(task, &creq);
    CHECK(g == 6ULL && !creq);
    CHECK(kova_sl_tc_wake_gen(task, 5ULL) == KOVA_TC_WAKE_STALE);
    CHECK(kova_tc_phase(kova_sl_tc_load(task)) == KOVA_TC_ARMING);

    /* 11-bit cancel_inflight overflow must fail closed (never wrap). */
    kova_sl_tc_test_set_inflight(task, KOVA_TC_INFLIGHT_MAX);
    bool got_lease = true;
    uint64_t cgen = 0;
    CHECK(kova_sl_tc_cancel_request(task, &got_lease, &cgen) == KOVA_TC_CANCEL_OVERFLOW);
    CHECK(!got_lease);
    CHECK(kova_tc_inflight(kova_sl_tc_load(task)) == KOVA_TC_INFLIGHT_MAX);
    CHECK(kova_tc_cancel_req(kova_sl_tc_load(task)));

    /* Clean up inflight & test READY_HELD multi-lease protocol. */
    kova_sl_tc_test_set_inflight(task, 0u);
    CHECK(kova_sl_tc_abort_arm(task, g) == KOVA_TC_ABORT_OK);
    CHECK(kova_tc_phase(kova_sl_tc_load(task)) == KOVA_TC_RUNNING);

    uint64_t g2 = kova_sl_tc_begin_arm(task, &creq);
    CHECK(g2 == 8ULL && creq);
    /* Lease 1 while ARMING -> EARLY_NOTIFIED -> commit_park -> READY_HELD. */
    CHECK(kova_sl_tc_cancel_request(task, &got_lease, &cgen) == KOVA_TC_CANCEL_LEASED);
    CHECK(got_lease && cgen == g2);
    CHECK(kova_sl_tc_wake_gen(task, g2) == KOVA_TC_WAKE_EARLY);
    CHECK(kova_sl_tc_commit_park(task, g2) == KOVA_TC_PARK_HELD);
    CHECK(kova_tc_phase(kova_sl_tc_load(task)) == KOVA_TC_READY_HELD);
    /* Cannot dispatch while READY_HELD! */
    CHECK(!kova_sl_tc_claim_scheduled(task));
    /* Final lease release transitions READY_HELD -> SCHEDULED and returns true. */
    CHECK(kova_sl_tc_cancel_lease_release(task, g2));
    CHECK(kova_tc_phase(kova_sl_tc_load(task)) == KOVA_TC_SCHEDULED);
    CHECK(kova_tc_inflight(kova_sl_tc_load(task)) == 0u);
    CHECK(kova_sl_tc_claim_scheduled(task));

    /* Multi-lease while PARKED: only final release publishes! */
    uint64_t g3 = kova_sl_tc_begin_arm(task, &creq);
    CHECK(g3 == 9ULL);
    CHECK(kova_sl_tc_commit_park(task, g3) == KOVA_TC_PARK_PARKED);
    CHECK(kova_sl_tc_cancel_request(task, &got_lease, &cgen) == KOVA_TC_CANCEL_LEASED);
    CHECK(got_lease && cgen == g3);
    CHECK(kova_sl_tc_cancel_request(task, &got_lease, &cgen) == KOVA_TC_CANCEL_LEASED);
    CHECK(got_lease && cgen == g3);
    CHECK(kova_tc_inflight(kova_sl_tc_load(task)) == 2u);
    CHECK(kova_sl_tc_wake_gen(task, g3) == KOVA_TC_WAKE_HELD);
    CHECK(kova_tc_phase(kova_sl_tc_load(task)) == KOVA_TC_READY_HELD);
    /* Duplicate wake is a NOOP. */
    CHECK(kova_sl_tc_wake_gen(task, g3) == KOVA_TC_WAKE_NOOP);
    /* First release: still inflight=1, must NOT publish. */
    CHECK(!kova_sl_tc_cancel_lease_release(task, g3));
    CHECK(kova_tc_phase(kova_sl_tc_load(task)) == KOVA_TC_READY_HELD);
    CHECK(!kova_sl_tc_claim_scheduled(task));
    /* Second (final) release: transitions READY_HELD -> SCHEDULED and MUST publish! */
    CHECK(kova_sl_tc_cancel_lease_release(task, g3));
    CHECK(kova_tc_phase(kova_sl_tc_load(task)) == KOVA_TC_SCHEDULED);

    kova_sl_task_free(task);
    kova_sl_sched_free(sched);
    printf("  [OK] tc_bit_layout_and_boundaries\n");
}

typedef struct {
    void* task;
    uint64_t iters;
    _Atomic int round;
    _Atomic uint64_t gen;
    _Atomic int published;
    _Atomic uint64_t early_wins;
    _Atomic uint64_t park_wins;
    _Atomic int stop;
} lin_state_t;

static void* lin_waker_thread(void* raw) {
    lin_state_t* s = (lin_state_t*)raw;
    uint64_t last_round = 0;
    for (;;) {
        uint64_t r = (uint64_t)atomic_load_explicit(&s->round, memory_order_acquire);
        if (atomic_load_explicit(&s->stop, memory_order_acquire)) break;
        if (r == last_round) {
            keel_wait_spin_pause();
            continue;
        }
        last_round = r;
        uint64_t g = atomic_load_explicit(&s->gen, memory_order_acquire);
        int32_t res = kova_sl_tc_wake_gen(s->task, g);
        if (res == KOVA_TC_WAKE_PUBLISH) {
            atomic_fetch_add_explicit(&s->published, 1, memory_order_acq_rel);
        } else if (res == KOVA_TC_WAKE_EARLY) {
            atomic_fetch_add_explicit(&s->early_wins, 1u, memory_order_relaxed);
        } else {
            fprintf(stderr, "UNEXPECTED wake res=%d at round=%" PRIu64 " gen=%" PRIu64 "\n",
                    res, r, g);
            abort();
        }
    }
    return NULL;
}

static void test_park_wake_linearization_stress(uint64_t iters) {
    void* sched = kova_sl_sched_alloc(176, 2);
    void* task = kova_sl_task_alloc_for_sched(sched, 256);
    CHECK(sched && task);

    lin_state_t s = { .task = task, .iters = iters };
    atomic_init(&s.round, 0);
    atomic_init(&s.gen, 0);
    atomic_init(&s.published, 0);
    atomic_init(&s.early_wins, 0);
    atomic_init(&s.park_wins, 0);
    atomic_init(&s.stop, 0);

    pthread_t waker;
    CHECK(pthread_create(&waker, NULL, lin_waker_thread, &s) == 0);

    for (uint64_t i = 1; i <= iters; ++i) {
        CHECK(kova_sl_tc_claim_scheduled(task));
        bool creq = false;
        uint64_t g = kova_sl_tc_begin_arm(task, &creq);
        CHECK(g != 0ULL && !creq);
        atomic_store_explicit(&s.published, 0, memory_order_release);
        atomic_store_explicit(&s.gen, g, memory_order_release);
        atomic_store_explicit(&s.round, (int)i, memory_order_release);

        int32_t pres = kova_sl_tc_commit_park(task, g);
        if (pres == KOVA_TC_PARK_RESCHEDULE) {
            atomic_fetch_add_explicit(&s.published, 1, memory_order_acq_rel);
        } else if (pres == KOVA_TC_PARK_PARKED) {
            atomic_fetch_add_explicit(&s.park_wins, 1u, memory_order_relaxed);
        } else {
            fprintf(stderr, "UNEXPECTED park res=%d at iter=%" PRIu64 "\n", pres, i);
            abort();
        }

        /* Wait until the UNIQUE publication obligation is recorded. */
        while (atomic_load_explicit(&s.published, memory_order_acquire) == 0) {
            keel_wait_spin_pause();
        }
        /* Must be published EXACTLY once (never 0, never 2!). */
        CHECK(atomic_load_explicit(&s.published, memory_order_acquire) == 1);
        CHECK(kova_tc_phase(kova_sl_tc_load(task)) == KOVA_TC_SCHEDULED);
    }

    atomic_store_explicit(&s.stop, 1, memory_order_release);
    pthread_join(waker, NULL);
    kova_sl_task_free(task);
    kova_sl_sched_free(sched);
    printf("  [OK] park_wake_linearization_stress (iters=%" PRIu64 " early=%" PRIu64 " parked=%" PRIu64 ")\n",
           iters,
           (uint64_t)atomic_load(&s.early_wins),
           (uint64_t)atomic_load(&s.park_wins));
}

typedef struct {
    void* task;
    _Atomic uint64_t* gen;
    _Atomic int* round;
    _Atomic int* pub;
    _Atomic int* stop;
    int kind; /* 0 = waker, 1 = canceler */
} race4_arg_t;

static void* race4_thread(void* raw) {
    race4_arg_t* a = (race4_arg_t*)raw;
    int last = 0;
    for (;;) {
        int r = atomic_load_explicit(a->round, memory_order_acquire);
        if (atomic_load_explicit(a->stop, memory_order_acquire)) break;
        if (r == last) {
            keel_wait_spin_pause();
            continue;
        }
        last = r;
        uint64_t g = atomic_load_explicit(a->gen, memory_order_acquire);
        if (a->kind == 0) {
            if (kova_sl_tc_wake_gen(a->task, g) == KOVA_TC_WAKE_PUBLISH) {
                atomic_fetch_add_explicit(a->pub, 1, memory_order_acq_rel);
            }
        } else {
            bool got = false;
            uint64_t cg = 0;
            (void)kova_sl_tc_cancel_request(a->task, &got, &cg);
            if (got) {
                if (kova_sl_tc_wake_gen(a->task, cg) == KOVA_TC_WAKE_PUBLISH) {
                    atomic_fetch_add_explicit(a->pub, 1, memory_order_acq_rel);
                }
                if (kova_sl_tc_cancel_lease_release(a->task, cg)) {
                    atomic_fetch_add_explicit(a->pub, 1, memory_order_acq_rel);
                }
            }
        }
    }
    return NULL;
}

static void test_park_wake_cancel_4thread_race(int iters) {
    void* sched = kova_sl_sched_alloc(176, 4);
    void* task = kova_sl_task_alloc_for_sched(sched, 256);
    CHECK(sched && task);

    _Atomic uint64_t gen = 0;
    _Atomic int round = 0;
    _Atomic int pub = 0;
    _Atomic int stop = 0;
    pthread_t th[3];
    race4_arg_t args[3] = {
        { task, &gen, &round, &pub, &stop, 0 },
        { task, &gen, &round, &pub, &stop, 1 },
        { task, &gen, &round, &pub, &stop, 1 },
    };
    for (int i = 0; i < 3; ++i) CHECK(pthread_create(&th[i], NULL, race4_thread, &args[i]) == 0);

    for (int i = 1; i <= iters; ++i) {
        CHECK(kova_sl_tc_claim_scheduled(task));
        bool creq = false;
        uint64_t g = kova_sl_tc_begin_arm(task, &creq);
        CHECK(g != 0ULL);
        atomic_store_explicit(&pub, 0, memory_order_release);
        atomic_store_explicit(&gen, g, memory_order_release);
        atomic_store_explicit(&round, i, memory_order_release);
        if (kova_sl_tc_commit_park(task, g) == KOVA_TC_PARK_RESCHEDULE) {
            atomic_fetch_add_explicit(&pub, 1, memory_order_acq_rel);
        }
        while (atomic_load_explicit(&pub, memory_order_acquire) == 0) {
            keel_wait_spin_pause();
        }
        /* Must publish EXACTLY once across owner + waker + 2 cancelers! */
        CHECK(atomic_load_explicit(&pub, memory_order_acquire) == 1);
        CHECK(kova_tc_inflight(kova_sl_tc_load(task)) == 0u);
        CHECK(kova_tc_phase(kova_sl_tc_load(task)) == KOVA_TC_SCHEDULED);
    }

    atomic_store_explicit(&stop, 1, memory_order_release);
    for (int i = 0; i < 3; ++i) pthread_join(th[i], NULL);
    kova_sl_task_free(task);
    kova_sl_sched_free(sched);
    printf("  [OK] park_wake_cancel_4thread_race (iters=%d)\n", iters);
}

typedef struct {
    void* sched;
    int count;
} livereg_arg_t;

static void* livereg_worker(void* raw) {
    livereg_arg_t* a = (livereg_arg_t*)raw;
    void** tasks = calloc((size_t)a->count, sizeof(void*));
    CHECK(tasks != NULL);
    for (int i = 0; i < a->count; ++i) {
        tasks[i] = kova_sl_task_alloc_for_sched(a->sched, 256);
        CHECK(tasks[i] != NULL);
        kova_sl_live_reg_insert(a->sched, tasks[i]);
    }
    for (int i = 0; i < a->count; ++i) {
        kova_sl_live_reg_remove(a->sched, tasks[i]);
        kova_sl_task_free(tasks[i]);
    }
    free(tasks);
    return NULL;
}

static void test_sharded_live_reg(void) {
    /* Verify 4 * next_pow2(W) shard sizing. */
    size_t ws[] = { 1, 2, 3, 4, 5, 8, 12 };
    size_t exp[] = { 4, 8, 16, 16, 32, 32, 64 };
    for (size_t i = 0; i < sizeof(ws) / sizeof(ws[0]); ++i) {
        void* s = kova_sl_sched_alloc(176, ws[i]);
        CHECK(s != NULL);
        CHECK(kova_sl_live_reg_shard_count(s) == exp[i]);
        CHECK(kova_sl_live_reg_count(s) == 0u);
        kova_sl_sched_free(s);
    }

    /* Concurrent insert/remove across 8 threads. */
    void* sched = kova_sl_sched_alloc(176, 8);
    CHECK(sched != NULL);
    pthread_t th[8];
    livereg_arg_t args[8];
    for (int i = 0; i < 8; ++i) {
        args[i] = (livereg_arg_t){ sched, 500 };
        CHECK(pthread_create(&th[i], NULL, livereg_worker, &args[i]) == 0);
    }
    for (int i = 0; i < 8; ++i) pthread_join(th[i], NULL);
    CHECK(kova_sl_live_reg_count(sched) == 0u);

    /* >64 tasks per shard discovery in retire_all (4 shards, 400 tasks). */
    void* s4 = kova_sl_sched_alloc(176, 1);
    CHECK(kova_sl_live_reg_shard_count(s4) == 4u);
    void* tasks[400];
    for (int i = 0; i < 400; ++i) {
        tasks[i] = kova_sl_task_alloc_for_sched(s4, 256);
        ((keel_sl_task_layout_t*)tasks[i])->sched = (uintptr_t)s4;
        kova_sl_task_set_wait_mode(tasks[i], KOVA_WAIT_MODE_ATOMIC, 1ULL);
        kova_sl_live_reg_insert(s4, tasks[i]);
    }
    CHECK(kova_sl_live_reg_count(s4) == 400u);
    kova_sl_live_reg_retire_all(s4);
    for (int i = 0; i < 400; ++i) {
        CHECK(kova_sl_tc_is_cancel_requested(tasks[i]));
        kova_sl_live_reg_remove(s4, tasks[i]);
        kova_sl_task_free(tasks[i]);
    }
    CHECK(kova_sl_live_reg_count(s4) == 0u);
    kova_sl_sched_free(s4);
    kova_sl_sched_free(sched);
    printf("  [OK] sharded_live_reg\n");
}

static void test_r1_p0_regressions(void) {
    /* P0-2(a): Slab overflow (> 1024 + 256*W) must unlink from live_reg before free. */
    void* s = kova_sl_sched_alloc(176, 1);
    CHECK(s != NULL);
    enum { BURST = 2400 };
    void* tasks[BURST];
    for (int i = 0; i < BURST; ++i) {
        tasks[i] = kova_sl_task_alloc_for_sched(s, 256);
        CHECK(tasks[i] != NULL);
        ((keel_sl_task_layout_t*)tasks[i])->sched = (uintptr_t)s;
        kova_sl_task_set_wait_mode(tasks[i], KOVA_WAIT_MODE_ATOMIC, 1ULL);
        kova_sl_live_reg_insert(s, tasks[i]);
    }
    for (int i = 0; i < BURST; ++i) {
        (void)kova_sl_tc_claim_scheduled(tasks[i]);
        CHECK(kova_sl_tc_complete_direct(tasks[i]));
        kova_sl_task_free(tasks[i]);
    }
    CHECK(kova_sl_live_reg_count(s) == 0u);
    kova_sl_live_reg_retire_all(s); /* Must never UAF on overflow-freed tasks! */

    /* P0-7(a) + P1-4: begin_arm from EARLY_NOTIFIED + fail-closed at GEN_MAX-1. */
    void* t = kova_sl_task_alloc_for_sched(s, 256);
    ((keel_sl_task_layout_t*)t)->sched = (uintptr_t)s;
    kova_sl_tc_init(t, false);
    kova_sl_tc_force_notified_locked(t);
    CHECK(kova_tc_phase(kova_sl_tc_load(t)) == KOVA_TC_EARLY_NOTIFIED);
    bool creq = false;
    uint64_t g = kova_sl_tc_begin_arm(t, &creq);
    CHECK(g != 0ULL && kova_tc_phase(kova_sl_tc_load(t)) == KOVA_TC_ARMING);
    CHECK(kova_sl_tc_abort_arm(t, g) == KOVA_TC_ABORT_OK);

    kova_sl_tc_test_set_gen(t, KOVA_TC_GEN_MAX - 1ULL);
    CHECK(kova_sl_tc_begin_arm(t, &creq) == 0ULL);
    kova_sl_tc_test_set_gen(t, KOVA_TC_GEN_MAX);
    kova_sl_tc_force_notified_locked(t);
    CHECK(kova_sl_tc_abort_arm(t, KOVA_TC_GEN_MAX) == KOVA_TC_ABORT_EXHAUSTED);

    /* P0-4: cooperative cancel vs force_destroy never mutates t->run.destroying. */
    kova_sl_tc_init(t, false);
    CHECK(kova_sl_task_cancel_atomic(t, false));
    CHECK(atomic_load_explicit(&((keel_sl_task_layout_t*)t)->run.destroying, memory_order_acquire) == 0u);
    CHECK(!kova_sl_task_is_force_destroy(t));
    CHECK(kova_sl_task_cancel_atomic(t, true));
    CHECK(atomic_load_explicit(&((keel_sl_task_layout_t*)t)->run.destroying, memory_order_acquire) == 0u);
    CHECK(kova_sl_task_is_force_destroy(t));
    kova_sl_task_free(t);
    kova_sl_sched_free(s);
    printf("  [OK] r1_p0_regressions (slab_overflow=%d early_notified gen_max coop_cancel)\n", BURST);
}

int main(void) {
    printf("test_vt_park_linearization\n");
    test_tc_bit_layout_and_boundaries();
#if defined(__SANITIZE_THREAD__) || defined(__SANITIZE_ADDRESS__)
    test_park_wake_linearization_stress(50000ULL);
    test_park_wake_cancel_4thread_race(20000);
#else
    test_park_wake_linearization_stress(1000000ULL);
    test_park_wake_cancel_4thread_race(100000);
#endif
    test_sharded_live_reg();
    test_r1_p0_regressions();
    printf("PASS test_vt_park_linearization\n");
    return 0;
}
