#include "rt_execution_facts.h"
#include "rt_stackless_internal.h"
#include "rt_sched_internal.h"
#include <stdlib.h>
#include <stdio.h>
#define CHECK(x) do { if (!(x)) { fprintf(stderr, "%d %s\n", __LINE__, #x); abort(); } } while (0)
extern int32_t kova_sl_local_step(keel_sl_sched_t*);
extern int32_t kova_sl_wait_wake_gen(void*, int32_t, uint32_t);

static void work(void) {
    // GetThreadTimes can advance in scheduler ticks.
#ifdef _WIN32
    const int count = 50000000;
#else
    const int count = 100000;
#endif
    for (volatile int i = 0; i < count; ++i) {}
}

typedef struct {
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    void* task;
    int polls;
} Probe;

static void resume(void* raw) {
    Probe* p = raw;
    KovaExecutionFactsViewV1 v;
    CHECK(kova_execution_read(&v) && v.task_id == 77 && v.fuel == 5);
    switch (++p->polls) {
    case 1:
        p->task = keel_sl_current_ctx()->sched_task_view;
        CHECK(!kova_sl_meter_checkpoint(4, 0, KOVA_CAP_YIELD));
        CHECK(kova_sl_meter_checkpoint(1, 0, KOVA_CAP_YIELD));
        return;
    case 2:
        CHECK(kova_sl_meter_checkpoint(0, 10, KOVA_CAP_YIELD));
        return;
    case 3:
        keel_sl_park_commit(keel_sl_current_ctx(), KEEL_SL_PARK_WAIT_OP, 0, NULL, NULL);
        return;
    default:
        p->resume = NULL;
    }
}

static void destroy(void* raw) {
    (void)raw;
    CHECK(!kova_sl_meter_checkpoint(100, 20, KOVA_CAP_YIELD));
    work();
}
static void* entry(void* arg) { return arg; }

static int drops;
static int32_t drop_frame(keel_coro_frame_hdr_t* frame, keel_task_ctx_t* ctx) {
    (void)frame;
    (void)ctx;
    CHECK(!kova_sl_meter_checkpoint(1, 20, KOVA_CAP_YIELD));
    work();
    ++drops;
    return KEEL_POLL_READY;
}
static int32_t poll_frame(keel_coro_frame_hdr_t* frame, keel_task_ctx_t* ctx) {
    if (frame->state++ == 0) {
        keel_coro_frame_link(ctx, frame + 1, NULL, drop_frame, "child", sizeof(*frame), 0);
        return KEEL_POLL_TAILCALL;
    }
    return KEEL_POLL_READY;
}
static keel_coro_frame_hdr_t* init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    keel_coro_frame_link(ctx, arg, poll_frame, drop_frame, "root", sizeof(keel_coro_frame_hdr_t), 0);
    return arg;
}

static uint64_t before_resume;

static int32_t deferred_poll(keel_coro_frame_hdr_t* frame, keel_task_ctx_t* ctx) {
    if (frame->state++ == 0) {
        keel_sl_cleanup_claim();
        keel_sl_cleanup_enter();
        work();
        ctx->park_kind = KEEL_SL_PARK_YIELD;
        return KEEL_POLL_PENDING;
    }
    KovaExecutionFactsViewV1 v;
    CHECK(kova_execution_read(&v) && v.cleanup_ns > 0);
    before_resume = v.cleanup_ns;
    work();
    keel_sl_cleanup_leave();
    CHECK(kova_execution_read(&v) && v.cleanup_ns > before_resume);
    keel_sl_cleanup_finish();
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* deferred_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    keel_coro_frame_link(ctx, arg, deferred_poll, NULL, "defer", sizeof(keel_coro_frame_hdr_t), 0);
    return arg;
}

static void suspended_cleanup(void) {
    KovaExecutionMeter m;
    kova_meter_init(&m, 80, 1, 0);
    keel_sl_sched_t* s = keel_sl_sched_create_local(1);
    keel_coro_frame_hdr_t frame;
    CHECK(s && !kova_sl_spawn_metered(s, (uintptr_t)deferred_init, &frame, NULL, true, &m));
    CHECK(kova_sl_local_step(s) == 1);
    CHECK(kova_sl_local_step(s) == 1);
    keel_sl_sched_destroy(s);
    CHECK(before_resume && m.view.cpu_ns >= m.view.cleanup_ns);
}

static uint64_t before_free;

static void final_callback(void* raw) {
    KovaExecutionMeter* m = raw;
    CHECK(m->phase == KOVA_CLEANUP);
    work();
    // Record closed intervals before the final sample.
    before_free = m->view.cleanup_ns;
}

static void* register_callback(void* raw) {
    keel_task_ctx_t* ctx = keel_sl_current_ctx();
    ctx->park_cancel_fn = final_callback;
    ctx->park_cancel_arg = raw;
    return NULL;
}

