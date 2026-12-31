#include "rt053_fixture.h"
#include "kova/runtime/rt_io.h"
#include "kova/runtime/rt_internal.h"
#include "rt_stackless_internal.h"
#include "kova/runtime/rt_sync.h"
#include <stdlib.h>
#include <stdio.h>
#ifndef _WIN32
#include <pthread.h>
#endif
#define CHECK(e) do { if (!(e)) { fprintf(stderr, "%d: %s\n", __LINE__, #e); abort(); } } while (0)

static _Atomic int pinned, released, dropped;
static bool validate(kova_io_completion_t *c, void *target) {
    CHECK(target == &dropped && c->task_slot == 7);
    atomic_store(&pinned, 1);
    while (!atomic_load(&released)) {}
    return false; /* stale incarnation */
}
static void drop(kova_io_completion_t *c, void *target) {
    CHECK(target == &dropped && !atomic_load(&c->task));
    CHECK(!atomic_exchange(&dropped, 1));
}
static void *produce(void *raw) {
    kova_io_completion_t *c = raw;
    CHECK(publish_completion(c, 3, c->wait_generation, 7, 123, KOVA_COMPLETION_FD)
          == KOVA_PUBLISH_STALE);
    completion_release(c);
    return NULL;
}

#ifndef _WIN32
extern void keel_wait_op_reset(keel_wait_op_t *);
extern int32_t keel_wait_op_finish_stackless(keel_wait_op_t *, bool, bool);
static atomic_int leases, delivery, proceed;
static void retain_wake(keel_wake_target_t *t) {
    CHECK(t == (void *)&leases && atomic_fetch_add(&leases, 1) == 0);
}
static void release_wake(keel_wake_target_t *t) {
    CHECK(t == (void *)&leases && atomic_fetch_sub(&leases, 1) == 1);
}
static void hold_delivery(keel_wake_target_t *t) {
    CHECK(t == (void *)&leases && !atomic_exchange(&delivery, 1));
    while (!atomic_load(&proceed)) {}
}
static void *transfer(void *arg) {
    CHECK(keel_wait_op_try_complete(arg, KEEL_WAIT_COMPLETED, 7, 123));
    return NULL;
}
static void timeout_vs_transfer(void) {
    static const keel_wake_ops_t ops = {retain_wake, release_wake, hold_delivery};
    keel_wait_op_t op = {0};
    keel_wait_op_reset(&op);
    op.waker = (keel_carrier_waker_t){(void *)&leases, &ops};
    CHECK(keel_wait_op_begin_park(&op));
    pthread_t thread;
    CHECK(!pthread_create(&thread, NULL, transfer, &op));
    while (!atomic_load(&delivery)) {}
    CHECK(keel_wait_op_finish_stackless(&op, true, false) == KEEL_WAIT_COMPLETED);
    CHECK(op.winning_arm == 7 && op.result == 123 && atomic_load(&leases) == 1);
    atomic_store(&proceed, 1);
    CHECK(!pthread_join(thread, NULL) && !atomic_load(&leases));
    atomic_store(&delivery, 0);
    keel_wait_op_reset(&op);
    CHECK(keel_wait_op_begin_park(&op));
    CHECK(keel_wait_op_finish_stackless(&op, true, false) == KEEL_WAIT_TIMED_OUT);
    CHECK(!keel_wait_op_try_complete(&op, KEEL_WAIT_COMPLETED, 7, 123));
    CHECK(op.winning_arm == KEEL_WAIT_NO_ARM && !op.result && atomic_load(&delivery));
}
#endif

static bool valid_task(kova_io_completion_t *c, void *task) {
    return c->slot_generation == 8 && kova_tc_gen(kova_sl_tc_load(task)) == c->wait_generation;
}
static void unbind(kova_io_completion_t *c, void *task) {
    CHECK(task && !atomic_load(&c->task));
}

