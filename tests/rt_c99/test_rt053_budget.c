#include "rt_run_budget.h"
#include "rt_stackless_internal.h"
#include "rt053_fixture.h"
#include <stdio.h>
#include <stdlib.h>

#define CHECK(x) do { if (!(x)) { fprintf(stderr, "%d %s\n", __LINE__, #x); abort(); } } while (0)
#define CAPS (KOVA_CAP_POLL | KOVA_CAP_YIELD | KOVA_CAP_CANCEL)

extern kova_run_budget_t* kova_run_current(void*);
extern kova_run_budget_t* kova_run_enter(kova_run_budget_t*, void*, kova_run_lease_t*, KovaExecutionMeter*);
extern uint64_t kova_run_leave(kova_run_budget_t*, kova_run_budget_t*);

extern void kova_sl_bind_ctx(void*);
extern void kova_sl_unbind_ctx(void*);

static int32_t trap_drop(keel_coro_frame_hdr_t* frame, keel_task_ctx_t* ctx) {
    (void)frame;
    kova_run_budget_t* b = kova_run_current(ctx->sched_task_view);
    CHECK(b && b->level == KOVA_RUN_L2 && b->meter->phase == KOVA_DROP);
    CHECK(!kova_run_budget_due(b, UINT32_MAX, CAPS));
    keel_trap("trap during Drop");
    return KEEL_POLL_READY;
}

static int64_t run(void* ctx) {
    return keel_sl_trampoline_run(ctx);
}

static keel_trap_decision_t isolate(void* raw, const keel_trap_info_t* trap, bool locked) {
    (void)raw;
    (void)trap;
    CHECK(!locked);
    return KEEL_TRAP_DECISION_ISOLATE_TASK;
}

static void protected_exit(void) {
    keel_sl_task_layout_t* task = kova_sl_task_alloc(256);
    KovaExecutionMeter meter;
    kova_meter_init(&meter, 42, 8, 0);
    CHECK(kova_execution_attach((uintptr_t)task, &meter));
    kova_execution_phase((uintptr_t)task, KOVA_RUNNING);
    kova_sl_bind_ctx(task);
    keel_task_ctx_t* ctx = keel_sl_current_ctx();
    task->run.budget = 5;
    keel_coro_frame_hdr_t frame;
    keel_coro_frame_link(ctx, &frame, NULL, trap_drop, "trap", sizeof(frame), 0);
    keel_trap_info_t info;
    CHECK(!keel_rt_isolate_call(run, ctx, isolate, NULL, NULL, &info));
    CHECK(meter.phase == KOVA_RUNNING && !kova_run_current(task));
    frame.destroy_fn = NULL;
    CHECK(keel_sl_trampoline_cancel(ctx) == KEEL_POLL_READY);
    kova_sl_unbind_ctx(task);
    kova_execution_phase((uintptr_t)task, KOVA_FINISHED);
    kova_sl_task_free((void*)task);
}

static void hard_fuel(void) {
    kova_run_budget_t b;
    CHECK(!kova_run_enter(&b, &b, NULL, NULL));
    CHECK(b.level == KOVA_RUN_L0 && b.fuel == 128 && b.clock_countdown == 16);
    CHECK(!kova_run_budget_due(NULL, 1, CAPS));
    for (int i = 1; i < 128; ++i) CHECK(!kova_run_budget_due(&b, 1, CAPS));
    CHECK(!kova_run_budget_due(&b, UINT32_MAX, KOVA_CAP_POLL));
    CHECK(!b.fuel && (b.flags & KOVA_RUN_LATCHED));
    CHECK(kova_run_budget_due(&b, 0, CAPS));
    CHECK(kova_run_leave(&b, NULL) == 0);
}

#ifdef KOVA_RT_TEST_HOOKS
extern void kova_run_test_clock(uint64_t (*clock)(bool));
extern uint64_t kova_run_test_checkpoints(void);
extern uint64_t kova_run_test_estimate(void);
static uint64_t cpu;

static uint64_t sample(bool thread) {
    return thread ? cpu : rt053_clock_now();
}

