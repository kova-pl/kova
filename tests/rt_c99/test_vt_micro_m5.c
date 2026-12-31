#include "kova/runtime/rt_types.h"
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
#include <string.h>

#define CHECK(cond)                                                                                \
    do {                                                                                           \
        if (!(cond)) {                                                                             \
            fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);                        \
            abort();                                                                               \
        }                                                                                          \
    } while (0)

/* ============================================================
 * Checkpoint 1: M5-BUG-9 layout + wait_phase latch tests
 * ============================================================ */
_Static_assert(sizeof(keel_task_ctx_t) == 512, "keel_task_ctx_t padded to 64B envelope alignment");
_Static_assert(offsetof(keel_task_ctx_t, wait_node) + sizeof(keel_carrier_wait_node_t) == 480, "TaskLocalCtx payload == 480B");
_Static_assert(offsetof(keel_task_ctx_t, wait_status) == 264, "wait_status @ +264");
_Static_assert(offsetof(keel_task_ctx_t, wait_result) == 272, "wait_result @ +272");
_Static_assert(offsetof(keel_task_ctx_t, park_kind) == 296, "park_kind @ +296");
_Static_assert(offsetof(keel_task_ctx_t, wait_phase) == 297, "wait_phase @ +297");
_Static_assert(offsetof(keel_task_ctx_t, is_m23_frame) == 298, "is_m23_frame @ +298");
_Static_assert(offsetof(keel_task_ctx_t, m23_started) == 299, "m23_started @ +299");
_Static_assert(offsetof(keel_task_ctx_t, draining_frames) == 300, "draining_frames @ +300");
_Static_assert(offsetof(keel_task_ctx_t, cleanup_depth) == 304, "cleanup_depth @ +304");
_Static_assert(offsetof(keel_task_ctx_t, cancelled_exit) == 308, "cancelled_exit @ +308");
_Static_assert(offsetof(keel_task_ctx_t, is_sync_block_on) == 309, "is_sync_block_on @ +309");
_Static_assert(offsetof(keel_task_ctx_t, inline_frame_in_use) == 310, "inline_frame_in_use @ +310");
_Static_assert(offsetof(keel_task_ctx_t, inline_frame_enabled) == 311, "inline_frame_enabled @ +311");
_Static_assert(offsetof(keel_task_ctx_t, single_wait) == 312, "single_wait @ +312");
_Static_assert(offsetof(keel_task_ctx_t, wait_op) == 320, "wait_op @ +320");
_Static_assert(offsetof(keel_task_ctx_t, wait_node) == 424, "wait_node @ +424");

typedef struct {
    keel_task_ctx_t* ctx;
    _Atomic int* start;
    _Atomic int* winners;
    int64_t status;
    int64_t result;
} latch_race_arg_t;

static void* latch_race_thread(void* raw) {
    latch_race_arg_t* a = (latch_race_arg_t*)raw;
    while (atomic_load_explicit(a->start, memory_order_acquire) == 0) {
        keel_wait_spin_pause();
    }
    if (keel_sl_wait_try_publish(a->ctx, a->status, a->result)) {
        atomic_fetch_add_explicit(a->winners, 1, memory_order_relaxed);
    }
    return NULL;
}

static void test_m5_bug9_completion_latch_race(void) {
    keel_task_ctx_t* ctx = keel_task_ctx_create(4096);
    CHECK(ctx != NULL);
    CHECK(atomic_load_explicit(&ctx->wait_phase, memory_order_acquire) == KEEL_SL_WAIT_IDLE);

    /* Calling notify while IDLE must not overwrite payloads or advance phase. */
    keel_sl_park_notify(ctx, 777, 888);
    CHECK(atomic_load_explicit(&ctx->wait_phase, memory_order_acquire) == KEEL_SL_WAIT_IDLE);
    CHECK(atomic_load_explicit(&ctx->wait_status, memory_order_acquire) == 0);
    CHECK(atomic_load_explicit(&ctx->wait_result, memory_order_acquire) == 0);

    /* Early completion before park_commit must remain latched. */
    keel_sl_wait_phase_begin(ctx);
    CHECK(keel_sl_wait_try_publish(ctx, 11, 22));
    CHECK(!keel_sl_wait_try_publish(ctx, 33, 44));
    (void)keel_sl_park_commit(ctx, KEEL_SL_PARK_REACTOR, 0, NULL, NULL);
    int64_t st = -1, res = -1;
    CHECK(keel_sl_wait_consume(ctx, &st, &res));
    CHECK(st == 11 && res == 22);
    CHECK(atomic_load_explicit(&ctx->wait_phase, memory_order_acquire) == KEEL_SL_WAIT_IDLE);

    /* Multi-thread single-winner publication race (TSan verified). */
    for (int iter = 0; iter < 500; ++iter) {
        keel_sl_wait_phase_begin(ctx);
        _Atomic int start = 0;
        _Atomic int winners = 0;
        pthread_t threads[4];
        latch_race_arg_t args[4];
        for (int i = 0; i < 4; ++i) {
            args[i] = (latch_race_arg_t){
                .ctx = ctx,
                .start = &start,
                .winners = &winners,
                .status = 100 + i,
                .result = 1000 + i,
            };
            CHECK(pthread_create(&threads[i], NULL, latch_race_thread, &args[i]) == 0);
        }
        atomic_store_explicit(&start, 1, memory_order_release);
        for (int i = 0; i < 4; ++i) {
            pthread_join(threads[i], NULL);
        }
        CHECK(atomic_load_explicit(&winners, memory_order_acquire) == 1);
        st = -1;
        res = -1;
        CHECK(keel_sl_wait_consume(ctx, &st, &res));
        CHECK(st >= 100 && st < 104);
        CHECK(res == st + 900);
        CHECK(!keel_sl_wait_consume(ctx, &st, &res));
    }

    keel_task_ctx_free(ctx);
    printf("  [OK] m5_bug9_completion_latch_race\n");
}

/* ============================================================
 * Checkpoint 2: M5-BUG-7 preserve poisoned lock ownership
 * ============================================================ */
extern uint64_t keel_carrier_current_owner_id(void);

static void test_m5_bug7_preserve_poisoned_ownership(void) {
    keel_mutex_t mtx;
    keel_mutex_init(&mtx);
    CHECK(keel_mutex_lock(&mtx));
    keel_mutex_mark_poisoned(&mtx);
    /* Ownership and cleanup registration must remain intact until unlock! */
    CHECK(atomic_load_explicit(&mtx.poisoned, memory_order_acquire) == true);
    CHECK(atomic_load_explicit(&mtx.locked, memory_order_acquire) == 1);
    CHECK(mtx.cleanup.armed != 0u);
    CHECK(atomic_load_explicit(&mtx.owner_task_id_gen, memory_order_acquire) ==
          keel_carrier_current_owner_id());
    keel_mutex_unlock(&mtx);
    CHECK(atomic_load_explicit(&mtx.locked, memory_order_acquire) == 0);
    CHECK(mtx.cleanup.armed == 0u);
    CHECK(atomic_load_explicit(&mtx.poisoned, memory_order_acquire) == true);
    CHECK(!keel_mutex_lock(&mtx));

    keel_rwlock_t rw;
    keel_rwlock_init(&rw);
    CHECK(keel_rwlock_write_lock(&rw));
    keel_rwlock_mark_poisoned(&rw);
    CHECK(atomic_load_explicit(&rw.poisoned, memory_order_acquire) == true);
    CHECK(atomic_load_explicit(&rw.state, memory_order_acquire) == -1);
    CHECK(rw.cleanup.armed != 0u);
    keel_rwlock_write_unlock(&rw);
    CHECK(atomic_load_explicit(&rw.state, memory_order_acquire) == 0);
    CHECK(rw.cleanup.armed == 0u);
    CHECK(atomic_load_explicit(&rw.poisoned, memory_order_acquire) == true);
    CHECK(!keel_rwlock_read_lock(&rw));
    CHECK(!keel_rwlock_write_lock(&rw));

    printf("  [OK] m5_bug7_preserve_poisoned_ownership\n");
}

/* ============================================================
 * Checkpoint 3: M5-BUG-8 FIFO lock queue & writer starvation
 * ============================================================ */
extern int32_t kova_slock_try_acquire(void* lock, int32_t kind);
extern void kova_slock_release_and_grant(void* lock, int32_t kind);
extern size_t kova_sl_lock_waiter_count_for_test(void* lock);

typedef struct {
    keel_coro_frame_hdr_t hdr;
    keel_mutex_t* mtx;
    _Atomic int* counter;
    _Atomic int* done;
    _Atomic int* in_cs;
    bool acquired;
    int step;
} sl_mtx_task_t;

static int32_t sl_mtx_task_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sl_mtx_task_t* t = (sl_mtx_task_t*)h;
    if (t->step == 0) {
        t->step = 1;
        keel_coro_frame_hdr_t* child = keel_sl_mutex_lock_init(ctx, t->mtx, &t->acquired);
        if (child) return KEEL_POLL_TAILCALL;
    }
    CHECK(t->acquired);
    CHECK(atomic_fetch_add_explicit(t->in_cs, 1, memory_order_acq_rel) == 0);
    int v = atomic_load_explicit(t->counter, memory_order_relaxed);
    keel_wait_spin_pause();
    atomic_store_explicit(t->counter, v + 1, memory_order_relaxed);
    CHECK(atomic_fetch_sub_explicit(t->in_cs, 1, memory_order_acq_rel) == 1);
    keel_mutex_unlock(t->mtx);
    atomic_fetch_add_explicit(t->done, 1, memory_order_release);
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sl_mtx_task_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)h;
    (void)ctx;
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* sl_mtx_task_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    sl_mtx_task_t* t = (sl_mtx_task_t*)arg;
    t->step = 0;
    t->acquired = false;
    keel_coro_frame_link(ctx, &t->hdr, sl_mtx_task_resume, sl_mtx_task_destroy,
                         "sl_mtx_task", sizeof(t->hdr), 0);
    return &t->hdr;
}

typedef struct {
    keel_rwlock_t* rw;
    _Atomic int* order;
    _Atomic int* seq;
    _Atomic bool* started;
    int tag;
    int my_order;
} rw_order_arg_t;

static void* rw_writer_thread(void* raw) {
    rw_order_arg_t* a = (rw_order_arg_t*)raw;
    atomic_store_explicit(a->started, true, memory_order_release);
    CHECK(keel_rwlock_write_lock(a->rw));
    a->my_order = atomic_fetch_add_explicit(a->seq, 1, memory_order_acq_rel);
    keel_rwlock_write_unlock(a->rw);
    return NULL;
}

static void* rw_reader_thread(void* raw) {
    rw_order_arg_t* a = (rw_order_arg_t*)raw;
    atomic_store_explicit(a->started, true, memory_order_release);
    CHECK(keel_rwlock_read_lock(a->rw));
    a->my_order = atomic_fetch_add_explicit(a->seq, 1, memory_order_acq_rel);
    keel_rwlock_read_unlock(a->rw);
    return NULL;
}

typedef struct {
    keel_mutex_t* mtx;
    _Atomic bool* done;
    _Atomic bool* poisoned_ok;
} poison_waiter_arg_t;

static void* poison_waiter_thread(void* raw) {
    poison_waiter_arg_t* a = (poison_waiter_arg_t*)raw;
    bool got = keel_mutex_lock(a->mtx);
    atomic_store_explicit(a->poisoned_ok, !got, memory_order_release);
    atomic_store_explicit(a->done, true, memory_order_release);
    return NULL;
}

static void test_m5_bug8_fifo_queued_locks(void) {
    /* 1. Contended stackless mutex across 2 workers (16 tasks, no yield-spin). */
    keel_mutex_t mtx;
    keel_mutex_init(&mtx);
    CHECK(keel_mutex_lock(&mtx)); /* hold while spawning all waiters */

    enum { N = 16 };
    keel_sl_sched_t* sched = keel_sl_sched_create(2, 64);
    CHECK(sched != NULL);
    _Atomic int counter = 0;
    _Atomic int done = 0;
    _Atomic int in_cs = 0;
    sl_mtx_task_t tasks[N];
    for (int i = 0; i < N; ++i) {
        memset(&tasks[i], 0, sizeof(tasks[i]));
        tasks[i].mtx = &mtx;
        tasks[i].counter = &counter;
        tasks[i].done = &done;
        tasks[i].in_cs = &in_cs;
        CHECK(keel_sl_sched_spawn_frame(sched, sl_mtx_task_init, &tasks[i], NULL) == 0);
    }
    /* Wait deterministically until all N tasks have queued into the FIFO domain. */
    uint64_t wait_until = keel_monotonic_now_ns() + 5000000000ULL;
    while (kova_sl_lock_waiter_count_for_test(&mtx) < (size_t)N) {
        CHECK(keel_monotonic_now_ns() < wait_until);
        keel_wait_spin_yield();
    }
    /* None should have entered CS while mtx is held. */
    CHECK(atomic_load_explicit(&done, memory_order_acquire) == 0);
    keel_mutex_unlock(&mtx);

    CHECK(keel_sl_sched_wait_idle(sched, keel_monotonic_now_ns() + 5000000000ULL) == 1);
    CHECK(atomic_load_explicit(&done, memory_order_acquire) == N);
    CHECK(atomic_load_explicit(&counter, memory_order_acquire) == N);
    keel_sl_sched_destroy(sched);

    /* 2. Writer starvation prevention: R0 holds, W1 queues, R2 arrives -> W1 enters before R2. */
    keel_rwlock_t rw;
    keel_rwlock_init(&rw);
    CHECK(keel_rwlock_read_lock(&rw));
    _Atomic int seq = 0;
    _Atomic bool w_started = false, r_started = false;
    rw_order_arg_t wa = {.rw = &rw, .seq = &seq, .started = &w_started, .my_order = -1};
    rw_order_arg_t ra = {.rw = &rw, .seq = &seq, .started = &r_started, .my_order = -1};
    pthread_t wt, rt;
    CHECK(pthread_create(&wt, NULL, rw_writer_thread, &wa) == 0);
    while (!atomic_load_explicit(&w_started, memory_order_acquire)) keel_wait_spin_yield();
    /* P1 #8: Wait deterministically until W1 is queued under the shard gate. */
    wait_until = keel_monotonic_now_ns() + 5000000000ULL;
    while (kova_sl_lock_waiter_count_for_test(&rw) < 1u) {
        CHECK(keel_monotonic_now_ns() < wait_until);
        keel_wait_spin_yield();
    }
    /* While W1 is queued, a fast non-blocking reader MUST NOT bypass W1! */
    CHECK(kova_slock_try_acquire(&rw, 1) == 0);
    CHECK(pthread_create(&rt, NULL, rw_reader_thread, &ra) == 0);
    while (!atomic_load_explicit(&r_started, memory_order_acquire)) keel_wait_spin_yield();
    wait_until = keel_monotonic_now_ns() + 5000000000ULL;
    while (kova_sl_lock_waiter_count_for_test(&rw) < 2u) {
        CHECK(keel_monotonic_now_ns() < wait_until);
        keel_wait_spin_yield();
    }
    keel_rwlock_read_unlock(&rw);
    pthread_join(wt, NULL);
    pthread_join(rt, NULL);
    CHECK(wa.my_order == 0 && ra.my_order == 1);

    /* 3. Queued waiter wakes cleanly as poisoned when holder poisons & unlocks. */
    keel_mutex_t pmtx;
    keel_mutex_init(&pmtx);
    CHECK(keel_mutex_lock(&pmtx));
    _Atomic bool p_done = false, p_ok = false;
    poison_waiter_arg_t pa = {.mtx = &pmtx, .done = &p_done, .poisoned_ok = &p_ok};
    pthread_t pt;
    CHECK(pthread_create(&pt, NULL, poison_waiter_thread, &pa) == 0);
    wait_until = keel_monotonic_now_ns() + 5000000000ULL;
    while (kova_sl_lock_waiter_count_for_test(&pmtx) < 1u) {
        CHECK(keel_monotonic_now_ns() < wait_until);
        keel_wait_spin_yield();
    }
    keel_mutex_mark_poisoned(&pmtx);
    keel_mutex_unlock(&pmtx);
    pthread_join(pt, NULL);
    CHECK(atomic_load_explicit(&p_done, memory_order_acquire));
    CHECK(atomic_load_explicit(&p_ok, memory_order_acquire));

    printf("  [OK] m5_bug8_fifo_queued_locks\n");
}