static void task_generation(void) {
    void *task = kova_sl_task_alloc(offsetof(keel_sl_task_layout_t, bytes));
    CHECK(task && kova_sl_tc_claim_scheduled(task));
    kova_sl_tc_test_set_gen(task, UINT64_C(1) << 46);
    bool canceled;
    uint64_t gen = kova_sl_tc_begin_arm(task, &canceled);
    CHECK(gen == (UINT64_C(1) << 46) + 1 && !canceled);
    static const kova_completion_binding_t ops = {valid_task, unbind, NULL};
    kova_io_completion_t old, current;
    rt053_completion_init(&old, 1, 8, gen);
    kova_completion_bind(&old, task, NULL, 7, &ops);
    CHECK(kova_sl_tc_abort_arm(task, gen) == KOVA_TC_ABORT_OK);
    uint64_t next = kova_sl_tc_begin_arm(task, &canceled);
    CHECK(next > gen && !kova_completion_pin(&old));
    CHECK(publish_completion(&old, 8, gen, 0, 1, KOVA_COMPLETION_TIMER) == KOVA_PUBLISH_STALE);
    CHECK(kova_tc_phase(kova_sl_tc_load(task)) == KOVA_TC_ARMING);
    completion_release(&old);
    rt053_completion_init(&current, 1, 8, next);
    kova_completion_bind(&current, task, NULL, 7, &ops);
    CHECK(publish_completion(&current, 8, next, 0, 2, KOVA_COMPLETION_FD) == KOVA_PUBLISH_EARLY);
    CHECK(kova_tc_phase(kova_sl_tc_load(task)) == KOVA_TC_EARLY_NOTIFIED);
    CHECK(kova_sl_tc_abort_arm(task, next) == KOVA_TC_ABORT_OK);
    completion_release(&current);
    kova_sl_task_free(task);
}

extern void *kova_sl_sched_alloc(size_t, size_t);
extern void kova_sl_bind_ctx(void *);
extern void kova_sl_unbind_ctx(void *);

extern bool kova_channel_completion_arm(keel_wait_op_t *, keel_task_ctx_t *);
extern void kova_channel_completion_finish(keel_wait_op_t *);

static void high_token(void) {
    keel_sl_sched_layout_t *sched = kova_sl_sched_alloc(sizeof(*sched), 1);
    CHECK(sched);
    keel_sl_task_layout_t *task = kova_sl_task_alloc_for_sched(sched, offsetof(keel_sl_task_layout_t, bytes));
    CHECK(task && kova_sl_tc_claim_scheduled(task));
    task->sched = (uintptr_t)sched;
    atomic_store(&task->run.state, 2); /* RUNNING in stackless.kova */
    atomic_store(&task->run.wait_armed, 1);
    kova_sl_bind_ctx(task);
    keel_task_ctx_t *ctx = keel_sl_current_ctx();
    keel_wait_op_t op = {.token = (UINT64_C(1) << 48) + 7};
    CHECK(keel_wait_core_init(&op.core, 0, op.token, 0));
    op.waker = kova_sl_ctx_waker(ctx);
    CHECK(kova_channel_completion_arm(&op, ctx));
    CHECK(keel_wait_op_begin_park(&op));
    CHECK(keel_wait_op_try_complete(&op, KEEL_WAIT_COMPLETED, 3, 77));
    CHECK(keel_wait_op_finish_stackless(&op, false, false) == KEEL_WAIT_COMPLETED);
    CHECK(!atomic_load(&task->run.wait_armed));
    CHECK(atomic_load(&task->run.state) == 3); /* NOTIFIED */
    CHECK(op.winning_arm == 3 && op.result == 77);
    kova_channel_completion_finish(&op);
    kova_sl_unbind_ctx(task);
    kova_sl_task_free((void *)task);
    kova_sl_sched_free(sched);
}