static void calibration(void) {
    kova_run_test_clock(sample);
    rt053_clock_set(1000);
    cpu = 100;
    kova_run_budget_t b;
    kova_run_lease_t lease = {.reserved_cpu_ns = 50000, .dispatch_limit_ns = 20000};
    CHECK(!kova_run_enter(&b, &b, &lease, NULL));
    CHECK(b.level == KOVA_RUN_L1 && b.cpu_limit_ns == 50000 && b.wall_end_ns == 21000);
    CHECK(lease.start_wall_ns == 1000 && lease.start_cpu_ns == 100);
    rt053_clock_set(2600);
    cpu += 800;
    for (int i = 0; i < 16; ++i) CHECK(!kova_run_budget_due(&b, 1, CAPS));
    CHECK(b.clock_countdown == 32 && kova_run_test_checkpoints() == 16);
    CHECK(kova_run_leave(&b, NULL) == 800);
    CHECK(!kova_run_enter(&b, &b, &lease, NULL));
    rt053_clock_set(17000);
    cpu += 1000;
    CHECK(!kova_run_budget_due(&b, 16, CAPS));
    CHECK(!kova_run_budget_slow(&b, CAPS));
    CHECK(b.clock_countdown == 14 && b.fuel == 112);
    CHECK(kova_run_test_checkpoints() == 1);
    CHECK(kova_run_leave(&b, NULL) == 1000);
    /* One weighted call took 14400 ns. (7 * 100 + 14400) / 8 = 1887. */
    CHECK(kova_run_test_estimate() == 1887);
    CHECK(!kova_run_enter(&b, &b, &lease, NULL));
    cpu += 1;
    CHECK(!kova_run_budget_slow(&b, CAPS) && b.clock_countdown == 2);
    cpu += 50000;
    CHECK(kova_run_budget_slow(&b, CAPS));
    CHECK(kova_run_leave(&b, NULL) == 50001);

    /* Cold calibration must also count zero-cost calls and ignore weight. */
    kova_run_test_clock(sample);
    CHECK(!kova_run_enter(&b, &b, &lease, NULL));
    rt053_clock_set(19000);
    cpu += 100;
    CHECK(!kova_run_budget_due(&b, 16, CAPS));
    CHECK(!kova_run_budget_due(&b, 0, CAPS));
    CHECK(!kova_run_budget_slow(&b, CAPS));
    CHECK(kova_run_test_checkpoints() == 2 && b.clock_countdown == 4);
    CHECK(kova_run_leave(&b, NULL) == 100);
    CHECK(kova_run_test_estimate() == 1000);
}

static void quality(void) {
    kova_run_lease_t lease = {.reserved_cpu_ns = 500, .dispatch_limit_ns = 800};
    uint64_t invalid[] = {UINT64_MAX, 42, 41};
    for (int i = 0; i < 3; ++i) {
        rt053_clock_set(100);
        cpu = 42;
        kova_run_budget_t b;
        CHECK(!kova_run_enter(&b, &b, &lease, NULL));
        CHECK(b.wall_end_ns == 600);
        rt053_clock_set(600);
        cpu = invalid[i];
        CHECK(kova_run_budget_slow(&b, CAPS));
        CHECK(b.flags & KOVA_RUN_CONSERVATIVE_WALL);
        CHECK(kova_run_leave(&b, NULL) == 500);
    }
}

