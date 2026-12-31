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
_Static_assert(sizeof(keel_task_ctx_t) == 512, "keel_task_ctx_t must stay 512 bytes");
_Static_assert(offsetof(keel_task_ctx_t, wait_status) == 288, "wait_status @ +288");
_Static_assert(offsetof(keel_task_ctx_t, wait_result) == 296, "wait_result @ +296");
_Static_assert(offsetof(keel_task_ctx_t, park_kind) == 320, "park_kind @ +320");
_Static_assert(offsetof(keel_task_ctx_t, wait_phase) == 321, "wait_phase @ +321");
_Static_assert(offsetof(keel_task_ctx_t, is_m23_frame) == 322, "is_m23_frame @ +322");
_Static_assert(offsetof(keel_task_ctx_t, m23_started) == 323, "m23_started @ +323");
_Static_assert(offsetof(keel_task_ctx_t, draining_frames) == 324, "draining_frames @ +324");
_Static_assert(offsetof(keel_task_ctx_t, cleanup_depth) == 328, "cleanup_depth @ +328");
_Static_assert(offsetof(keel_task_ctx_t, cancelled_exit) == 332, "cancelled_exit @ +332");
_Static_assert(offsetof(keel_task_ctx_t, is_sync_block_on) == 333, "is_sync_block_on @ +333");
_Static_assert(offsetof(keel_task_ctx_t, inline_frame_in_use) == 334, "inline_frame_in_use @ +334");
_Static_assert(offsetof(keel_task_ctx_t, inline_frame_enabled) == 335, "inline_frame_enabled @ +335");
_Static_assert(offsetof(keel_task_ctx_t, single_wait) == 336, "single_wait @ +336");
_Static_assert(offsetof(keel_task_ctx_t, inline_frame_ptr) == 344, "inline_frame_ptr @ +344");
_Static_assert(offsetof(keel_task_ctx_t, wait_op) == 352, "wait_op @ +352");
_Static_assert(offsetof(keel_task_ctx_t, wait_node) == 456, "wait_node @ +456");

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

int main(void) {
    printf("test_vt_micro_m5:\n");
    test_m5_bug9_completion_latch_race();
    test_m5_bug7_preserve_poisoned_ownership();
    printf("ALL test_vt_micro_m5 PASS\n");
    return 0;
}