/* ============================================================
 * Checkpoint 4: M5-BUG-10 preserve completed offload results
 * ============================================================ */
extern void* kova_offload_default_pool(void);
extern int32_t kova_offload_arm_async(void* pool, void* callback, void* arg, void* cancel,
                                      bool wait_admission, void (*notify_cb)(void*, int32_t),
                                      void* notify_ctx, void** out_job);
extern bool kova_offload_poll_async(void* job, int32_t* out_status, int64_t* out_result);
extern bool kova_offload_cancel_async(void* job);
extern void kova_offload_release_async(void* job);

static int64_t offload_return_42(void* arg) {
    (void)arg;
    return 42;
}

static void offload_noop_notify(void* ctx, int32_t status) {
    (void)status;
    atomic_store_explicit((_Atomic bool*)ctx, true, memory_order_release);
}

static void test_m5_bug10_offload_preserve_completed(void) {
    void* pool = kova_offload_default_pool();
    CHECK(pool != NULL);

    /* 1. Pre-canceled token must be rejected BEFORE enqueueing. */
    keel_cancel_state_t canceled;
    keel_cancel_init(&canceled, NULL, 0);
    keel_cancel_trigger(&canceled);
    _Atomic bool notified = false;
    void* job = NULL;
    int32_t arm_st = kova_offload_arm_async(pool, (void*)(uintptr_t)offload_return_42, NULL,
                                            &canceled, true, offload_noop_notify, &notified, &job);
    CHECK(arm_st == (int32_t)KEEL_IO_CANCELED);
    CHECK(job == NULL);

    /* 2. Canceling after completion MUST preserve DONE && IO_OK && result == 42. */
    atomic_store_explicit(&notified, false, memory_order_release);
    arm_st = kova_offload_arm_async(pool, (void*)(uintptr_t)offload_return_42, NULL,
                                    NULL, true, offload_noop_notify, &notified, &job);
    CHECK(arm_st == (int32_t)KEEL_IO_OK && job != NULL);
    int32_t poll_st = -1;
    int64_t poll_val = -1;
    uint64_t deadline = keel_monotonic_now_ns() + 5000000000ULL;
    while (!kova_offload_poll_async(job, &poll_st, &poll_val)) {
        CHECK(keel_monotonic_now_ns() < deadline);
        keel_wait_spin_yield();
    }
    CHECK(poll_st == (int32_t)KEEL_IO_OK && poll_val == 42);
    CHECK(kova_offload_cancel_async(job) == true);
    poll_st = -1;
    poll_val = -1;
    CHECK(kova_offload_poll_async(job, &poll_st, &poll_val) == true);
    CHECK(poll_st == (int32_t)KEEL_IO_OK && poll_val == 42);
    kova_offload_release_async(job);

    printf("  [OK] m5_bug10_offload_preserve_completed\n");
}

/* ============================================================
 * Checkpoint 5: M5-BUG-11a unconditional lock reacquisition
 * ============================================================ */
extern uint64_t kova_cancel_shield_begin_unconditional(uint32_t* out_prev_depth);
extern void kova_cancel_shield_end_unconditional(uint64_t prev_deadline_ns, uint32_t prev_depth);
extern uint64_t keel_task_deadline_ns(void);

static void test_m5_bug11a_unconditional_shield_reacquire(void) {
    keel_task_ctx_t* ctx = keel_task_ctx_create(4096);
    CHECK(ctx != NULL);
    keel_task_ctx_t* prev_ctx = keel_sl_swap_ctx(ctx);

    /* Activate an already-expired outer shield AND mark task canceled. */
    uint64_t expired_dl = keel_monotonic_now_ns() - 1000000ULL;
    ctx->cancel_shield_depth = 2;
    ctx->cancel_shield_deadline = expired_dl;
    keel_cancel_state_t* sc = keel_task_ctx_shield_cancel(ctx);
    sc->deadline_ns = (int64_t)expired_dl;
    atomic_store_explicit(&ctx->canceled, 1u, memory_order_release);

    uint32_t saved_depth = 0;
    uint64_t saved_dl = kova_cancel_shield_begin_unconditional(&saved_depth);
    CHECK(saved_depth == 2u);
    CHECK(saved_dl == expired_dl);
    /* During reacquisition, deadline is unbounded (0) and shield is active. */
    CHECK(ctx->cancel_shield_depth == 3u);
    CHECK(ctx->cancel_shield_deadline == 0u);
    CHECK(keel_task_deadline_ns() == 0u);
    /* Pending cancellation MUST be preserved throughout. */
    CHECK(atomic_load_explicit(&ctx->canceled, memory_order_acquire) == 1u);

    /* Reacquiring a CoMutex succeeds even under the expired outer shield. */
    keel_comutex_t comtx = {0};
    keel_comutex_init(&comtx);
    CHECK(keel_comutex_lock(&comtx, keel_task_ambient_cancel(), 0) == KEEL_WAIT_OK);
    keel_comutex_unlock(&comtx);

    /* Restoring recovers exact prior depth & expired deadline AND keeps canceled=1. */
    kova_cancel_shield_end_unconditional(saved_dl, saved_depth);
    CHECK(ctx->cancel_shield_depth == 2u);
    CHECK(ctx->cancel_shield_deadline == expired_dl);
    CHECK(keel_task_ctx_shield_cancel(ctx)->deadline_ns == (int64_t)expired_dl);
    CHECK(atomic_load_explicit(&ctx->canceled, memory_order_acquire) == 1u);

    keel_sl_swap_ctx(prev_ctx);
    keel_task_ctx_free(ctx);
    printf("  [OK] m5_bug11a_unconditional_shield_reacquire\n");
}

/* ============================================================
 * Checkpoint 6: M5-BUG-11b synchronized channel ABI try ops
 * ============================================================ */
typedef struct {
    keel_chan_i64_t* ch;
    _Atomic int64_t* sum;
    _Atomic int* remaining;
    int64_t start;
    int64_t count;
} chan_i64_arg_t;

static void* chan_i64_producer(void* raw) {
    chan_i64_arg_t* a = (chan_i64_arg_t*)raw;
    for (int64_t i = 0; i < a->count; ++i) {
        while (!keel_chan_i64_try_send(a->ch, a->start + i)) {
            keel_wait_spin_yield();
        }
    }
    return NULL;
}

static void* chan_i64_consumer(void* raw) {
    chan_i64_arg_t* a = (chan_i64_arg_t*)raw;
    int64_t local_sum = 0;
    for (;;) {
        int64_t v = 0;
        if (keel_chan_i64_try_recv(a->ch, &v)) {
            local_sum += v;
            atomic_fetch_sub_explicit(a->remaining, 1, memory_order_acq_rel);
        } else if (atomic_load_explicit(a->remaining, memory_order_acquire) <= 0) {
            break;
        } else {
            keel_wait_spin_yield();
        }
    }
    atomic_fetch_add_explicit(a->sum, local_sum, memory_order_relaxed);
    return NULL;
}

static void test_m5_bug11b_chan_i64_sync(void) {
    keel_chan_i64_t ch;
    keel_chan_i64_init(&ch, 8);
    CHECK(keel_chan_i64_try_send(&ch, 10));
    CHECK(keel_chan_i64_try_send(&ch, 20));
    int64_t v = 0;
    CHECK(keel_chan_i64_try_recv(&ch, &v) && v == 10);
    CHECK(keel_chan_i64_try_recv(&ch, &v) && v == 20);
    CHECK(!keel_chan_i64_try_recv(&ch, &v));

    /* Concurrent 2P/2C stress (TSan verified). */
    enum { PER_PROD = 500, TOTAL = PER_PROD * 2 };
    _Atomic int64_t sum = 0;
    _Atomic int remaining = TOTAL;
    chan_i64_arg_t p0 = {.ch = &ch, .start = 1, .count = PER_PROD};
    chan_i64_arg_t p1 = {.ch = &ch, .start = 1 + PER_PROD, .count = PER_PROD};
    chan_i64_arg_t c0 = {.ch = &ch, .sum = &sum, .remaining = &remaining};
    chan_i64_arg_t c1 = {.ch = &ch, .sum = &sum, .remaining = &remaining};
    pthread_t th[4];
    CHECK(pthread_create(&th[0], NULL, chan_i64_producer, &p0) == 0);
    CHECK(pthread_create(&th[1], NULL, chan_i64_producer, &p1) == 0);
    CHECK(pthread_create(&th[2], NULL, chan_i64_consumer, &c0) == 0);
    CHECK(pthread_create(&th[3], NULL, chan_i64_consumer, &c1) == 0);
    for (int i = 0; i < 4; ++i) pthread_join(th[i], NULL);
    int64_t expected = (int64_t)TOTAL * (TOTAL + 1) / 2;
    CHECK(atomic_load_explicit(&sum, memory_order_acquire) == expected);
    keel_chan_i64_free(&ch);

    printf("  [OK] m5_bug11b_chan_i64_sync\n");
}

/* ============================================================
 * Checkpoint 7: VT-Opt 1 decoupled single_wait frames
 * ============================================================ */
typedef struct {
    keel_coro_frame_hdr_t hdr;
    keel_mpmc_chan_t* ch;
    int64_t val;
    int32_t st;
    int step;
} sw_reuse_frame_t;

static int32_t sw_reuse_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sw_reuse_frame_t* f = (sw_reuse_frame_t*)h;
    if (f->step == 0 || f->step == 1) {
        ++f->step;
        keel_coro_frame_hdr_t* child = keel_sl_mpmc_chan_recv_wait_init(ctx, f->ch, &f->val, NULL, 0, &f->st);
        if (child) return KEEL_POLL_TAILCALL;
    }
    if (f->step == 2) {
        CHECK(f->st == KEEL_WAIT_OK && f->val == 11);
        f->step = 3;
        keel_coro_frame_hdr_t* child = keel_sl_mpmc_chan_recv_wait_init(ctx, f->ch, &f->val, NULL, 0, &f->st);
        if (child) return KEEL_POLL_TAILCALL;
    }
    CHECK(f->st == KEEL_WAIT_OK && f->val == 22);
    CHECK(ctx->single_wait != NULL);
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t sw_reuse_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)h; (void)ctx;
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* sw_reuse_sched_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    sw_reuse_frame_t* f = (sw_reuse_frame_t*)arg;
    CHECK(keel_task_ctx_cold_ro(ctx) == NULL);
    CHECK(keel_task_ctx_single_wait_peek(ctx) == NULL);
    f->step = 1;
    keel_coro_frame_link(ctx, &f->hdr, sw_reuse_resume, sw_reuse_destroy,
                         "sw_reuse_sched", sizeof(f->hdr), 0);
    return &f->hdr;
}

static void test_vt_opt1_decoupled_single_wait(void) {
    /* 1. Standalone block_on_frame: single_wait freed at teardown; cold balanced. */
    kova_sl_slab_stats_reset();
    keel_mpmc_chan_t* ch = keel_mpmc_chan_create(2);
    CHECK(ch != NULL);
    CHECK(keel_mpmc_chan_try_send(ch, 11));
    CHECK(keel_mpmc_chan_try_send(ch, 22));

    keel_task_ctx_t ctx;
    keel_task_ctx_init(&ctx, 4096);
    CHECK(keel_task_ctx_cold_ro(&ctx) == NULL);
    CHECK(keel_task_ctx_single_wait_peek(&ctx) == NULL);

    sw_reuse_frame_t frame;
    memset(&frame, 0, sizeof(frame));
    frame.ch = ch;
    frame.step = 1;
    keel_coro_frame_link(&ctx, &frame.hdr, sw_reuse_resume, sw_reuse_destroy,
                         "sw_reuse", sizeof(frame), 0);
    keel_sl_block_on_frame(&ctx, &frame.hdr);

    /* Wait frame released at block_on teardown! */
    CHECK(keel_task_ctx_single_wait_peek(&ctx) == NULL);
    keel_task_ctx_destroy(&ctx);

    kova_sl_slab_stats_t st;
    kova_sl_slab_stats_read(&st);
    CHECK(st.wait_frame_allocs == 1u);
    CHECK(st.wait_frame_frees == 1u);
    CHECK(st.cold_allocs == st.cold_frees);
    CHECK(st.sizeof_task_cold < 1200u);

    /* 2. Scheduled task: single_wait allocated lazily with ZERO cold allocation! */
    kova_sl_slab_stats_reset();
    CHECK(keel_mpmc_chan_try_send(ch, 11));
    CHECK(keel_mpmc_chan_try_send(ch, 22));
    keel_sl_sched_t* sched = keel_sl_sched_create(1, 4);
    CHECK(sched != NULL);
    memset(&frame, 0, sizeof(frame));
    frame.ch = ch;
    CHECK(keel_sl_sched_spawn_frame(sched, sw_reuse_sched_init, &frame, NULL) == 0);
    CHECK(keel_sl_sched_wait_idle(sched, keel_monotonic_now_ns() + 5000000000ULL) == 1);
    keel_sl_sched_destroy(sched);

    kova_sl_slab_stats_read(&st);
    CHECK(st.wait_frame_allocs == 1u);
    CHECK(st.wait_frame_frees == 1u);
    CHECK(st.cold_allocs == 0u);
    CHECK(st.cold_frees == 0u);

    keel_mpmc_chan_destroy(ch);
    printf("  [OK] vt_opt1_decoupled_single_wait (cold=%zuB wait_frame=%zuB)\n",
           st.sizeof_task_cold, st.sizeof_wait_frame);
}

/* ============================================================
 * Checkpoint 8: VT-Opt 2a timer sleep entry slab pool
 * ============================================================ */
extern void kova_sl_tw_stats_reset(void);
extern void kova_sl_tw_stats_read(uint64_t* armed, uint64_t* fired, uint64_t* canceled);
extern void kova_sl_tw_pool_stats_read(uint64_t* hits, uint64_t* slab_allocs,
                                       uint64_t* remote_frees, size_t* retained_bytes);

typedef struct {
    keel_coro_frame_hdr_t hdr;
    int64_t ns;
    int32_t out;
    int step;
    _Atomic int* done;
} tw_pool_sleep_t;

static int32_t tw_pool_sleep_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    tw_pool_sleep_t* t = (tw_pool_sleep_t*)h;
    if (t->step == 0) {
        t->step = 1;
        keel_coro_frame_hdr_t* child = keel_sl_sleep_init(ctx, t->ns, &t->out);
        if (child) return KEEL_POLL_TAILCALL;
    }
    atomic_fetch_add_explicit(t->done, 1, memory_order_release);
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t tw_pool_sleep_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)h; (void)ctx;
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* tw_pool_sleep_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    tw_pool_sleep_t* t = (tw_pool_sleep_t*)arg;
    t->step = 0;
    keel_coro_frame_link(ctx, &t->hdr, tw_pool_sleep_resume, tw_pool_sleep_destroy,
                         "tw_pool_sleep", sizeof(t->hdr), 0);
    return &t->hdr;
}