static void nested(void) {
    kova_run_budget_t outer, inner;
    KovaExecutionMeter m;
    kova_meter_init(&m, 17, 1, 0);
    m.phase = KOVA_RUNNING;
    cpu = 10;
    rt053_clock_set(100);
    CHECK(!kova_run_enter(&outer, &outer, NULL, &m));
    CHECK(outer.level == KOVA_RUN_L2);
    cpu += 7;
    rt053_clock_set(110);
    CHECK(kova_run_enter(&inner, &inner, NULL, &m) == &outer);
    CHECK(!kova_run_current(&outer) && kova_run_current(&inner) == &inner);
    cpu += 30;
    rt053_clock_set(160);
    CHECK(kova_run_leave(&inner, &outer) == 30);
    cpu += 9;
    CHECK(kova_run_current(&outer) == &outer);
    m.phase = KOVA_DROP;
    rt053_clock_set(20100);
    CHECK(!kova_io_slice_due(&outer, 100));
    CHECK(outer.flags & KOVA_RUN_LATCHED);
    m.phase = KOVA_RUNNING;
    CHECK(kova_run_budget_due(&outer, 1, CAPS));
    CHECK(!kova_io_slice_due(&outer, 101));
    CHECK(kova_io_slice_due(&outer, 100));
    m.view.fuel = 0;
    CHECK(kova_run_budget_slow(&outer, CAPS));
    CHECK(kova_run_leave(&outer, NULL) == 16);

    /* Missing CPU samples fall back to exclusive wall intervals, even
     * through an unmetered child. Keep the absolute deadline unchanged. */
    kova_run_lease_t lease = {.reserved_cpu_ns = 500, .dispatch_limit_ns = 500};
    cpu = UINT64_MAX;
    rt053_clock_set(100);
    CHECK(!kova_run_enter(&outer, &outer, &lease, NULL));
    rt053_clock_set(110);
    CHECK(kova_run_enter(&inner, &inner, NULL, &m) == &outer);
    rt053_clock_set(160);
    CHECK(kova_run_leave(&inner, &outer) == 50);
    CHECK(kova_run_enter(&inner, &inner, NULL, NULL) == &outer);
    rt053_clock_set(180);
    CHECK(!kova_run_leave(&inner, &outer));
    rt053_clock_set(200);
    CHECK(kova_run_leave(&outer, NULL) == 30);
    CHECK(outer.wall_end_ns == 600 && lease.start_wall_ns == 100);
}

static void leased_dispatch(void) {
    keel_sl_task_layout_t* task = kova_sl_task_alloc(256);
    kova_sl_bind_ctx(task);
    keel_task_ctx_t* ctx = keel_sl_current_ctx();
    task->run.budget = 8;
    keel_coro_frame_hdr_t f;
    keel_coro_frame_link(ctx, &f, NULL, NULL, "leased", sizeof(f), 0);
    kova_run_lease_t lease = {.reserved_cpu_ns = 1000, .dispatch_limit_ns = 500};
    kova_run_budget_t b;
    rt053_clock_set(1000);
    cpu = 50;
    CHECK(!kova_run_enter(&b, task, &lease, NULL));
    b.clock_countdown = 1;
    rt053_clock_set(1500);
    cpu = 150;
    CHECK(keel_sl_trampoline_run(ctx) == KEEL_POLL_PENDING);
    CHECK(ctx->active_frame == &f && ctx->park_kind == KEEL_SL_PARK_YIELD);
    CHECK(task->run.budget == 7 && b.fuel == 127);
    CHECK(kova_run_leave(&b, NULL) == 100);
    ctx->park_kind = KEEL_SL_PARK_NONE;
    CHECK(keel_sl_trampoline_run(ctx) == KEEL_POLL_READY);
    kova_sl_unbind_ctx(task);
    kova_sl_task_free((void*)task);
}

static void unsafe(void) {
    void* task = kova_sl_task_alloc(256);
    kova_sl_bind_ctx(task);
    keel_task_ctx_t* ctx = keel_sl_current_ctx();
    kova_run_budget_t b;
    kova_run_enter(&b, task, NULL, NULL);
    atomic_store(&ctx->canceled, 1);
    ctx->cancel_shield_depth = 1;
    CHECK(!kova_run_budget_slow(&b, CAPS));
    ctx->cancel_shield_depth = 0;
    ctx->ctx_frame.shared_write_lock_depth = 1;
    CHECK(!kova_run_budget_slow(&b, CAPS));
    ctx->ctx_frame.shared_write_lock_depth = 0;
    atomic_store(&ctx->canceled, 0);
    CHECK(kova_run_budget_due(&b, 1, CAPS));
    CHECK(!(b.flags & KOVA_RUN_LATCHED));
    kova_run_leave(&b, NULL);
    kova_sl_unbind_ctx(task);
    kova_sl_task_free(task);
}
#endif

int main(void) {
    const char* rounds = getenv("RT053_REPLAY_ROUNDS");
    int repeat = rounds ? atoi(rounds) : 1;
    CHECK(repeat > 0);
    for (int i = 0; i < repeat; ++i) {
        protected_exit();
        hard_fuel();
#ifdef KOVA_RT_TEST_HOOKS
        calibration();
        quality();
        nested();
        leased_dispatch();
        unsafe();
        kova_run_test_clock(NULL);
#endif
    }
    return 0;
}