static void final_cleanup(void) {
    KovaExecutionMeter m;
    kova_meter_init(&m, 81, 0, 0);
    keel_sl_sched_t* s = keel_sl_sched_create_local(1);
    before_free = UINT64_MAX;
    CHECK(s && !kova_sl_spawn_metered(s, (uintptr_t)register_callback, &m, NULL, false, &m));
    CHECK(kova_sl_local_step(s) == 1);
    keel_sl_sched_destroy(s);
    CHECK(m.phase == KOVA_FINISHED && m.view.cleanup_ns > before_free);
    CHECK(m.view.cpu_ns >= m.view.cleanup_ns);
}

static void* inner_work(void* raw) {
    KovaExecutionMeter* outer = raw;
    CHECK(outer->phase == KOVA_PAUSED);
    for (int i = 0; i < 8; ++i) work();
    return NULL;
}

static void* outer_work(void* raw) {
    CHECK(!kova_sl_meter_checkpoint(3, 0, KOVA_CAP_YIELD));
    CHECK(kova_sl_local_step(raw) == 1);
    KovaExecutionFactsViewV1 v;
    CHECK(kova_execution_read(&v) && v.task_id == 82 && v.fuel == 7);
    CHECK(v.capabilities == KOVA_CAP_YIELD);
    return NULL;
}

static void nested(void) {
    KovaExecutionMeter outer, inner;
    kova_meter_init(&outer, 82, 10, 0);
    kova_meter_init(&inner, 83, 10, 0);
    keel_sl_sched_t* s = keel_sl_sched_create_local(1);
    keel_sl_sched_t* child = keel_sl_sched_create_local(1);
    CHECK(s && child);
    CHECK(!kova_sl_spawn_metered(child, (uintptr_t)inner_work, &outer, NULL, false, &inner));
    CHECK(!kova_sl_spawn_metered(s, (uintptr_t)outer_work, child, NULL, false, &outer));
    CHECK(kova_sl_local_step(s) == 1);
    keel_sl_sched_destroy(child);
    keel_sl_sched_destroy(s);
    CHECK(outer.phase == KOVA_FINISHED && inner.phase == KOVA_FINISHED);
    CHECK(outer.view.cpu_ns < inner.view.cpu_ns);
}

extern keel_sl_sched_t* kova_sl_attach(keel_ws_sched_t*, size_t);

typedef struct {
    keel_sl_sched_t* child;
    KovaExecutionMeter* outer;
    void (*dispatch)(void*);
    keel_coro_frame_hdr_t frame;
    int drops;
} NestedCancel;

static int32_t cancel_poll(keel_coro_frame_hdr_t* frame, keel_task_ctx_t* ctx) {
    (void)frame;
    ctx->park_kind = KEEL_SL_PARK_YIELD;
    return KEEL_POLL_PENDING;
}