static void test_vt_opt2a_timer_sleep_pool(void) {
    kova_sl_tw_stats_reset();
    keel_sl_sched_t* sched = keel_sl_sched_create(2, 128);
    CHECK(sched != NULL);
    enum { N = 64 };
    _Atomic int done = 0;
    tw_pool_sleep_t tasks[N];
    for (int round = 0; round < 2; ++round) {
        atomic_store_explicit(&done, 0, memory_order_release);
        for (int i = 0; i < N; ++i) {
            memset(&tasks[i], 0, sizeof(tasks[i]));
            tasks[i].ns = 2000000; /* 2 ms */
            tasks[i].done = &done;
            CHECK(keel_sl_sched_spawn_frame(sched, tw_pool_sleep_init, &tasks[i], NULL) == 0);
        }
        CHECK(keel_sl_sched_wait_idle(sched, keel_monotonic_now_ns() + 5000000000ULL) == 1);
        CHECK(atomic_load_explicit(&done, memory_order_acquire) == N);
    }
    keel_sl_sched_destroy(sched);

    uint64_t armed = 0, fired = 0, canceled = 0;
    kova_sl_tw_stats_read(&armed, &fired, &canceled);
    uint64_t hits = 0, slab_allocs = 0, remote_frees = 0;
    size_t retained = 999;
    kova_sl_tw_pool_stats_read(&hits, &slab_allocs, &remote_frees, &retained);
    CHECK(armed == 2 * N);
    CHECK(fired == 2 * N);
    CHECK(slab_allocs <= 2u); /* at most 1 batch slab per worker! */
    CHECK(hits >= armed - slab_allocs);
    CHECK(retained == 0u);
    printf("  [OK] vt_opt2a_timer_sleep_pool (armed=%" PRIu64 " hits=%" PRIu64
           " slabs=%" PRIu64 " remote_frees=%" PRIu64 " retained=%zu)\n",
           armed, hits, slab_allocs, remote_frees, retained);
}

/* ============================================================
 * Checkpoint 9: VT-Opt 2b sub-tick deadlines (no early fire)
 * ============================================================ */
static void subtick_fire_cb(kova_tw_entry_t* entry, void* arg) {
    (void)entry;
    atomic_fetch_add_explicit((_Atomic int*)arg, 1, memory_order_release);
}

static void test_vt_opt2b_subtick_deadlines(void) {
    kova_timer_wheel_t* tw = calloc(1, sizeof(*tw));
    CHECK(tw != NULL);
    uint64_t base = 1000ULL * KOVA_TW_TICK_NS; /* tick 1000 */
    CHECK(kova_timer_wheel_init(tw, base));

    /* Case A: 250 us delta within tick 1000 -> target_tick = 1001, wake = 1001 ms */
    _Atomic int fired_a = 0;
    kova_tw_entry_t ea = {.on_fire = subtick_fire_cb, .arg = &fired_a};
    uint64_t dl_a = base + 250000ULL;
    kova_timer_wheel_insert_owner(tw, &ea, dl_a, base);
    CHECK(ea.in_wheel == 1u && ea.slot == (1001u & (KOVA_TW_SLOTS - 1u)));
    CHECK(kova_timer_wheel_next_deadline(tw) == 1001ULL * KOVA_TW_TICK_NS);
    CHECK(kova_timer_wheel_tick(tw, dl_a - 1ULL) == 0u);
    CHECK(atomic_load_explicit(&fired_a, memory_order_acquire) == 0);
    CHECK(kova_timer_wheel_tick(tw, 1001ULL * KOVA_TW_TICK_NS) == 1u);
    CHECK(atomic_load_explicit(&fired_a, memory_order_acquire) == 1);

    /* Case B: 300 us delta crossing 1002 ms boundary -> target_tick = 1003 (NOT clamped to 1002!) */
    _Atomic int fired_b = 0;
    kova_tw_entry_t eb = {.on_fire = subtick_fire_cb, .arg = &fired_b};
    uint64_t now_b = 1001ULL * KOVA_TW_TICK_NS + 900000ULL;
    uint64_t dl_b = 1002ULL * KOVA_TW_TICK_NS + 200000ULL;
    kova_timer_wheel_insert_owner(tw, &eb, dl_b, now_b);
    CHECK(eb.in_wheel == 1u && eb.slot == (1003u & (KOVA_TW_SLOTS - 1u)));
    CHECK(kova_timer_wheel_next_deadline(tw) == 1003ULL * KOVA_TW_TICK_NS);
    CHECK(kova_timer_wheel_tick(tw, 1002ULL * KOVA_TW_TICK_NS) == 0u);
    CHECK(kova_timer_wheel_tick(tw, dl_b - 1ULL) == 0u);
    CHECK(atomic_load_explicit(&fired_b, memory_order_acquire) == 0);
    CHECK(kova_timer_wheel_tick(tw, 1003ULL * KOVA_TW_TICK_NS) == 1u);
    CHECK(atomic_load_explicit(&fired_b, memory_order_acquire) == 1);

    /* Case C: horizon edge routes safely to overflow instead of slot aliasing. */
    _Atomic int fired_c = 0;
    kova_tw_entry_t ec = {.on_fire = subtick_fire_cb, .arg = &fired_c};
    uint64_t now_c = 1003ULL * KOVA_TW_TICK_NS + 500000ULL;
    uint64_t dl_c = now_c + KOVA_TW_HORIZON_NS;
    kova_timer_wheel_insert_owner(tw, &ec, dl_c, now_c);
    CHECK(ec.in_overflow == 1u && ec.in_wheel == 0u);
    CHECK(kova_timer_wheel_tick(tw, dl_c - 1ULL) == 0u);
    CHECK(kova_timer_wheel_tick(tw, dl_c) == 1u);
    CHECK(atomic_load_explicit(&fired_c, memory_order_acquire) == 1);

    kova_timer_wheel_destroy(tw);
    free(tw);
    printf("  [OK] vt_opt2b_subtick_deadlines\n");
}

/* ============================================================
 * Checkpoint 10: VT-Opt 3 owner-local dispatch fast path
 * ============================================================ */
extern uint64_t kova_ws_local_publish_elided(keel_ws_sched_t* pool);
extern void* kova_sl_sched_raw_ptr(uintptr_t handle);

typedef struct {
    keel_coro_frame_hdr_t hdr;
    keel_mpmc_chan_t* ch;
    int64_t val;
    int32_t st;
    int step;
    int remaining;
    bool is_sender;
    _Atomic int* done;
} ping_pong_task_t;

static int32_t ping_pong_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    ping_pong_task_t* t = (ping_pong_task_t*)h;
    while (t->remaining > 0) {
        if (t->step == 0) {
            t->step = 1;
            keel_coro_frame_hdr_t* child = t->is_sender
                ? keel_sl_mpmc_chan_send_wait_init(ctx, t->ch, t->remaining, NULL, 0, &t->st)
                : keel_sl_mpmc_chan_recv_wait_init(ctx, t->ch, &t->val, NULL, 0, &t->st);
            if (child) return KEEL_POLL_TAILCALL;
        }
        CHECK(t->st == KEEL_WAIT_OK);
        t->step = 0;
        --t->remaining;
    }
    atomic_fetch_add_explicit(t->done, 1, memory_order_release);
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t ping_pong_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)h; (void)ctx;
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* ping_pong_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    ping_pong_task_t* t = (ping_pong_task_t*)arg;
    t->step = 0;
    keel_coro_frame_link(ctx, &t->hdr, ping_pong_resume, ping_pong_destroy,
                         "ping_pong", sizeof(t->hdr), 0);
    return &t->hdr;
}

static void test_vt_opt3_owner_local_dispatch(void) {
    /* 1-worker ping-pong: elided owner-local run_next notifications MUST occur. */
    keel_mpmc_chan_t* ch = keel_mpmc_chan_create(0); /* rendezvous forces wake handoffs */
    CHECK(ch != NULL);
    keel_sl_sched_t* s1 = keel_sl_sched_create(1, 16);
    CHECK(s1 != NULL);
    _Atomic int done = 0;
    ping_pong_task_t sender = {.ch = ch, .remaining = 64, .is_sender = true, .done = &done};
    ping_pong_task_t receiver = {.ch = ch, .remaining = 64, .is_sender = false, .done = &done};
    CHECK(keel_sl_sched_spawn_frame(s1, ping_pong_init, &receiver, NULL) == 0);
    CHECK(keel_sl_sched_spawn_frame(s1, ping_pong_init, &sender, NULL) == 0);
    CHECK(keel_sl_sched_wait_idle(s1, keel_monotonic_now_ns() + 5000000000ULL) == 1);
    CHECK(atomic_load_explicit(&done, memory_order_acquire) == 2);
    /* Read elided count from s1's underlying ws pool at offset KOVA_S_POOL (24). */
    void* raw1 = kova_sl_sched_raw_ptr((uintptr_t)s1);
    CHECK(raw1 != NULL);
    keel_ws_sched_t* p1 = *(keel_ws_sched_t**)((uint8_t*)raw1 + 24);
    uint64_t elided1 = kova_ws_local_publish_elided(p1);
    keel_sl_sched_destroy(s1);
    CHECK(elided1 > 0u);

    /* 2-worker ping-pong: MUST NOT elide idle notifications (elided == 0)! */
    keel_sl_sched_t* s2 = keel_sl_sched_create(2, 16);
    CHECK(s2 != NULL);
    atomic_store_explicit(&done, 0, memory_order_release);
    memset(&sender, 0, sizeof(sender));
    memset(&receiver, 0, sizeof(receiver));
    sender = (ping_pong_task_t){.ch = ch, .remaining = 64, .is_sender = true, .done = &done};
    receiver = (ping_pong_task_t){.ch = ch, .remaining = 64, .is_sender = false, .done = &done};
    CHECK(keel_sl_sched_spawn_frame(s2, ping_pong_init, &receiver, NULL) == 0);
    CHECK(keel_sl_sched_spawn_frame(s2, ping_pong_init, &sender, NULL) == 0);
    CHECK(keel_sl_sched_wait_idle(s2, keel_monotonic_now_ns() + 5000000000ULL) == 1);
    CHECK(atomic_load_explicit(&done, memory_order_acquire) == 2);
    void* raw2 = kova_sl_sched_raw_ptr((uintptr_t)s2);
    CHECK(raw2 != NULL);
    keel_ws_sched_t* p2 = *(keel_ws_sched_t**)((uint8_t*)raw2 + 24);
    uint64_t elided2 = kova_ws_local_publish_elided(p2);
    keel_sl_sched_destroy(s2);
    CHECK(elided2 == 0u);

    keel_mpmc_chan_destroy(ch);
    printf("  [OK] vt_opt3_owner_local_dispatch (1w_elided=%" PRIu64 " 2w_elided=%" PRIu64 ")\n",
           elided1, elided2);
}

/* ============================================================
 * Astra High R1 Regression Tests (P0 #2, P1 #4, P1 #5, P1 #6, P1 #7)
 * ============================================================ */
extern keel_sl_sched_t* kova_sl_attach(keel_ws_sched_t* pool, size_t max_tasks);
extern size_t kova_sl_tw_pool_live_count(void);

static void test_p0_2_attached_pool_timer_teardown(void) {
    kova_sl_tw_stats_reset();
    size_t live_before = kova_sl_tw_pool_live_count();
    for (int iter = 0; iter < 8; ++iter) {
        keel_ws_sched_t* pool = keel_ws_sched_create(1, 32);
        CHECK(pool != NULL);
        keel_sl_sched_t* sched = kova_sl_attach(pool, 32);
        CHECK(sched != NULL);
        _Atomic int done = 0;
        tw_pool_sleep_t sleep_task;
        memset(&sleep_task, 0, sizeof(sleep_task));
        sleep_task.ns = 180000000; /* 180 ms -> enters worker wheel */
        sleep_task.done = &done;
        uint64_t armed_before = 0;
        kova_sl_tw_stats_read(&armed_before, NULL, NULL);
        CHECK(keel_sl_sched_spawn_frame(sched, tw_pool_sleep_init, &sleep_task, NULL) == 0);
        uint64_t deadline = keel_monotonic_now_ns() + 5000000000ULL;
        for (;;) {
            uint64_t armed_now = 0;
            kova_sl_tw_stats_read(&armed_now, NULL, NULL);
            if (armed_now > armed_before) break;
            CHECK(keel_monotonic_now_ns() < deadline);
            keel_wait_spin_yield();
        }
        /* Destroy stackless scheduler BEFORE externally owned worker pool (manager.kova order)! */
        keel_sl_sched_destroy(sched);
        keel_ws_sched_destroy(pool);
    }
    uint64_t hits = 0, slabs = 0, remote = 0;
    size_t retained = 999;
    kova_sl_tw_pool_stats_read(&hits, &slabs, &remote, &retained);
    CHECK(kova_sl_tw_pool_live_count() == live_before);
    CHECK(retained == 0u);
    printf("  [OK] p0_2_attached_pool_timer_teardown (live=%zu retained=%zu)\n",
           kova_sl_tw_pool_live_count(), retained);
}

typedef struct {
    void* lock;
    bool is_rw;
    _Atomic bool held;
} unlock_later_arg_t;

static void* unlock_later_thread(void* raw) {
    unlock_later_arg_t* a = (unlock_later_arg_t*)raw;
    if (a->is_rw) CHECK(keel_rwlock_write_lock((keel_rwlock_t*)a->lock));
    else CHECK(keel_mutex_lock((keel_mutex_t*)a->lock));
    atomic_store_explicit(&a->held, true, memory_order_release);
    uint64_t deadline = keel_monotonic_now_ns() + 5000000000ULL;
    while (kova_sl_lock_waiter_count_for_test(a->lock) < 1u) {
        CHECK(keel_monotonic_now_ns() < deadline);
        keel_wait_spin_yield();
    }
    if (a->is_rw) keel_rwlock_write_unlock((keel_rwlock_t*)a->lock);
    else keel_mutex_unlock((keel_mutex_t*)a->lock);
    return NULL;
}

typedef struct {
    keel_coro_frame_hdr_t hdr;
    void* lock;
    bool is_rw;
    bool acquired;
    int step;
} block_on_lock_frame_t;

static void test_p1_4_standalone_block_on_contended_lock(void) {
    /* 1. Contended mutex initialized directly on standalone ctx BEFORE block_on_frame
     *    attaches sync_wait (deferred enrollment path!). */
    keel_mutex_t mtx;
    keel_mutex_init(&mtx);
    unlock_later_arg_t ua = {.lock = &mtx, .is_rw = false, .held = false};
    pthread_t th;
    CHECK(pthread_create(&th, NULL, unlock_later_thread, &ua) == 0);
    while (!atomic_load_explicit(&ua.held, memory_order_acquire)) keel_wait_spin_yield();
    keel_task_ctx_t ctx;
    keel_task_ctx_init(&ctx, 4096);
    block_on_lock_frame_t root = {.lock = &mtx, .is_rw = false, .step = 1};
    keel_coro_frame_hdr_t* child = keel_sl_mutex_lock_init(&ctx, &mtx, &root.acquired);
    CHECK(child != NULL); /* deferred enrollment! */
    keel_sl_block_on_frame(&ctx, child);
    pthread_join(th, NULL);
    CHECK(root.acquired);
    /* block_on_guard_cleanup automatically unwound the acquired lock cleanup! */
    CHECK(atomic_load_explicit(&mtx.locked, memory_order_acquire) == 0);
    keel_task_ctx_destroy(&ctx);

    /* 2. Contended rwlock write initialized directly on standalone ctx BEFORE block_on_frame. */
    keel_rwlock_t rw;
    keel_rwlock_init(&rw);
    unlock_later_arg_t rwa = {.lock = &rw, .is_rw = true, .held = false};
    CHECK(pthread_create(&th, NULL, unlock_later_thread, &rwa) == 0);
    while (!atomic_load_explicit(&rwa.held, memory_order_acquire)) keel_wait_spin_yield();
    keel_task_ctx_init(&ctx, 4096);
    block_on_lock_frame_t rw_root = {.lock = &rw, .is_rw = true, .step = 1};
    child = keel_sl_rwlock_write_lock_init(&ctx, &rw, &rw_root.acquired);
    CHECK(child != NULL);
    keel_sl_block_on_frame(&ctx, child);
    pthread_join(th, NULL);
    CHECK(rw_root.acquired);
    CHECK(atomic_load_explicit(&rw.state, memory_order_acquire) == 0);
    keel_task_ctx_destroy(&ctx);

    printf("  [OK] p1_4_standalone_block_on_contended_lock\n");
}