static void generated_channel(size_t capacity) {
    keel_sl_sched_layout_t *sched = kova_sl_sched_alloc(sizeof(*sched), 1);
    CHECK(sched);
    // A sentinel pool is sufficient for controlled early delivery. No
    // commit or submission is possible until this thread permits it.
    sched->pool = (uintptr_t)sched;
    keel_sl_task_layout_t *task = kova_sl_task_alloc_for_sched(sched, offsetof(keel_sl_task_layout_t, bytes));
    CHECK(task && kova_sl_tc_claim_scheduled(task));
    kova_sl_bind_ctx(task);
    keel_mpmc_chan_t *ch = keel_mpmc_chan_create(capacity);
    CHECK(ch);
    int64_t channel = (intptr_t)ch, slot = -1;
    int32_t status = -1;
    keel_task_ctx_t *ctx = keel_sl_current_ctx();
    ctx->cancel_shield_depth = 1;
    ctx->park_deadline_ns = 12345;
    for (int canceled = 0; canceled <= 1; ++canceled) {
        atomic_store(&ctx->canceled, canceled);
        CHECK(kova_sl_channel_arm_atomic(task, channel, (intptr_t)&slot, false, &status) == 3);
        CHECK(ctx->park_deadline_ns == 12345 && !ctx->park_cancel_fn && status == -1);
    }
    atomic_store(&ctx->canceled, false);
    ctx->cancel_shield_depth = 0;
    ctx->park_deadline_ns = 0;
    CHECK(kova_sl_channel_arm_atomic(task, channel, (intptr_t)&slot, false, &status) == 1);
    CHECK(!kova_sl_channel_finish_atomic(task, &slot));
    CHECK(keel_mpmc_chan_try_send(ch, 123));
    CHECK(slot == -1 && kova_tc_phase(kova_sl_tc_load(task)) == KOVA_TC_EARLY_NOTIFIED);
    CHECK(kova_sl_channel_finish_atomic(task, &slot) && slot == 123);
    CHECK(atomic_load(&task->status) == KEEL_WAIT_OK);
    for (size_t i = 0; i < capacity; ++i) CHECK(keel_mpmc_chan_try_send(ch, 17));
    CHECK(kova_sl_channel_arm_atomic(task, channel, 44, true, &status) == 1);
    CHECK(keel_mpmc_chan_try_recv(ch, &slot));
    CHECK(kova_sl_channel_finish_atomic(task, NULL));
    for (size_t i = 0; i < capacity; ++i) CHECK(keel_mpmc_chan_try_recv(ch, &slot));
    CHECK(slot == 44);
    CHECK(kova_sl_channel_arm_atomic(task, channel, (intptr_t)&slot, false, &status) == 1);
    CHECK(kova_sl_task_cancel_atomic(task, false));
    CHECK(kova_sl_channel_finish_atomic(task, &slot) && slot == 44);
    CHECK(atomic_load(&task->status) == KEEL_SYNC_WAIT_CANCELED);
    keel_mpmc_chan_close(ch);
    keel_mpmc_chan_destroy(ch);
    kova_sl_unbind_ctx(task);
    kova_sl_task_free((void *)task);
    sched->pool = 0;
    kova_sl_sched_free(sched);
}

int main(void) {
    task_generation();
    high_token();
    size_t capacities[] = {0, 1, 2, 64, 1024};
    for (unsigned i = 0; i < sizeof(capacities) / sizeof(*capacities); ++i)
        generated_channel(capacities[i]);
#ifndef _WIN32
    timeout_vs_transfer();
#endif
    uint64_t wait = (UINT64_C(1) << 46) + 1;
    kova_completion_pool_t *pool = kova_completion_pool_create(4, 1);
    CHECK(pool && !kova_completion_alloc(pool, 3, 0, false));
    kova_io_completion_t *c = kova_completion_alloc(pool, 3, wait, false);
    CHECK(c && !((uintptr_t)c % 64) && c->pool_generation == 1);
    CHECK(publish_completion(c, 3, 1, 0, 0, KOVA_COMPLETION_CHANNEL) == KOVA_PUBLISH_STALE);
    CHECK(publish_completion(c, 2, wait, 0, 0, KOVA_COMPLETION_CANCEL) == KOVA_PUBLISH_STALE);
    CHECK(!kova_completion_read(c, NULL, NULL));
    static const kova_completion_binding_t ops = {validate, drop, NULL};
    kova_completion_bind(c, &dropped, NULL, 7, &ops);
    completion_retain(c);
#ifndef _WIN32
    pthread_t thread;
    CHECK(!pthread_create(&thread, NULL, produce, c));
    while (!atomic_load(&pinned)) {}
#else
    atomic_store(&released, 1);
    produce(c);
#endif
    CHECK(publish_completion(c, 3, wait, 4, 0, KOVA_COMPLETION_CANCEL) == KOVA_PUBLISH_LOST);
    int32_t st;
    int64_t value;
    CHECK(kova_completion_read(c, &st, &value) && st == 7 && value == 123);
    kova_completion_detach(c);
    CHECK(!kova_completion_pin(c));
#ifndef _WIN32
    CHECK(!atomic_load(&dropped));
    atomic_store(&released, 1);
    CHECK(!pthread_join(thread, NULL));
#endif
    CHECK(atomic_load(&dropped));
    completion_release(c);
    for (unsigned i = 0; i < 256; ++i) {
        kova_io_completion_t *next = kova_completion_alloc(pool, 3, wait, false);
        CHECK(next && next->pool_generation == (i == 255 ? 2 : 1));
        completion_release(next);
    }
    c = kova_completion_alloc(pool, 4, wait, true);
    CHECK(c);
    kova_completion_pool_destroy(pool);
    CHECK(publish_completion(c, 4, wait, 0, 1, KOVA_COMPLETION_OFFLOAD) == KOVA_PUBLISH_DETACHED);
    completion_release(c);
    return 0;
}