static int32_t cancel_drop(keel_coro_frame_hdr_t* frame, keel_task_ctx_t* ctx) {
    (void)ctx;
    NestedCancel* p = (NestedCancel*)((char*)frame - offsetof(NestedCancel, frame));
    CHECK(p->outer->phase == KOVA_PAUSED);
    for (int i = 0; i < 8; ++i) work();
    return ++p->drops == 1 ? KEEL_POLL_PENDING : KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* cancel_init(keel_task_ctx_t* ctx, void* raw, void* out) {
    (void)out;
    NestedCancel* p = raw;
    keel_coro_frame_link(ctx, &p->frame, cancel_poll, cancel_drop, "cancel", sizeof(p->frame), 0);
    return &p->frame;
}

static void* nested_cancel_work(void* raw) {
    NestedCancel* p = raw;
    CHECK(!kova_sl_meter_checkpoint(3, 0, KOVA_CAP_YIELD));
    CHECK(kova_sl_local_step(p->child) == 1);
    extern void* kova_sl_sched_raw_ptr(uintptr_t handle);
    keel_sl_sched_layout_t* sched = (keel_sl_sched_layout_t*)kova_sl_sched_raw_ptr((uintptr_t)p->child);
    sched->shutdown = 1;
    for (int i = 0; i < 2; ++i) {
        // Transfer the sole local ready entry to the pool's dispatch callback.
        void* task = (void*)(uintptr_t)sched->ready_head;
        CHECK(task && sched->ready_head == sched->ready_tail);
        sched->ready_head = sched->ready_tail = 0;
        p->dispatch(task);
        KovaExecutionFactsViewV1 v;
        CHECK(kova_execution_read(&v) && v.task_id == 84 && v.fuel == 7);
        CHECK(v.capabilities == KOVA_CAP_YIELD && p->drops == i + 1);
    }
    return NULL;
}

static void nested_cancel(void) {
    KovaExecutionMeter outer, inner;
    kova_meter_init(&outer, 84, 10, 0);
    kova_meter_init(&inner, 85, 10, 0);
    keel_ws_sched_t* pool = keel_ws_sched_create(1, 1);
    CHECK(pool);
    keel_sl_sched_t* attached = kova_sl_attach(pool, 1);
    CHECK(attached && pool->ready.poll);
    NestedCancel p = {.child = keel_sl_sched_create_local(1), .outer = &outer,
                      .dispatch = pool->ready.poll};
    keel_sl_sched_destroy(attached);
    keel_ws_sched_destroy(pool);
    keel_sl_sched_t* s = keel_sl_sched_create_local(1);
    CHECK(s && p.child);
    CHECK(!kova_sl_spawn_metered(p.child, (uintptr_t)cancel_init, &p, NULL, true, &inner));
    CHECK(!kova_sl_spawn_metered(s, (uintptr_t)nested_cancel_work, &p, NULL, false, &outer));
    CHECK(kova_sl_local_step(s) == 1);
    keel_sl_sched_destroy(p.child);
    keel_sl_sched_destroy(s);
    CHECK(outer.phase == KOVA_FINISHED && inner.phase == KOVA_FINISHED);
    CHECK(outer.view.cpu_ns < inner.view.cpu_ns);
}

static void cascade(void) {
    KovaExecutionMeter m;
    kova_meter_init(&m, 78, 1, 0);
    keel_sl_sched_t* s = keel_sl_sched_create_local(1);
    keel_coro_frame_hdr_t frames[2];
    CHECK(s && !kova_sl_spawn_metered(s, (uintptr_t)init, frames, NULL, true, &m));
    CHECK(kova_sl_local_step(s) == 1 && drops == 0);
    CHECK(kova_sl_local_step(s) == 1 && drops == 2);
    keel_sl_sched_destroy(s);
    CHECK(m.phase == KOVA_FINISHED);
    CHECK(m.view.cascade_drop_ns || (m.view.unknown_flags & KOVA_FACT_DROP));
}

extern bool kova_execution_attach(uintptr_t task, KovaExecutionMeter* meter);
extern void kova_execution_phase(uintptr_t task, KovaExecutionPhase phase);

static void migrate(void* arg) {
    uintptr_t task = (uintptr_t)arg;
    kova_execution_phase(task, KOVA_READY);
    kova_execution_phase(task, KOVA_RUNNING);
    kova_execution_phase(task, KOVA_DROP);
    work();
    kova_execution_phase(task, KOVA_FINISHED);
}

static void handoff(void) {
    keel_sl_task_layout_t task = {0};
    KovaExecutionMeter m;
    kova_meter_init(&m, 79, 1, 0);
    CHECK(kova_execution_attach((uintptr_t)&task, &m));
    kova_execution_phase((uintptr_t)&task, KOVA_READY);
    kova_execution_phase((uintptr_t)&task, KOVA_RUNNING);
    work();
    kova_execution_phase((uintptr_t)&task, KOVA_PARKED);
    uint64_t previous = m.view.cpu_ns;
    keel_os_thread_t worker;
    CHECK(keel_os_thread_start(&worker, migrate, &task));
    keel_os_thread_join(worker);
    CHECK(m.phase == KOVA_FINISHED && m.view.task_id == 79);
    CHECK((m.view.unknown_flags & KOVA_FACT_CPU) ||
          (previous && m.view.cpu_ns > previous && m.view.cascade_drop_ns));
}

extern bool kova_execution_ready_snapshot(uintptr_t task, KovaExecutionFactsViewV1* out);
extern bool kova_execution_due(uint64_t cost, uint64_t epoch, uint32_t caps);

int main(void) {
    KovaExecutionFactsViewV1 empty = {0};
    kova_execution_phase(0, KOVA_RUNNING);
    CHECK(!kova_execution_ready_snapshot(0, &empty));
    CHECK(!kova_execution_due(1, 10, 15));
    handoff();
    suspended_cleanup();
    final_cleanup();
    nested();
    nested_cancel();
    cascade();
    for (int cancel = 0; cancel < 2; ++cancel) {
        KovaExecutionMeter m;
        kova_meter_init(&m, 77, 5, 10);
        keel_sl_sched_t* s = keel_sl_sched_create_local(1);
        Probe p = {resume, destroy, NULL, 0};
        CHECK(s && !kova_sl_spawn_metered(s, (uintptr_t)entry, &p, NULL, false, &m));
        // Give both ready and parked intervals more than one clock tick.
        work();
        CHECK(kova_sl_local_step(s) == 1 && p.polls == 1);
        CHECK(kova_sl_local_step(s) == 1 && p.polls == 2);
        CHECK(kova_sl_local_step(s) == 1 && p.polls == 3);
        work();
        if (!cancel) {
            kova_sl_wait_wake_gen(p.task, 0, kova_sl_task_wait_gen(p.task));
            CHECK(kova_sl_local_step(s) == 1 && p.polls == 4);
        }
        keel_sl_sched_destroy(s);
        CHECK(m.phase == KOVA_FINISHED && m.view.task_id == 77);
        CHECK(m.view.cpu_ns >= m.view.cleanup_ns && m.view.cleanup_ns >= m.view.cascade_drop_ns);
        CHECK(m.view.cascade_drop_ns || (m.view.unknown_flags & KOVA_FACT_DROP));
        CHECK(m.view.ready_ns || (m.view.unknown_flags & KOVA_FACT_READY));
        CHECK(m.view.parked_ns || (m.view.unknown_flags & KOVA_FACT_PARKED));
        CHECK(!kova_execution_read(&m.view));
    }
}