typedef struct {
    keel_rwlock_t* rw;
    _Atomic int* readers_inside;
    _Atomic int* max_readers;
    _Atomic int* done;
    _Atomic bool* release_readers;
    int my_order;
    _Atomic int* seq;
} cohort_reader_arg_t;

static void* cohort_reader_thread(void* raw) {
    cohort_reader_arg_t* a = (cohort_reader_arg_t*)raw;
    CHECK(keel_rwlock_read_lock(a->rw));
    int inside = atomic_fetch_add_explicit(a->readers_inside, 1, memory_order_acq_rel) + 1;
    int prev_max = atomic_load_explicit(a->max_readers, memory_order_relaxed);
    while (inside > prev_max &&
           !atomic_compare_exchange_weak_explicit(a->max_readers, &prev_max, inside,
                                                  memory_order_relaxed, memory_order_relaxed)) {
    }
    atomic_fetch_add_explicit(a->done, 1, memory_order_release);
    while (!atomic_load_explicit(a->release_readers, memory_order_acquire)) {
        keel_wait_spin_yield();
    }
    atomic_fetch_sub_explicit(a->readers_inside, 1, memory_order_acq_rel);
    keel_rwlock_read_unlock(a->rw);
    return NULL;
}

static void test_p1_5_reader_cohort_over_32(void) {
    enum { READERS = 44 };
    keel_rwlock_t rw;
    keel_rwlock_init(&rw);
    CHECK(keel_rwlock_write_lock(&rw));
    _Atomic int inside = 0, max_r = 0, done = 0;
    _Atomic bool release_readers = false;
    pthread_t rth[READERS];
    cohort_reader_arg_t rargs[READERS];
    for (int i = 0; i < READERS; ++i) {
        rargs[i] = (cohort_reader_arg_t){
            .rw = &rw, .readers_inside = &inside, .max_readers = &max_r,
            .done = &done, .release_readers = &release_readers,
        };
        CHECK(pthread_create(&rth[i], NULL, cohort_reader_thread, &rargs[i]) == 0);
    }
    uint64_t deadline = keel_monotonic_now_ns() + 5000000000ULL;
    while (kova_sl_lock_waiter_count_for_test(&rw) < READERS) {
        CHECK(keel_monotonic_now_ns() < deadline);
        keel_wait_spin_yield();
    }
    /* Queue a trailing writer behind all 44 readers. */
    _Atomic int seq = 0;
    _Atomic bool w_started = false;
    rw_order_arg_t wa = {.rw = &rw, .seq = &seq, .started = &w_started, .my_order = -1};
    pthread_t wth;
    CHECK(pthread_create(&wth, NULL, rw_writer_thread, &wa) == 0);
    while (kova_sl_lock_waiter_count_for_test(&rw) < READERS + 1) {
        CHECK(keel_monotonic_now_ns() < deadline);
        keel_wait_spin_yield();
    }
    /* Release write lock: ALL 44 readers MUST wake & enter concurrently (no dropped >32 batch)! */
    keel_rwlock_write_unlock(&rw);
    while (atomic_load_explicit(&done, memory_order_acquire) < READERS) {
        CHECK(keel_monotonic_now_ns() < deadline);
        keel_wait_spin_yield();
    }
    CHECK(atomic_load_explicit(&max_r, memory_order_acquire) == READERS);
    atomic_store_explicit(&release_readers, true, memory_order_release);
    for (int i = 0; i < READERS; ++i) pthread_join(rth[i], NULL);
    pthread_join(wth, NULL);
    CHECK(wa.my_order == 0);
    printf("  [OK] p1_5_reader_cohort_over_32 (max_concurrent=%d/%d)\n",
           atomic_load_explicit(&max_r, memory_order_acquire), READERS);
}

static _Atomic bool g_p1_6_entered;
static _Atomic bool g_p1_6_allow_return;

static int64_t p1_6_slow_42(void* arg) {
    (void)arg;
    atomic_store_explicit(&g_p1_6_entered, true, memory_order_release);
    while (!atomic_load_explicit(&g_p1_6_allow_return, memory_order_acquire)) {
        keel_wait_spin_yield();
    }
    return 42;
}

static void test_p1_6_sl_offload_post_completion_cancel(void) {
    void* pool = kova_offload_default_pool();
    CHECK(pool != NULL);
    atomic_store_explicit(&g_p1_6_entered, false, memory_order_release);
    atomic_store_explicit(&g_p1_6_allow_return, false, memory_order_release);

    keel_task_ctx_t ctx;
    keel_task_ctx_init(&ctx, 4096);
    int64_t result = -1;
    int32_t status = -1;
    keel_coro_frame_hdr_t* frame = keel_sl_offload_run_init(
        &ctx, pool, p1_6_slow_42, NULL, NULL, &result, &status);
    CHECK(frame != NULL);

    /* Wait until worker is RUNNING, allow it to return 42, wait until DONE,
     * THEN mark task canceled and resume sl_offload_resume! */
    uint64_t deadline = keel_monotonic_now_ns() + 5000000000ULL;
    while (!atomic_load_explicit(&g_p1_6_entered, memory_order_acquire)) {
        CHECK(keel_monotonic_now_ns() < deadline);
        keel_wait_spin_yield();
    }
    atomic_store_explicit(&g_p1_6_allow_return, true, memory_order_release);
    /* R2 P1 #4: Wait deterministically until worker publishes DONE && READY. */
    while (atomic_load_explicit(&ctx.wait_phase, memory_order_acquire) != KEEL_SL_WAIT_READY) {
        CHECK(keel_monotonic_now_ns() < deadline);
        keel_wait_spin_yield();
    }

    atomic_store_explicit(&ctx.canceled, 1u, memory_order_release);
    keel_sl_block_on_frame(&ctx, frame);
    keel_task_ctx_destroy(&ctx);

    CHECK(status == (int32_t)KEEL_IO_OK);
    CHECK(result == 42);
    printf("  [OK] p1_6_sl_offload_post_completion_cancel (status=%d result=%" PRId64 ")\n",
           status, result);
}

static void test_p1_7_timer_uint64_max_boundary(void) {
    kova_timer_wheel_t* tw = calloc(1, sizeof(*tw));
    CHECK(tw != NULL);
    uint64_t base = UINT64_MAX - 5000000ULL; /* within 5 ms of UINT64_MAX */
    CHECK(kova_timer_wheel_init(tw, base));

    _Atomic int fired_a = 0, fired_b = 0;
    uint64_t dl_a = UINT64_MAX - 100000ULL; /* ceil tick * 1ms overflows UINT64_MAX! */
    uint64_t dl_b = UINT64_MAX - 1ULL;      /* ceil tick * 1ms overflows UINT64_MAX! */
    kova_tw_entry_t ea = {.on_fire = subtick_fire_cb, .arg = &fired_a};
    kova_tw_entry_t eb = {.on_fire = subtick_fire_cb, .arg = &fired_b};
    kova_timer_wheel_insert_owner(tw, &ea, dl_a, base);
    kova_timer_wheel_insert_owner(tw, &eb, dl_b, base);
    CHECK(ea.in_overflow == 1u && ea.in_wheel == 0u);
    CHECK(eb.in_overflow == 1u && eb.in_wheel == 0u);
    CHECK(kova_timer_wheel_next_deadline(tw) == dl_a);

    CHECK(kova_timer_wheel_tick(tw, dl_a - 1ULL) == 0u);
    CHECK(kova_timer_wheel_tick(tw, dl_a) == 1u);
    CHECK(atomic_load_explicit(&fired_a, memory_order_acquire) == 1);
    CHECK(kova_timer_wheel_next_deadline(tw) == dl_b);

    CHECK(kova_timer_wheel_tick(tw, dl_b - 1ULL) == 0u);
    CHECK(kova_timer_wheel_tick(tw, dl_b) == 1u);
    CHECK(atomic_load_explicit(&fired_b, memory_order_acquire) == 1);
    CHECK(kova_timer_wheel_next_deadline(tw) == UINT64_MAX);

    kova_timer_wheel_destroy(tw);
    free(tw);
    printf("  [OK] p1_7_timer_uint64_max_boundary\n");
}

static int64_t r2_fast_77(void* arg) {
    (void)arg;
    return 77;
}

typedef struct {
    keel_coro_frame_hdr_t hdr;
    int done;
    int64_t sum;
    int iters;
} r2_nested_offload_frame_t;

static int32_t r2_nested_offload_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    r2_nested_offload_frame_t* f = (r2_nested_offload_frame_t*)h;
    void* pool = kova_offload_default_pool();
    CHECK(pool != NULL);
    for (int i = 0; i < f->iters; ++i) {
        int64_t res = 0;
        int32_t st = -1;
        keel_coro_frame_hdr_t* inner = keel_sl_offload_run_init(
            ctx, pool, r2_fast_77, NULL, NULL, &res, &st);
        CHECK(inner != NULL);
        /* Nested block_on installs & drops inner sync_wait on the SAME ctx while
         * the offload worker completes and notifies via keel_sl_sync_wait_acquire. */
        keel_sl_block_on_frame(ctx, inner);
        CHECK(st == (int32_t)KEEL_IO_OK);
        CHECK(res == 77);
        f->sum += res;
    }
    f->done = 1;
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t r2_nested_noop_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)h;
    (void)ctx;
    return KEEL_POLL_READY;
}

static void test_r2_p0_2_nested_block_on_offload_lifetime(void) {
    keel_task_ctx_t ctx;
    keel_task_ctx_init(&ctx, 4096);
    r2_nested_offload_frame_t root = {0};
    root.hdr.resume_fn = r2_nested_offload_resume;
    root.hdr.destroy_fn = r2_nested_noop_destroy;
    root.iters = 64;
    keel_sl_block_on_frame(&ctx, &root.hdr);
    CHECK(root.done == 1);
    CHECK(root.sum == 64LL * 77LL);
    keel_task_ctx_destroy(&ctx);
    printf("  [OK] r2_p0_2_nested_block_on_offload_lifetime (iters=64)\n");
}

typedef struct {
    keel_coro_frame_hdr_t hdr;
    keel_mutex_t* mtx;
    keel_rwlock_t* rw;
    bool mtx_ok;
    bool rw_ok;
} r2_nested_lock_frame_t;

static int32_t r2_nested_lock_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    r2_nested_lock_frame_t* f = (r2_nested_lock_frame_t*)h;
    /* Outer block_on has ALREADY installed ctx->sync_wait! Initialize contended
     * lock frames on the SAME ctx and drive each via a nested block_on_frame. */
    unlock_later_arg_t ua = {.lock = f->mtx, .is_rw = false, .held = false};
    pthread_t th;
    CHECK(pthread_create(&th, NULL, unlock_later_thread, &ua) == 0);
    while (!atomic_load_explicit(&ua.held, memory_order_acquire)) keel_wait_spin_yield();
    keel_coro_frame_hdr_t* child = keel_sl_mutex_lock_init(ctx, f->mtx, &f->mtx_ok);
    CHECK(child != NULL);
    keel_sl_block_on_frame(ctx, child);
    pthread_join(th, NULL);
    CHECK(f->mtx_ok);
    CHECK(atomic_load_explicit(&f->mtx->locked, memory_order_acquire) == 0);

    unlock_later_arg_t rwa = {.lock = f->rw, .is_rw = true, .held = false};
    CHECK(pthread_create(&th, NULL, unlock_later_thread, &rwa) == 0);
    while (!atomic_load_explicit(&rwa.held, memory_order_acquire)) keel_wait_spin_yield();
    child = keel_sl_rwlock_write_lock_init(ctx, f->rw, &f->rw_ok);
    CHECK(child != NULL);
    keel_sl_block_on_frame(ctx, child);
    pthread_join(th, NULL);
    CHECK(f->rw_ok);
    CHECK(atomic_load_explicit(&f->rw->state, memory_order_acquire) == 0);

    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static void test_r2_p0_3_nested_block_on_contended_lock(void) {
    keel_mutex_t mtx;
    keel_mutex_init(&mtx);
    keel_rwlock_t rw;
    keel_rwlock_init(&rw);
    keel_task_ctx_t ctx;
    keel_task_ctx_init(&ctx, 4096);
    r2_nested_lock_frame_t root = {0};
    root.hdr.resume_fn = r2_nested_lock_resume;
    root.hdr.destroy_fn = r2_nested_noop_destroy;
    root.mtx = &mtx;
    root.rw = &rw;
    keel_sl_block_on_frame(&ctx, &root.hdr);
    CHECK(root.mtx_ok && root.rw_ok);
    keel_task_ctx_destroy(&ctx);
    printf("  [OK] r2_p0_3_nested_block_on_contended_lock\n");
}


/* ============================================================================
 * M5-BUG-1: Scheduler destroy/cancel unwinds ctx->cleanup_top in LIFO order
 * ============================================================================ */

typedef struct {
    _Atomic int entered;
    _Atomic int seq;
    _Atomic int outer_ran;
    _Atomic int inner_ran;
    _Atomic int outer_order;
    _Atomic int inner_order;
    _Atomic int outer_reason;
    _Atomic int inner_reason;
    _Atomic int outer_ctx_bound;
    _Atomic int inner_ctx_bound;
    _Atomic int normal_ran;
} m5_bug1_state_t;

typedef struct {
    m5_bug1_state_t* st;
    int is_inner;
} m5_bug1_cb_arg_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    m5_bug1_state_t* st;
    keel_cleanup_node_t outer_node;
    keel_cleanup_node_t inner_node;
    m5_bug1_cb_arg_t outer_arg;
    m5_bug1_cb_arg_t inner_arg;
    int pushed;
} m5_bug1_frame_t;

static void m5_bug1_cleanup_cb(void* raw, keel_cleanup_reason_t reason) {
    m5_bug1_cb_arg_t* arg = (m5_bug1_cb_arg_t*)raw;
    int ord = atomic_fetch_add_explicit(&arg->st->seq, 1, memory_order_acq_rel) + 1;
    int bound = keel_sl_current_ctx() != NULL ? 1 : 0;
    if (arg->is_inner) {
        atomic_fetch_add_explicit(&arg->st->inner_ran, 1, memory_order_acq_rel);
        atomic_store_explicit(&arg->st->inner_order, ord, memory_order_release);
        atomic_store_explicit(&arg->st->inner_reason, (int)reason, memory_order_release);
        atomic_store_explicit(&arg->st->inner_ctx_bound, bound, memory_order_release);
    } else {
        atomic_fetch_add_explicit(&arg->st->outer_ran, 1, memory_order_acq_rel);
        atomic_store_explicit(&arg->st->outer_order, ord, memory_order_release);
        atomic_store_explicit(&arg->st->outer_reason, (int)reason, memory_order_release);
        atomic_store_explicit(&arg->st->outer_ctx_bound, bound, memory_order_release);
    }
}

static int32_t m5_bug1_park_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    m5_bug1_frame_t* f = (m5_bug1_frame_t*)h;
    if (!f->pushed) {
        f->pushed = 1;
        f->outer_arg = (m5_bug1_cb_arg_t){.st = f->st, .is_inner = 0};
        f->inner_arg = (m5_bug1_cb_arg_t){.st = f->st, .is_inner = 1};
        keel_cleanup_push(&f->outer_node, KEEL_CLEANUP_KIND_DEFER, m5_bug1_cleanup_cb, &f->outer_arg);
        keel_cleanup_push(&f->inner_node, KEEL_CLEANUP_KIND_DEFER, m5_bug1_cleanup_cb, &f->inner_arg);
        atomic_store_explicit(&f->st->entered, 1, memory_order_release);
    }
    return keel_sl_park_commit(ctx, KEEL_SL_PARK_WAIT_OP, 0, NULL, NULL);
}

static int32_t m5_bug1_normal_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)ctx;
    m5_bug1_frame_t* f = (m5_bug1_frame_t*)h;
    f->outer_arg = (m5_bug1_cb_arg_t){.st = f->st, .is_inner = 0};
    keel_cleanup_push(&f->outer_node, KEEL_CLEANUP_KIND_DEFER, m5_bug1_cleanup_cb, &f->outer_arg);
    keel_cleanup_unwind_to(NULL, KEEL_CLEANUP_NORMAL);
    atomic_store_explicit(&f->st->normal_ran, 1, memory_order_release);
    return KEEL_POLL_READY;
}

static int32_t m5_bug1_noop_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)h;
    (void)ctx;
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* m5_bug1_park_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    m5_bug1_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(f != NULL);
    memset(f, 0, sizeof(*f));
    f->st = (m5_bug1_state_t*)arg;
    keel_coro_frame_link(ctx, &f->hdr, m5_bug1_park_resume, m5_bug1_noop_destroy,
                         "m5_bug1_park", sizeof(*f), flags);
    return &f->hdr;
}

static keel_coro_frame_hdr_t* m5_bug1_normal_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    m5_bug1_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(f != NULL);
    memset(f, 0, sizeof(*f));
    f->st = (m5_bug1_state_t*)arg;
    keel_coro_frame_link(ctx, &f->hdr, m5_bug1_normal_resume, m5_bug1_noop_destroy,
                         "m5_bug1_normal", sizeof(*f), flags);
    return &f->hdr;
}

static void test_m5_bug1_sched_destroy_unwinds_cleanup_top(void) {
    /* 1. Pooled scheduler destroy unwinds suspended task cleanup_top in LIFO order. */
    {
        m5_bug1_state_t st = {0};
        keel_sl_sched_t* sched = keel_sl_sched_create(2, 16);
        CHECK(sched != NULL);
        CHECK(keel_sl_sched_spawn_frame(sched, m5_bug1_park_init, &st, NULL) == 0);
        uint64_t dl = keel_monotonic_now_ns() + 5000000000ULL;
        while (!atomic_load_explicit(&st.entered, memory_order_acquire)) {
            CHECK(keel_monotonic_now_ns() < dl);
            sched_yield();
        }
        keel_sl_sched_destroy(sched);
        CHECK(atomic_load(&st.inner_ran) == 1);
        CHECK(atomic_load(&st.outer_ran) == 1);
        CHECK(atomic_load(&st.inner_order) == 1 && atomic_load(&st.outer_order) == 2);
        CHECK(atomic_load(&st.inner_reason) == (int)KEEL_CLEANUP_CANCEL);
        CHECK(atomic_load(&st.outer_reason) == (int)KEEL_CLEANUP_CANCEL);
        CHECK(atomic_load(&st.inner_ctx_bound) == 1 && atomic_load(&st.outer_ctx_bound) == 1);
    }

    /* 2. Normal completion + release does not double-unwind. */
    {
        m5_bug1_state_t st = {0};
        keel_sl_sched_t* sched = keel_sl_sched_create(1, 16);
        CHECK(sched != NULL);
        CHECK(keel_sl_sched_spawn_frame(sched, m5_bug1_normal_init, &st, NULL) == 0);
        CHECK(keel_sl_sched_wait_idle(sched, keel_monotonic_now_ns() + 5000000000ULL) == 1);
        keel_sl_sched_destroy(sched);
        CHECK(atomic_load(&st.normal_ran) == 1);
        CHECK(atomic_load(&st.outer_ran) == 1);
        CHECK(atomic_load(&st.outer_reason) == (int)KEEL_CLEANUP_NORMAL);
    }

    printf("  [OK] m5_bug1_sched_destroy_unwinds_cleanup_top\n");
}

/* ============================================================================
 * M5-BUG-2: Async cleanup child resume + scheduler continuation + local wait_link
 * ============================================================================ */

typedef struct {
    _Atomic int parent_resumes;
    _Atomic int parent_destroys;
    _Atomic int inner_destroys;
    _Atomic int cleanup_resumes;
    _Atomic int cleanup_destroys;
    _Atomic int park_cancel_calls;
    _Atomic int inner_parked;
    _Atomic int cleanup_parked;
    _Atomic int saw_wait_linked;
    _Atomic int grandparent_resumes;
    _Atomic int grandparent_destroys;
    _Atomic int parent_in_cleanup_resumed;
    _Atomic(keel_task_ctx_t*) parked_ctx;
    _Atomic uint32_t parked_gen;
    int park_on_cleanup;
} m5_bug2_state_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    m5_bug2_state_t* st;
    int stage;
} m5_bug2_frame_t;

static void m5_bug2_park_cancel_cb(void* raw) {
    m5_bug2_state_t* st = (m5_bug2_state_t*)raw;
    atomic_fetch_add_explicit(&st->park_cancel_calls, 1, memory_order_acq_rel);
}

static int32_t m5_bug2_cleanup_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    m5_bug2_frame_t* f = (m5_bug2_frame_t*)h;
    int n = atomic_fetch_add_explicit(&f->st->cleanup_resumes, 1, memory_order_acq_rel) + 1;
    if (n == 1) {
        if (f->st->park_on_cleanup) {
            int32_t rc = keel_sl_park_commit(ctx, KEEL_SL_PARK_WAIT_OP, 0, NULL, NULL);
            uint32_t gen = ctx->sched_task_view ? kova_sl_task_wait_gen(ctx->sched_task_view) : 0u;
            atomic_store_explicit(&f->st->parked_ctx, ctx, memory_order_release);
            atomic_store_explicit(&f->st->parked_gen, gen, memory_order_release);
            atomic_store_explicit(&f->st->cleanup_parked, 1, memory_order_release);
            return rc;
        }
        return KEEL_POLL_PENDING;
    }
    return KEEL_POLL_READY;
}

static int32_t m5_bug2_cleanup_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    m5_bug2_frame_t* f = (m5_bug2_frame_t*)h;
    atomic_fetch_add_explicit(&f->st->cleanup_destroys, 1, memory_order_acq_rel);
    uint32_t flags = h->flags;
    keel_task_frame_free(ctx, f, sizeof(*f), flags);
    return KEEL_POLL_READY;
}

static int32_t m5_bug2_inner_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    m5_bug2_frame_t* f = (m5_bug2_frame_t*)h;
    atomic_store_explicit(&f->st->parked_ctx, ctx, memory_order_release);
    int32_t rc = keel_sl_park_commit(ctx, KEEL_SL_PARK_WAIT_OP, 0, m5_bug2_park_cancel_cb, f->st);
    atomic_store_explicit(&f->st->inner_parked, 1, memory_order_release);
    return rc;
}

static int32_t m5_bug2_inner_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    m5_bug2_frame_t* f = (m5_bug2_frame_t*)h;
    int n = atomic_fetch_add_explicit(&f->st->inner_destroys, 1, memory_order_acq_rel) + 1;
    if (n == 1) {
        /* Tailcall an unmarked async-cleanup child frame above the cancelling inner frame. */
        uint32_t flags = 0;
        m5_bug2_frame_t* child = keel_task_frame_alloc(ctx, sizeof(*child), &flags);
        CHECK(child != NULL);
        memset(child, 0, sizeof(*child));
        child->st = f->st;
        keel_coro_frame_link(ctx, &child->hdr, m5_bug2_cleanup_resume, m5_bug2_cleanup_destroy,
                             "m5_bug2_cleanup", sizeof(*child), flags);
        return KEEL_POLL_TAILCALL;
    }
    uint32_t flags = h->flags;
    keel_task_frame_free(ctx, f, sizeof(*f), flags);
    return KEEL_POLL_READY;
}

static int32_t m5_bug2_parent_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)ctx;
    m5_bug2_frame_t* f = (m5_bug2_frame_t*)h;
    atomic_fetch_add_explicit(&f->st->parent_resumes, 1, memory_order_acq_rel);
    return KEEL_POLL_READY;
}

static int32_t m5_bug2_parent_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    m5_bug2_frame_t* f = (m5_bug2_frame_t*)h;
    atomic_fetch_add_explicit(&f->st->parent_destroys, 1, memory_order_acq_rel);
    uint32_t flags = h->flags;
    keel_task_frame_free(ctx, f, sizeof(*f), flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* m5_bug2_sched_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    m5_bug2_state_t* st = (m5_bug2_state_t*)arg;
    uint32_t pflags = 0;
    m5_bug2_frame_t* parent = keel_task_frame_alloc(ctx, sizeof(*parent), &pflags);
    CHECK(parent != NULL);
    memset(parent, 0, sizeof(*parent));
    parent->st = st;
    keel_coro_frame_link(ctx, &parent->hdr, m5_bug2_parent_resume, m5_bug2_parent_destroy,
                         "m5_bug2_parent", sizeof(*parent), pflags);

    uint32_t iflags = 0;
    m5_bug2_frame_t* inner = keel_task_frame_alloc(ctx, sizeof(*inner), &iflags);
    CHECK(inner != NULL);
    memset(inner, 0, sizeof(*inner));
    inner->st = st;
    keel_coro_frame_link(ctx, &inner->hdr, m5_bug2_inner_resume, m5_bug2_inner_destroy,
                         "m5_bug2_inner", sizeof(*inner), iflags);
    return &inner->hdr;
}

static void test_m5_bug2a_trampoline_cancel_resumes_async_cleanup_child(void) {
    m5_bug2_state_t st = {0};
    keel_task_ctx_t* ctx = keel_task_ctx_create(4096);
    CHECK(ctx != NULL);

    uint32_t pflags = 0;
    m5_bug2_frame_t* parent = keel_task_frame_alloc(ctx, sizeof(*parent), &pflags);
    CHECK(parent != NULL);
    memset(parent, 0, sizeof(*parent));
    parent->st = &st;
    keel_coro_frame_link(ctx, &parent->hdr, m5_bug2_parent_resume, m5_bug2_parent_destroy,
                         "m5_bug2_parent", sizeof(*parent), pflags);

    uint32_t iflags = 0;
    m5_bug2_frame_t* inner = keel_task_frame_alloc(ctx, sizeof(*inner), &iflags);
    CHECK(inner != NULL);
    memset(inner, 0, sizeof(*inner));
    inner->st = &st;
    keel_coro_frame_link(ctx, &inner->hdr, m5_bug2_inner_resume, m5_bug2_inner_destroy,
                         "m5_bug2_inner", sizeof(*inner), iflags);

    /* First cancel: inner tailcalls async cleanup child; child resumes (not destroys) and returns PENDING. */
    CHECK(keel_sl_trampoline_cancel(ctx) == KEEL_POLL_PENDING);
    CHECK(atomic_load(&st.inner_destroys) == 1);
    CHECK(atomic_load(&st.cleanup_resumes) == 1);
    CHECK(atomic_load(&st.cleanup_destroys) == 0);
    CHECK(atomic_load(&st.parent_resumes) == 0 && atomic_load(&st.parent_destroys) == 0);

    /* Second cancel resume: child completes via resume_fn + destroy_fn, inner finishes, parent cancels (never resumes). */
    CHECK(keel_sl_trampoline_cancel(ctx) == KEEL_POLL_READY);
    CHECK(atomic_load(&st.cleanup_resumes) == 2);
    CHECK(atomic_load(&st.cleanup_destroys) == 1);
    CHECK(atomic_load(&st.inner_destroys) == 2);
    CHECK(atomic_load(&st.parent_resumes) == 0);
    CHECK(atomic_load(&st.parent_destroys) == 1);
    CHECK(ctx->active_frame == NULL);

    keel_task_ctx_free(ctx);
    printf("  [OK] m5_bug2a_trampoline_cancel_resumes_async_cleanup_child\n");
}

extern int32_t kova_sl_wait_wake_gen(void* view, int32_t status, uint32_t expected_gen);

static void* m5_bug2_waker_thread(void* raw) {
    m5_bug2_state_t* st = (m5_bug2_state_t*)raw;
    uint64_t dl = keel_monotonic_now_ns() + 5000000000ULL;
    while (!atomic_load_explicit(&st->cleanup_parked, memory_order_acquire)) {
        CHECK(keel_monotonic_now_ns() < dl);
        sched_yield();
    }
    keel_task_ctx_t* ctx = atomic_load_explicit(&st->parked_ctx, memory_order_acquire);
    uint32_t gen = atomic_load_explicit(&st->parked_gen, memory_order_acquire);
    CHECK(ctx != NULL && ctx->sched_task_view != NULL && gen != 0u);
    keel_sl_task_layout_t* task = (keel_sl_task_layout_t*)ctx->sched_task_view;
    while (atomic_load_explicit(&task->run.wait_linked, memory_order_acquire) == 0u) {
        CHECK(keel_monotonic_now_ns() < dl);
        sched_yield();
    }
    CHECK(atomic_load_explicit(&task->run.wait_linked, memory_order_acquire) == 1u);
    atomic_store_explicit(&st->saw_wait_linked, 1, memory_order_release);
    CHECK(kova_sl_wait_wake_gen(ctx->sched_task_view, 0, gen) == 1);
    return NULL;
}

static void* m5_bug2d_waker_thread(void* raw) {
    m5_bug2_state_t* st = (m5_bug2_state_t*)raw;
    uint64_t dl = keel_monotonic_now_ns() + 5000000000ULL;
    while (!atomic_load_explicit(&st->cleanup_parked, memory_order_acquire)) {
        CHECK(keel_monotonic_now_ns() < dl);
        sched_yield();
    }
    keel_task_ctx_t* ctx = atomic_load_explicit(&st->parked_ctx, memory_order_acquire);
    uint32_t gen = atomic_load_explicit(&st->parked_gen, memory_order_acquire);
    CHECK(ctx != NULL && ctx->sched_task_view != NULL && gen != 0u);
    keel_sl_task_layout_t* task = (keel_sl_task_layout_t*)ctx->sched_task_view;
    /* R2 P1 #4: Wait until BOTH wait_linked == 1 AND destroying == 2 so the
     * wake is guaranteed to arrive AFTER shutdown recognized active cleanup. */
    while (atomic_load_explicit(&task->run.wait_linked, memory_order_acquire) == 0u ||
           atomic_load_explicit(&task->run.destroying, memory_order_acquire) != 2u) {
        CHECK(keel_monotonic_now_ns() < dl);
        sched_yield();
    }
    atomic_store_explicit(&st->saw_wait_linked, 1, memory_order_release);
    CHECK(kova_sl_wait_wake_gen(ctx->sched_task_view, 0, gen) == 1);
    return NULL;
}

static void test_m5_bug2bc_sched_async_cleanup_and_local_wait_link(void) {
    /* 1. Pooled scheduler: wakeup during async cleanup resumes continuation without re-cancelling. */
    {
        m5_bug2_state_t st = {.park_on_cleanup = 1};
        keel_sl_sched_t* sched = keel_sl_sched_create(2, 16);
        CHECK(sched != NULL);
        CHECK(keel_sl_sched_spawn_frame(sched, m5_bug2_sched_init, &st, NULL) == 0);
        uint64_t dl = keel_monotonic_now_ns() + 5000000000ULL;
        while (!atomic_load_explicit(&st.inner_parked, memory_order_acquire)) {
            CHECK(keel_monotonic_now_ns() < dl);
            sched_yield();
        }
        pthread_t waker;
        CHECK(pthread_create(&waker, NULL, m5_bug2_waker_thread, &st) == 0);
        keel_sl_sched_destroy(sched);
        CHECK(pthread_join(waker, NULL) == 0);
        CHECK(atomic_load(&st.saw_wait_linked) == 1);
        CHECK(atomic_load(&st.park_cancel_calls) == 1);
        CHECK(atomic_load(&st.cleanup_resumes) == 2);
        CHECK(atomic_load(&st.cleanup_destroys) == 1);
        CHECK(atomic_load(&st.inner_destroys) == 2);
        CHECK(atomic_load(&st.parent_resumes) == 0);
        CHECK(atomic_load(&st.parent_destroys) == 1);
    }

    /* 2. Local scheduler: sl_destroy_idle links park_kind=3/deadline=0 via sl_wait_link and drains without deadlock. */
    {
        m5_bug2_state_t st = {.park_on_cleanup = 1};
        keel_sl_sched_t* sched = keel_sl_sched_create_local(16);
        CHECK(sched != NULL);
        CHECK(keel_sl_sched_spawn_frame(sched, m5_bug2_sched_init, &st, NULL) == 0);
        /* Drive local scheduler briefly until inner parks (wait_idle times out with 0). */
        (void)keel_sl_sched_wait_idle(sched, keel_monotonic_now_ns() + 20000000ULL);
        CHECK(atomic_load_explicit(&st.inner_parked, memory_order_acquire) == 1);

        pthread_t waker;
        CHECK(pthread_create(&waker, NULL, m5_bug2_waker_thread, &st) == 0);
        keel_sl_sched_destroy(sched);
        CHECK(pthread_join(waker, NULL) == 0);
        CHECK(atomic_load(&st.saw_wait_linked) == 1);
        CHECK(atomic_load(&st.park_cancel_calls) == 1);
        CHECK(atomic_load(&st.cleanup_resumes) == 2);
        CHECK(atomic_load(&st.cleanup_destroys) == 1);
        CHECK(atomic_load(&st.inner_destroys) == 2);
        CHECK(atomic_load(&st.parent_resumes) == 0);
        CHECK(atomic_load(&st.parent_destroys) == 1);
    }

    printf("  [OK] m5_bug2bc_sched_async_cleanup_and_local_wait_link\n");
}

/* ============================================================================
 * M5-BUG-1 R1 P0: Suspended task with active task-local `with` binding
 * ============================================================================ */

typedef struct {
    _Atomic int entered;
    _Atomic int destroy_saw_binding;
    _Atomic int destroy_cleared_after_pop;
    _Atomic int outer_orphan_ran;
    _Atomic int seq;
    _Atomic int pop_seq;
    _Atomic int orphan_seq;
} m5_bug1_tl_state_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    m5_bug1_tl_state_t* st;
    keel_cleanup_node_t orphan_node;
    int64_t binding;
    int pushed;
} m5_bug1_tl_frame_t;

static void m5_bug1_tl_orphan_cb(void* raw, keel_cleanup_reason_t reason) {
    (void)reason;
    m5_bug1_tl_state_t* st = (m5_bug1_tl_state_t*)raw;
    int ord = atomic_fetch_add_explicit(&st->seq, 1, memory_order_acq_rel) + 1;
    atomic_store_explicit(&st->orphan_seq, ord, memory_order_release);
    atomic_fetch_add_explicit(&st->outer_orphan_ran, 1, memory_order_acq_rel);
}

static int32_t m5_bug1_tl_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    m5_bug1_tl_frame_t* f = (m5_bug1_tl_frame_t*)h;
    if (!f->pushed) {
        f->pushed = 1;
        /* Push an outer raw native cleanup node, then a task-local binding on top. */
        keel_cleanup_push(&f->orphan_node, KEEL_CLEANUP_KIND_DEFER, m5_bug1_tl_orphan_cb, f->st);
        keel_str_t val = keel_str_from_static("req-m5b", 7);
        f->binding = keel_task_local_push(2, (int64_t)(intptr_t)&val);
        CHECK(f->binding != 0);
        atomic_store_explicit(&f->st->entered, 1, memory_order_release);
    }
    return keel_sl_park_commit(ctx, KEEL_SL_PARK_WAIT_OP, 0, NULL, NULL);
}

static int32_t m5_bug1_tl_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    m5_bug1_tl_frame_t* f = (m5_bug1_tl_frame_t*)h;
    keel_str_t got = {0};
    bool found = keel_task_local_get(2, (int64_t)(intptr_t)&got);
    if (found && keel_str_len(got) == 7 && memcmp(keel_str_data(&got), "req-m5b", 7) == 0) {
        atomic_store_explicit(&f->st->destroy_saw_binding, 1, memory_order_release);
    }
    if (found) keel_str_release(got);
    /* Compiler-generated destructor calls keel_task_local_pop: must NOT trap! */
    int64_t binding = f->binding;
    f->binding = 0;
    keel_task_local_pop(binding);
    int ord = atomic_fetch_add_explicit(&f->st->seq, 1, memory_order_acq_rel) + 1;
    atomic_store_explicit(&f->st->pop_seq, ord, memory_order_release);
    keel_str_t after = {0};
    if (!keel_task_local_get(2, (int64_t)(intptr_t)&after)) {
        atomic_store_explicit(&f->st->destroy_cleared_after_pop, 1, memory_order_release);
    } else {
        keel_str_release(after);
    }
    uint32_t flags = h->flags;
    keel_task_frame_free(ctx, f, sizeof(*f), flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* m5_bug1_tl_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    m5_bug1_tl_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(f != NULL);
    memset(f, 0, sizeof(*f));
    f->st = (m5_bug1_tl_state_t*)arg;
    keel_coro_frame_link(ctx, &f->hdr, m5_bug1_tl_resume, m5_bug1_tl_destroy,
                         "m5_bug1_tl", sizeof(*f), flags);
    return &f->hdr;
}

static void test_m5_bug1_task_local_with_no_double_pop(void) {
    m5_bug1_tl_state_t st = {0};
    keel_sl_sched_t* sched = keel_sl_sched_create(2, 16);
    CHECK(sched != NULL);
    CHECK(keel_sl_sched_spawn_frame(sched, m5_bug1_tl_init, &st, NULL) == 0);
    uint64_t dl = keel_monotonic_now_ns() + 5000000000ULL;
    while (!atomic_load_explicit(&st.entered, memory_order_acquire)) {
        CHECK(keel_monotonic_now_ns() < dl);
        sched_yield();
    }
    keel_sl_sched_destroy(sched);
    CHECK(atomic_load(&st.destroy_saw_binding) == 1);
    CHECK(atomic_load(&st.destroy_cleared_after_pop) == 1);
    CHECK(atomic_load(&st.outer_orphan_ran) == 1);
    /* Task-local pop inside destroy_fn happened strictly BEFORE outer orphan unwind! */
    CHECK(atomic_load(&st.pop_seq) == 1 && atomic_load(&st.orphan_seq) == 2);
    printf("  [OK] m5_bug1_task_local_with_no_double_pop\n");
}

/* ============================================================================
 * M5-BUG-2 R1 P0: Shutdown during suspended normal-return async defer
 * ============================================================================ */

static int32_t m5_bug2d_grandparent_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)ctx;
    m5_bug2_frame_t* f = (m5_bug2_frame_t*)h;
    atomic_fetch_add_explicit(&f->st->grandparent_resumes, 1, memory_order_acq_rel);
    return KEEL_POLL_READY;
}

static int32_t m5_bug2d_grandparent_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    m5_bug2_frame_t* f = (m5_bug2_frame_t*)h;
    atomic_fetch_add_explicit(&f->st->grandparent_destroys, 1, memory_order_acq_rel);
    uint32_t flags = h->flags;
    keel_task_frame_free(ctx, f, sizeof(*f), flags);
    return KEEL_POLL_READY;
}

static int32_t m5_bug2d_defer_child_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    m5_bug2_frame_t* f = (m5_bug2_frame_t*)h;
    int n = atomic_fetch_add_explicit(&f->st->cleanup_resumes, 1, memory_order_acq_rel) + 1;
    if (n == 1) {
        int32_t rc = keel_sl_park_commit(ctx, KEEL_SL_PARK_WAIT_OP, 0,
                                         m5_bug2_park_cancel_cb, f->st);
        uint32_t gen = ctx->sched_task_view ? kova_sl_task_wait_gen(ctx->sched_task_view) : 0u;
        atomic_store_explicit(&f->st->parked_ctx, ctx, memory_order_release);
        atomic_store_explicit(&f->st->parked_gen, gen, memory_order_release);
        atomic_store_explicit(&f->st->cleanup_parked, 1, memory_order_release);
        return rc;
    }
    CHECK(atomic_load_explicit(&f->st->park_cancel_calls, memory_order_acquire) == 0);
    keel_sl_park_clear(ctx);
    return KEEL_POLL_READY;
}

static int32_t m5_bug2d_normal_parent_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    m5_bug2_frame_t* f = (m5_bug2_frame_t*)h;
    int n = atomic_fetch_add_explicit(&f->st->parent_resumes, 1, memory_order_acq_rel) + 1;
    if (n == 1) {
        /* Normal-return path enters async defer (NO KEEL_CORO_HDR_CANCELLING set!). */
        keel_sl_cleanup_claim();
        keel_sl_cleanup_enter();
        uint32_t cflags = 0;
        m5_bug2_frame_t* child = keel_task_frame_alloc(ctx, sizeof(*child), &cflags);
        CHECK(child != NULL);
        memset(child, 0, sizeof(*child));
        child->st = f->st;
        keel_coro_frame_link(ctx, &child->hdr, m5_bug2d_defer_child_resume, m5_bug2_cleanup_destroy,
                             "m5_bug2d_defer_child", sizeof(*child), cflags);
        return KEEL_POLL_TAILCALL;
    }
    /* Resumed after async defer child finished: close cleanup claim/depth cleanly. */
    atomic_store_explicit(&f->st->parent_in_cleanup_resumed, 1, memory_order_release);
    keel_sl_cleanup_leave();
    keel_sl_cleanup_finish();
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* m5_bug2d_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    m5_bug2_state_t* st = (m5_bug2_state_t*)arg;
    uint32_t gflags = 0;
    m5_bug2_frame_t* gp = keel_task_frame_alloc(ctx, sizeof(*gp), &gflags);
    CHECK(gp != NULL);
    memset(gp, 0, sizeof(*gp));
    gp->st = st;
    keel_coro_frame_link(ctx, &gp->hdr, m5_bug2d_grandparent_resume, m5_bug2d_grandparent_destroy,
                         "m5_bug2d_gp", sizeof(*gp), gflags);

    uint32_t pflags = 0;
    m5_bug2_frame_t* parent = keel_task_frame_alloc(ctx, sizeof(*parent), &pflags);
    CHECK(parent != NULL);
    memset(parent, 0, sizeof(*parent));
    parent->st = st;
    keel_coro_frame_link(ctx, &parent->hdr, m5_bug2d_normal_parent_resume, m5_bug2_parent_destroy,
                         "m5_bug2d_parent", sizeof(*parent), pflags);
    return &parent->hdr;
}

static void test_m5_bug2d_shutdown_during_normal_async_defer(void) {
    /* 1. Pooled scheduler */
    {
        m5_bug2_state_t st = {0};
        keel_sl_sched_t* sched = keel_sl_sched_create(2, 16);
        CHECK(sched != NULL);
        CHECK(keel_sl_sched_spawn_frame(sched, m5_bug2d_init, &st, NULL) == 0);
        uint64_t dl = keel_monotonic_now_ns() + 5000000000ULL;
        while (!atomic_load_explicit(&st.cleanup_parked, memory_order_acquire)) {
            CHECK(keel_monotonic_now_ns() < dl);
            sched_yield();
        }
        pthread_t waker;
        CHECK(pthread_create(&waker, NULL, m5_bug2d_waker_thread, &st) == 0);
        keel_sl_sched_destroy(sched);
        CHECK(pthread_join(waker, NULL) == 0);
        CHECK(atomic_load(&st.saw_wait_linked) == 1);
        CHECK(atomic_load(&st.park_cancel_calls) == 0);
        CHECK(atomic_load(&st.cleanup_resumes) == 2);
        CHECK(atomic_load(&st.cleanup_destroys) == 1);
        CHECK(atomic_load(&st.parent_in_cleanup_resumed) == 1);
        CHECK(atomic_load(&st.parent_destroys) == 1);
        CHECK(atomic_load(&st.grandparent_resumes) == 0);
        CHECK(atomic_load(&st.grandparent_destroys) == 1);
    }

    /* 2. Local scheduler */
    {
        m5_bug2_state_t st = {0};
        keel_sl_sched_t* sched = keel_sl_sched_create_local(16);
        CHECK(sched != NULL);
        CHECK(keel_sl_sched_spawn_frame(sched, m5_bug2d_init, &st, NULL) == 0);
        (void)keel_sl_sched_wait_idle(sched, keel_monotonic_now_ns() + 20000000ULL);
        CHECK(atomic_load_explicit(&st.cleanup_parked, memory_order_acquire) == 1);
        pthread_t waker;
        CHECK(pthread_create(&waker, NULL, m5_bug2d_waker_thread, &st) == 0);
        keel_sl_sched_destroy(sched);
        CHECK(pthread_join(waker, NULL) == 0);
        CHECK(atomic_load(&st.saw_wait_linked) == 1);
        CHECK(atomic_load(&st.park_cancel_calls) == 0);
        CHECK(atomic_load(&st.cleanup_resumes) == 2);
        CHECK(atomic_load(&st.cleanup_destroys) == 1);
        CHECK(atomic_load(&st.parent_in_cleanup_resumed) == 1);
        CHECK(atomic_load(&st.parent_destroys) == 1);
        CHECK(atomic_load(&st.grandparent_resumes) == 0);
        CHECK(atomic_load(&st.grandparent_destroys) == 1);
    }

    printf("  [OK] m5_bug2d_shutdown_during_normal_async_defer\n");
}

/* ============================================================================
 * R2 P0 #1: Pooled shutdown during short timed sleep inside normal async defer
 * ============================================================================ */

typedef struct {
    _Atomic int defer_sleeping;
    _Atomic int defer_finished;
    _Atomic int gp_resumes;
    _Atomic int gp_destroys;
    uint64_t sleep_deadline_ns;
} r2_p0_1_state_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    r2_p0_1_state_t* st;
    int step;
} r2_p0_1_frame_t;

static int32_t r2_p0_1_gp_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)ctx;
    r2_p0_1_frame_t* f = (r2_p0_1_frame_t*)h;
    atomic_fetch_add_explicit(&f->st->gp_resumes, 1, memory_order_acq_rel);
    return KEEL_POLL_READY;
}

static int32_t r2_p0_1_gp_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    r2_p0_1_frame_t* f = (r2_p0_1_frame_t*)h;
    atomic_fetch_add_explicit(&f->st->gp_destroys, 1, memory_order_acq_rel);
    uint32_t flags = h->flags;
    keel_task_frame_free(ctx, f, sizeof(*f), flags);
    return KEEL_POLL_READY;
}

static int32_t r2_p0_1_free_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    uint32_t flags = h->flags;
    keel_task_frame_free(ctx, h, sizeof(r2_p0_1_frame_t), flags);
    return KEEL_POLL_READY;
}

static int32_t r2_p0_1_defer_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    r2_p0_1_frame_t* f = (r2_p0_1_frame_t*)h;
    if (f->step == 0) {
        f->step = 1;
        uint64_t dl = keel_monotonic_now_ns() + 40000000ULL; /* 40ms <= 256ms wheel horizon! */
        f->st->sleep_deadline_ns = dl;
        keel_sl_cleanup_claim();
        keel_sl_cleanup_enter();
        atomic_store_explicit(&f->st->defer_sleeping, 1, memory_order_release);
        return keel_sl_park_commit(ctx, KEEL_SL_PARK_TIMER, dl, NULL, NULL);
    }
    if (keel_monotonic_now_ns() < f->st->sleep_deadline_ns) {
        return keel_sl_park_commit(ctx, KEEL_SL_PARK_TIMER, f->st->sleep_deadline_ns, NULL, NULL);
    }
    atomic_store_explicit(&f->st->defer_finished, 1, memory_order_release);
    keel_sl_cleanup_leave();
    keel_sl_cleanup_finish();
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* r2_p0_1_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    r2_p0_1_state_t* st = (r2_p0_1_state_t*)arg;
    uint32_t gflags = 0;
    r2_p0_1_frame_t* gp = keel_task_frame_alloc(ctx, sizeof(*gp), &gflags);
    CHECK(gp != NULL);
    memset(gp, 0, sizeof(*gp));
    gp->st = st;
    keel_coro_frame_link(ctx, &gp->hdr, r2_p0_1_gp_resume, r2_p0_1_gp_destroy,
                         "r2_p0_1_gp", sizeof(*gp), gflags);

    uint32_t pflags = 0;
    r2_p0_1_frame_t* p = keel_task_frame_alloc(ctx, sizeof(*p), &pflags);
    CHECK(p != NULL);
    memset(p, 0, sizeof(*p));
    p->st = st;
    keel_coro_frame_link(ctx, &p->hdr, r2_p0_1_defer_resume, r2_p0_1_free_destroy,
                         "r2_p0_1_defer", sizeof(*p), pflags);
    return &p->hdr;
}

static void test_r2_p0_1_pooled_shutdown_short_defer_sleep(void) {
    r2_p0_1_state_t st = {0};
    keel_sl_sched_t* sched = keel_sl_sched_create(2, 16);
    CHECK(sched != NULL);
    CHECK(keel_sl_sched_spawn_frame(sched, r2_p0_1_init, &st, NULL) == 0);
    uint64_t dl = keel_monotonic_now_ns() + 5000000000ULL;
    while (!atomic_load_explicit(&st.defer_sleeping, memory_order_acquire)) {
        CHECK(keel_monotonic_now_ns() < dl);
        sched_yield();
    }
    keel_sl_sched_destroy(sched);
    CHECK(atomic_load(&st.defer_finished) == 1);
    CHECK(atomic_load(&st.gp_resumes) == 0);
    CHECK(atomic_load(&st.gp_destroys) == 1);
    printf("  [OK] r2_p0_1_pooled_shutdown_short_defer_sleep\n");
}

/* ============================================================================
 * R2 P0 #2 & #3: Heap-backed orphan frame (no UAF) & inner orphan before outer TL
 * ============================================================================ */

typedef struct {
    _Atomic int entered;
    _Atomic int seq;
    _Atomic int inner_orphan_ran;
    _Atomic int inner_orphan_seq;
    _Atomic int outer_saw_binding;
    _Atomic int outer_pop_seq;
    _Atomic int outer_cleared;
} r2_p0_23_state_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    r2_p0_23_state_t* st;
    keel_cleanup_node_t embedded_orphan;
    int64_t binding;
    int pushed;
} r2_p0_23_frame_t;

static void r2_p0_23_orphan_cb(void* raw, keel_cleanup_reason_t reason) {
    (void)reason;
    r2_p0_23_state_t* st = (r2_p0_23_state_t*)raw;
    int ord = atomic_fetch_add_explicit(&st->seq, 1, memory_order_acq_rel) + 1;
    atomic_store_explicit(&st->inner_orphan_seq, ord, memory_order_release);
    atomic_fetch_add_explicit(&st->inner_orphan_ran, 1, memory_order_acq_rel);
}

static int32_t r2_p0_23_inner_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    r2_p0_23_frame_t* f = (r2_p0_23_frame_t*)h;
    if (!f->pushed) {
        f->pushed = 1;
        /* Embedded cleanup node inside a KEEL_CORO_HDR_HEAP_FALLBACK frame! */
        keel_cleanup_push(&f->embedded_orphan, KEEL_CLEANUP_KIND_DEFER, r2_p0_23_orphan_cb, f->st);
        atomic_store_explicit(&f->st->entered, 1, memory_order_release);
    }
    return keel_sl_park_commit(ctx, KEEL_SL_PARK_WAIT_OP, 0, NULL, NULL);
}

static int32_t r2_p0_23_inner_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    uint32_t flags = h->flags;
    /* Intentionally leave embedded_orphan armed; keel_task_frame_free MUST unwind
     * it strictly BEFORE free(h) (no ASan heap-UAF, no outer TL obstruction). */
    keel_task_frame_free(ctx, h, sizeof(r2_p0_23_frame_t), flags);
    return KEEL_POLL_READY;
}

static int32_t r2_p0_23_outer_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    r2_p0_23_frame_t* f = (r2_p0_23_frame_t*)h;
    if (!f->pushed) {
        f->pushed = 1;
        keel_str_t val = keel_str_from_static("req-m5b", 7);
        f->binding = keel_task_local_push(2, (int64_t)(intptr_t)&val);
        CHECK(f->binding != 0);
        uint32_t cflags = KEEL_CORO_HDR_HEAP_FALLBACK;
        r2_p0_23_frame_t* inner = keel_task_frame_alloc(ctx, sizeof(*inner), &cflags);
        CHECK(inner != NULL && (cflags & KEEL_CORO_HDR_HEAP_FALLBACK) != 0);
        memset(inner, 0, sizeof(*inner));
        inner->st = f->st;
        keel_coro_frame_link(ctx, &inner->hdr, r2_p0_23_inner_resume, r2_p0_23_inner_destroy,
                             "r2_p0_23_inner", sizeof(*inner), cflags);
        return KEEL_POLL_TAILCALL;
    }
    return KEEL_POLL_READY;
}

static int32_t r2_p0_23_outer_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    r2_p0_23_frame_t* f = (r2_p0_23_frame_t*)h;
    keel_str_t got = {0};
    bool found = keel_task_local_get(2, (int64_t)(intptr_t)&got);
    if (found && keel_str_len(got) == 7 && memcmp(keel_str_data(&got), "req-m5b", 7) == 0) {
        atomic_store_explicit(&f->st->outer_saw_binding, 1, memory_order_release);
    }
    if (found) keel_str_release(got);
    keel_task_local_pop(f->binding);
    f->binding = 0;
    int ord = atomic_fetch_add_explicit(&f->st->seq, 1, memory_order_acq_rel) + 1;
    atomic_store_explicit(&f->st->outer_pop_seq, ord, memory_order_release);
    keel_str_t after = {0};
    if (!keel_task_local_get(2, (int64_t)(intptr_t)&after)) {
        atomic_store_explicit(&f->st->outer_cleared, 1, memory_order_release);
    } else {
        keel_str_release(after);
    }
    uint32_t flags = h->flags;
    keel_task_frame_free(ctx, f, sizeof(*f), flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* r2_p0_23_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    uint32_t flags = KEEL_CORO_HDR_HEAP_FALLBACK;
    r2_p0_23_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(f != NULL);
    memset(f, 0, sizeof(*f));
    f->st = (r2_p0_23_state_t*)arg;
    keel_coro_frame_link(ctx, &f->hdr, r2_p0_23_outer_resume, r2_p0_23_outer_destroy,
                         "r2_p0_23_outer", sizeof(*f), flags);
    return &f->hdr;
}

static void test_r2_p0_23_heap_orphan_and_outer_task_local(void) {
    r2_p0_23_state_t st = {0};
    keel_sl_sched_t* sched = keel_sl_sched_create(2, 16);
    CHECK(sched != NULL);
    CHECK(keel_sl_sched_spawn_frame(sched, r2_p0_23_init, &st, NULL) == 0);
    uint64_t dl = keel_monotonic_now_ns() + 5000000000ULL;
    while (!atomic_load_explicit(&st.entered, memory_order_acquire)) {
        CHECK(keel_monotonic_now_ns() < dl);
        sched_yield();
    }
    keel_sl_sched_destroy(sched);
    CHECK(atomic_load(&st.inner_orphan_ran) == 1);
    CHECK(atomic_load(&st.outer_saw_binding) == 1);
    CHECK(atomic_load(&st.outer_cleared) == 1);
    CHECK(atomic_load(&st.inner_orphan_seq) == 1 && atomic_load(&st.outer_pop_seq) == 2);
    printf("  [OK] r2_p0_23_heap_orphan_and_outer_task_local\n");
}

/* ============================================================================
 * R3 Regression Tests: P0 #1a, P0 #1b, P0 #2, P1 #3, P2 #4
 * ============================================================================ */

typedef struct {
    _Atomic int cb_calls;
    _Atomic int saw_ctx_bound;
} r3_cb_state_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    r3_cb_state_t* st;
    keel_cleanup_node_t node1;
    keel_cleanup_node_t node2;
} r3_heap_node_frame_t;

static void r3_cb_count(void* raw, keel_cleanup_reason_t reason) {
    (void)reason;
    r3_cb_state_t* st = (r3_cb_state_t*)raw;
    if (keel_sl_current_ctx() != NULL) {
        atomic_fetch_add_explicit(&st->saw_ctx_bound, 1, memory_order_acq_rel);
    }
    atomic_fetch_add_explicit(&st->cb_calls, 1, memory_order_acq_rel);
}

static int32_t r3_noop_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)h;
    (void)ctx;
    return KEEL_POLL_READY;
}

static int32_t r3_noop_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)h;
    (void)ctx;
    return KEEL_POLL_READY;
}

static int32_t r3_free_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    uint32_t flags = h->flags;
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, flags);
    return KEEL_POLL_READY;
}

static void test_r3_p0_1a_unreachable_mark_base_heap_frame(void) {
    r3_cb_state_t st_outer = {0};
    r3_cb_state_t st_inner = {0};
    keel_task_ctx_t* ctx = keel_task_ctx_create(4096);
    CHECK(ctx != NULL);
    keel_task_ctx_t* prev = keel_sl_swap_ctx(ctx);

    uint32_t oflags = KEEL_CORO_HDR_HEAP_FALLBACK;
    r3_heap_node_frame_t* outer = keel_task_frame_alloc(ctx, sizeof(*outer), &oflags);
    CHECK(outer != NULL);
    memset(outer, 0, sizeof(*outer));
    outer->st = &st_outer;
    keel_coro_frame_link(ctx, &outer->hdr, r3_noop_resume, r3_free_destroy,
                         "r3_1a_outer", sizeof(*outer), oflags);
    keel_cleanup_push(&outer->node1, KEEL_CLEANUP_KIND_DEFER, r3_cb_count, &st_outer);

    uint32_t iflags = KEEL_CORO_HDR_HEAP_FALLBACK;
    r3_heap_node_frame_t* inner = keel_task_frame_alloc(ctx, sizeof(*inner), &iflags);
    CHECK(inner != NULL);
    memset(inner, 0, sizeof(*inner));
    inner->st = &st_inner;
    keel_coro_frame_link(ctx, &inner->hdr, r3_noop_resume, r3_free_destroy,
                         "r3_1a_inner", sizeof(*inner), iflags);
    /* Records mark {inner, &outer->node1}. */
    keel_cleanup_push(&inner->node1, KEEL_CLEANUP_KIND_DEFER, r3_cb_count, &st_inner);

    /* Remove outer->node1 mid-chain so inner's mark->base is UNREACHABLE! */
    CHECK(keel_cleanup_try_remove(&outer->node1));

    /* Cancelling inner must still detach+unwind inner->node1 BEFORE free(inner) (no ASan UAF). */
    CHECK(keel_sl_trampoline_cancel(ctx) == KEEL_POLL_READY);
    CHECK(atomic_load(&st_inner.cb_calls) == 1);
    CHECK(atomic_load(&st_outer.cb_calls) == 0);
    CHECK(ctx->cleanup_top == NULL);

    keel_sl_swap_ctx(prev);
    keel_task_ctx_free(ctx);
    printf("  [OK] r3_p0_1a_unreachable_mark_base_heap_frame\n");
}

static void test_r3_p0_1b_stale_child_mark_shadows_ancestor(void) {
    r3_cb_state_t st_outer = {0};
    r3_cb_state_t st_child = {0};
    keel_task_ctx_t* ctx = keel_task_ctx_create(4096);
    CHECK(ctx != NULL);
    keel_task_ctx_t* prev = keel_sl_swap_ctx(ctx);

    /* Part 1: Normal child completion with noop_destroy pops its mark in trampoline_run. */
    uint32_t oflags = KEEL_CORO_HDR_HEAP_FALLBACK;
    r3_heap_node_frame_t* outer = keel_task_frame_alloc(ctx, sizeof(*outer), &oflags);
    CHECK(outer != NULL);
    memset(outer, 0, sizeof(*outer));
    keel_coro_frame_link(ctx, &outer->hdr, r3_noop_resume, r3_free_destroy,
                         "r3_1b_outer", sizeof(*outer), oflags);
    keel_cleanup_push(&outer->node1, KEEL_CLEANUP_KIND_DEFER, r3_cb_count, &st_outer);

    uint32_t cflags = 0;
    r3_heap_node_frame_t* child = keel_task_frame_alloc(ctx, sizeof(*child), &cflags);
    CHECK(child != NULL);
    memset(child, 0, sizeof(*child));
    keel_coro_frame_link(ctx, &child->hdr, r3_noop_resume, r3_noop_destroy,
                         "r3_1b_child", sizeof(*child), cflags);
    keel_cleanup_push(&child->node1, KEEL_CLEANUP_KIND_DEFER, r3_cb_count, &st_child);
    keel_cleanup_pop(&child->node1);
    /* Complete child normally inside trampoline_run (child uses noop_destroy, no frame_free). */
    child->hdr.async_hdr.parent = NULL; /* stop after child */
    CHECK(keel_sl_trampoline_run(ctx) == KEEL_POLL_READY);
    /* Restore outer as active frame; child's mark MUST already be popped by trampoline_run. */
    ctx->active_frame = &outer->hdr;
    ctx->frame_head = &outer->hdr.async_hdr;
    CHECK(keel_sl_trampoline_cancel(ctx) == KEEL_POLL_READY);
    CHECK(atomic_load(&st_outer.cb_calls) == 1);
    CHECK(ctx->cleanup_top == NULL);

    /* Part 2: Even if a stale mark shadows outer at list head, unwinding walks past it
     * and still detaches outer->node1 strictly before free(outer). */
    atomic_store(&st_outer.cb_calls, 0);
    oflags = KEEL_CORO_HDR_HEAP_FALLBACK;
    outer = keel_task_frame_alloc(ctx, sizeof(*outer), &oflags);
    CHECK(outer != NULL);
    memset(outer, 0, sizeof(*outer));
    keel_coro_frame_link(ctx, &outer->hdr, r3_noop_resume, r3_free_destroy,
                         "r3_1b_outer2", sizeof(*outer), oflags);
    keel_cleanup_push(&outer->node1, KEEL_CLEANUP_KIND_DEFER, r3_cb_count, &st_outer);
    keel_task_cold_t* cold = keel_task_ctx_cold(ctx);
    keel_frame_cleanup_mark_t* stale = malloc(sizeof(*stale));
    CHECK(stale != NULL);
    stale->prev = cold->frame_cleanups;
    stale->frame = (keel_coro_frame_hdr_t*)(uintptr_t)0xDEAD0000ULL;
    stale->base = &outer->node1;
    cold->frame_cleanups = stale;

    CHECK(keel_sl_trampoline_cancel(ctx) == KEEL_POLL_READY);
    CHECK(atomic_load(&st_outer.cb_calls) == 1);
    CHECK(ctx->cleanup_top == NULL);

    keel_sl_swap_ctx(prev);
    keel_task_ctx_free(ctx);
    printf("  [OK] r3_p0_1b_stale_child_mark_shadows_ancestor\n");
}

static void test_r3_p0_2_frame_free_null_tls_restore(void) {
    CHECK(keel_sl_current_ctx() == NULL);
    const keel_task_envelope_64b_t* orig_env = keel_obs_task_envelope_current();
    keel_task_ctx_t* ctx = keel_task_ctx_create(4096);
    CHECK(ctx != NULL);

    r3_cb_state_t st = {0};
    uint32_t flags = KEEL_CORO_HDR_HEAP_FALLBACK;
    r3_heap_node_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(f != NULL);
    memset(f, 0, sizeof(*f));
    keel_task_ctx_t* prev = keel_sl_swap_ctx(ctx);
    keel_cleanup_push(&f->node1, KEEL_CLEANUP_KIND_DEFER, r3_cb_count, &st);
    keel_cleanup_push(&f->node2, KEEL_CLEANUP_KIND_DEFER, r3_cb_count, &st);
    keel_sl_swap_ctx(prev);

    CHECK(keel_sl_current_ctx() == NULL);
    /* Free with keel_sl_current_ctx() == NULL and TWO embedded nodes! */
    keel_task_frame_free(ctx, f, sizeof(*f), flags);
    CHECK(atomic_load(&st.cb_calls) == 2);
    CHECK(atomic_load(&st.saw_ctx_bound) == 2);
    CHECK(keel_sl_current_ctx() == NULL);
    CHECK(keel_obs_task_envelope_current() == orig_env);

    keel_task_ctx_free(ctx);
    printf("  [OK] r3_p0_2_frame_free_null_tls_restore\n");
}

typedef struct {
    _Atomic int step0_parked;
    _Atomic int defer_sleeping;
    _Atomic int defer_finished;
    _Atomic(keel_task_ctx_t*) parked_ctx;
    _Atomic uint32_t parked_gen;
    uint64_t stale_dl;
    uint64_t sleep_dl;
    int step;
    int with_wait_op;
} r3_p1_3_state_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    r3_p1_3_state_t* st;
} r3_p1_3_frame_t;

static int32_t r3_p1_3_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    r3_p1_3_frame_t* f = (r3_p1_3_frame_t*)h;
    if (f->st->step == 0) {
        f->st->step = 1;
        /* Arm a long 60s WAIT_OP+deadline first so T_DEADLINE becomes stale in the future. */
        uint64_t stale_dl = keel_monotonic_now_ns() + 60000000000ULL;
        f->st->stale_dl = stale_dl;
        int32_t rc = keel_sl_park_commit(ctx, KEEL_SL_PARK_WAIT_OP, stale_dl, NULL, NULL);
        uint32_t gen = ctx->sched_task_view ? kova_sl_task_wait_gen(ctx->sched_task_view) : 0u;
        atomic_store_explicit(&f->st->parked_ctx, ctx, memory_order_release);
        atomic_store_explicit(&f->st->parked_gen, gen, memory_order_release);
        atomic_store_explicit(&f->st->step0_parked, 1, memory_order_release);
        return rc;
    }
    if (f->st->step == 1) {
        f->st->step = 2;
        keel_sl_task_layout_t* task = (keel_sl_task_layout_t*)ctx->sched_task_view;
        CHECK(task != NULL);
        /* Prove T_DEADLINE genuinely holds the stale +60s future deadline before entering defer. */
        CHECK(task->deadline >= f->st->stale_dl);
        keel_sl_park_clear(ctx);
        /* Now enter normal-return async defer with a short 80ms deadline
         * (action 2: TIMER, or action 3: WAIT_OP + deadline). */
        uint64_t short_dl = keel_monotonic_now_ns() + 80000000ULL;
        f->st->sleep_dl = short_dl;
        keel_sl_cleanup_claim();
        keel_sl_cleanup_enter();
        atomic_store_explicit(&f->st->defer_sleeping, 1, memory_order_release);
        return keel_sl_park_commit(ctx,
                                   f->st->with_wait_op ? KEEL_SL_PARK_WAIT_OP : KEEL_SL_PARK_TIMER,
                                   short_dl, NULL, NULL);
    }
    if (keel_monotonic_now_ns() < f->st->sleep_dl) {
        return keel_sl_park_commit(ctx,
                                   f->st->with_wait_op ? KEEL_SL_PARK_WAIT_OP : KEEL_SL_PARK_TIMER,
                                   f->st->sleep_dl, NULL, NULL);
    }
    keel_sl_task_layout_t* task = (keel_sl_task_layout_t*)ctx->sched_task_view;
    CHECK(task != NULL);
    /* Prove sl_commit_park_locked overwrote T_DEADLINE with short_dl (never kept stale_dl). */
    CHECK(task->deadline == f->st->sleep_dl);
    keel_sl_park_clear(ctx);
    atomic_store_explicit(&f->st->defer_finished, 1, memory_order_release);
    keel_sl_cleanup_leave();
    keel_sl_cleanup_finish();
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* r3_p1_3_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    r3_p1_3_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(f != NULL);
    memset(f, 0, sizeof(*f));
    f->st = (r3_p1_3_state_t*)arg;
    keel_coro_frame_link(ctx, &f->hdr, r3_p1_3_resume, r3_free_destroy,
                         "r3_p1_3", sizeof(*f), flags);
    return &f->hdr;
}

static void test_r3_p1_3_stale_deadline_cleanup_sleep_shutdown(void) {
    /* Verify both action 2 (TIMER) and action 3 (WAIT_OP + deadline) overwrite stale T_DEADLINE. */
    for (int mode = 0; mode < 2; ++mode) {
        r3_p1_3_state_t st = {.with_wait_op = mode};
        keel_sl_sched_t* sched = keel_sl_sched_create(2, 16);
        CHECK(sched != NULL);
        CHECK(keel_sl_sched_spawn_frame(sched, r3_p1_3_init, &st, NULL) == 0);
        uint64_t t0 = keel_monotonic_now_ns();
        uint64_t dl = t0 + 5000000000ULL;
        while (!atomic_load_explicit(&st.step0_parked, memory_order_acquire)) {
            CHECK(keel_monotonic_now_ns() < dl);
            sched_yield();
        }
        keel_task_ctx_t* ctx = atomic_load_explicit(&st.parked_ctx, memory_order_acquire);
        uint32_t gen = atomic_load_explicit(&st.parked_gen, memory_order_acquire);
        CHECK(ctx != NULL && ctx->sched_task_view != NULL && gen != 0u);
        keel_sl_task_layout_t* task = (keel_sl_task_layout_t*)ctx->sched_task_view;
        while (atomic_load_explicit(&task->run.wait_linked, memory_order_acquire) == 0u) {
            CHECK(keel_monotonic_now_ns() < dl);
            sched_yield();
        }
        /* Wake step 0 early so step 1 runs with stale 60s T_DEADLINE already written. */
        CHECK(kova_sl_wait_wake_gen(ctx->sched_task_view, 0, gen) == 1);
        while (!atomic_load_explicit(&st.defer_sleeping, memory_order_acquire)) {
            CHECK(keel_monotonic_now_ns() < dl);
            sched_yield();
        }
        /* Wait until step 1 actually finishes committing the park (state == IDLE) or completes. */
        while (atomic_load_explicit(&task->run.state, memory_order_acquire) != 0u &&
               !atomic_load_explicit(&st.defer_finished, memory_order_acquire)) {
            CHECK(keel_monotonic_now_ns() < dl);
            sched_yield();
        }
        /* Shutdown while normal async defer sleeps 80ms; MUST overwrite stale 60s T_DEADLINE! */
        keel_sl_sched_destroy(sched);
        uint64_t elapsed_ms = (keel_monotonic_now_ns() - t0) / 1000000ULL;
        CHECK(atomic_load(&st.defer_finished) == 1);
        CHECK(elapsed_ms < 5000ULL);
    }
    printf("  [OK] r3_p1_3_stale_deadline_cleanup_sleep_shutdown\n");
}

typedef struct {
    _Atomic int cancel_calls;
    _Atomic int checked;
} r3_p2_4_state_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    r3_p2_4_state_t* st;
} r3_p2_4_frame_t;

static void r3_p2_4_cancel_cb(void* raw) {
    r3_p2_4_state_t* st = (r3_p2_4_state_t*)raw;
    atomic_fetch_add_explicit(&st->cancel_calls, 1, memory_order_acq_rel);
}

static int32_t r3_p2_4_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    r3_p2_4_frame_t* f = (r3_p2_4_frame_t*)h;
    keel_sl_task_layout_t* t = (keel_sl_task_layout_t*)ctx->sched_task_view;
    CHECK(t != NULL);
    keel_sl_sched_layout_t fake_sched = {0};
    atomic_init(&fake_sched.active, (1ULL << 63));
    uintptr_t real_sched = t->sched;
    uint8_t real_destr = atomic_load_explicit(&t->run.destroying, memory_order_acquire);
    uint8_t real_mode = kova_sl_task_get_wait_mode(t);
    uint64_t real_gen = kova_sl_task_get_active_gen(t);

    /* Case A: destroying==2, draining_frames==0, cleanup_depth==0, parked atomic -> cancel_atomic skips cancel_fn. */
    t->sched = (uintptr_t)&fake_sched;
    atomic_store_explicit(&t->run.destroying, 2u, memory_order_release);
    ctx->park_cancel_fn = r3_p2_4_cancel_cb;
    ctx->park_cancel_arg = f->st;
    bool creq = false;
    kova_sl_tc_init(t, false);
    uint64_t gen = kova_sl_tc_begin_arm(t, &creq);
    CHECK(gen != 0ULL);
    kova_sl_task_set_wait_mode(t, KOVA_WAIT_MODE_ATOMIC, gen);
    CHECK(kova_sl_tc_commit_park(t, gen) == KOVA_TC_PARK_PARKED);
    CHECK(kova_sl_task_cancel_atomic(t, true));
    CHECK(atomic_load(&f->st->cancel_calls) == 0);

    /* Case B: destroying==2, active shutdown bit -> try_park_atomic does NOT call cancel_atomic/cancel_fn. */
    kova_sl_tc_init(t, false);
    gen = kova_sl_tc_begin_arm(t, &creq);
    CHECK(gen != 0ULL);
    kova_sl_task_set_wait_mode(t, KOVA_WAIT_MODE_ATOMIC, gen);
    ctx->park_cancel_fn = r3_p2_4_cancel_cb;
    ctx->park_cancel_arg = f->st;
    CHECK(kova_sl_task_try_park_atomic(&fake_sched, t, KEEL_SL_PARK_WAIT_OP));
    CHECK(atomic_load(&f->st->cancel_calls) == 0);

    /* Restore real task/sched state so scheduler completes task cleanly. */
    ctx->park_cancel_fn = NULL;
    ctx->park_cancel_arg = NULL;
    atomic_store_explicit(&ctx->canceled, 0u, memory_order_release);
    atomic_store_explicit(&t->run.destroying, real_destr, memory_order_release);
    kova_sl_task_set_wait_mode(t, real_mode, real_gen);
    kova_sl_tc_init(t, false);
    t->sched = real_sched;
    atomic_store_explicit(&f->st->checked, 1, memory_order_release);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* r3_p2_4_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    r3_p2_4_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(f != NULL);
    memset(f, 0, sizeof(*f));
    f->st = (r3_p2_4_state_t*)arg;
    keel_coro_frame_link(ctx, &f->hdr, r3_p2_4_resume, r3_free_destroy,
                         "r3_p2_4", sizeof(*f), flags);
    return &f->hdr;
}

static void test_r3_p2_4_destroying2_atomic_park_during_shutdown(void) {
    r3_p2_4_state_t st = {0};
    keel_sl_sched_t* sched = keel_sl_sched_create_local(16);
    CHECK(sched != NULL);
    CHECK(keel_sl_sched_spawn_frame(sched, r3_p2_4_init, &st, NULL) == 0);
    CHECK(keel_sl_sched_wait_idle(sched, keel_monotonic_now_ns() + 5000000000ULL) == 1);
    keel_sl_sched_destroy(sched);
    CHECK(atomic_load(&st.checked) == 1);
    CHECK(atomic_load(&st.cancel_calls) == 0);
    printf("  [OK] r3_p2_4_destroying2_atomic_park_during_shutdown\n");
}

int main(void) {
    printf("test_vt_micro_m5:\n");
    test_m5_bug9_completion_latch_race();
    test_m5_bug7_preserve_poisoned_ownership();
    test_m5_bug8_fifo_queued_locks();
    test_m5_bug10_offload_preserve_completed();
    test_m5_bug11a_unconditional_shield_reacquire();
    test_m5_bug11b_chan_i64_sync();
    test_vt_opt1_decoupled_single_wait();
    test_vt_opt2a_timer_sleep_pool();
    test_vt_opt2b_subtick_deadlines();
    test_vt_opt3_owner_local_dispatch();
    test_p0_2_attached_pool_timer_teardown();
    test_p1_4_standalone_block_on_contended_lock();
    test_p1_5_reader_cohort_over_32();
    test_p1_6_sl_offload_post_completion_cancel();
    test_p1_7_timer_uint64_max_boundary();
    test_r2_p0_2_nested_block_on_offload_lifetime();
    test_r2_p0_3_nested_block_on_contended_lock();
    test_m5_bug1_sched_destroy_unwinds_cleanup_top();
    test_m5_bug1_task_local_with_no_double_pop();
    test_m5_bug2a_trampoline_cancel_resumes_async_cleanup_child();
    test_m5_bug2bc_sched_async_cleanup_and_local_wait_link();
    test_m5_bug2d_shutdown_during_normal_async_defer();
    test_r2_p0_1_pooled_shutdown_short_defer_sleep();
    test_r2_p0_23_heap_orphan_and_outer_task_local();
    test_r3_p0_1a_unreachable_mark_base_heap_frame();
    test_r3_p0_1b_stale_child_mark_shadows_ancestor();
    test_r3_p0_2_frame_free_null_tls_restore();
    test_r3_p1_3_stale_deadline_cleanup_sleep_shutdown();
    test_r3_p2_4_destroying2_atomic_park_during_shutdown();
    printf("ALL test_vt_micro_m5 PASS\n");
    return 0;
}
