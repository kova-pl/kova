#include "rt_stackless_internal.h"
#include "rt_execution_facts.h"
#include "rt_resource_internal.h"
#include <stdio.h>
#include <stdlib.h>

#define CHECK(x) do { if (!(x)) { fprintf(stderr, "%d %s\n", __LINE__, #x); abort(); } } while (0)

extern void kova_sl_task_set_m23(void*, keel_sl_init_fn_t, void*, void*);
extern int32_t kova_sl_task_cancel_m23(void*);
extern void kova_sl_bind_ctx(void*);
extern void kova_sl_unbind_ctx(void*);

typedef keel_coro_frame_hdr_t Frame;
typedef keel_task_ctx_t Ctx;
typedef struct {
    _Atomic int64_t trapped;
    uintptr_t scope;
    void* next;
} Scope;

static int starts, callbacks, drops, resumes;
static KovaExecutionMeter* attached;

static Frame* empty(Ctx* ctx, void* arg, void* out) {
    CHECK(ctx->m23_started && !ctx->park_cancel_fn && !ctx->park_cancel_arg);
    CHECK(!ctx->park_deadline_ns && arg == &starts && out == &drops);
    ++starts;
    return NULL;
}

static void init_cases(void) {
    for (int cancel = 0; cancel < 2; ++cancel) {
        void* t = kova_sl_task_alloc(256);
        kova_sl_task_set_m23(t, empty, &starts, &drops);
        if (cancel) CHECK(kova_sl_task_cancel_m23(t) == KEEL_POLL_READY);
        else {
            CHECK(kova_execution_step(t) == KEEL_POLL_READY);
            CHECK(kova_sl_task_step_m23(t) == KEEL_POLL_READY);
        }
        CHECK(starts == 1);
        kova_sl_task_free(t);
    }
}

static void withdraw(void* arg) {
    Ctx* ctx = arg;
    CHECK(!ctx->park_cancel_fn && !ctx->park_cancel_arg);
    CHECK(kova_tc_phase(kova_sl_tc_load(ctx->sched_task_view)) == KOVA_TC_RUNNING);
    ++callbacks;
}

static keel_os_thread_t reader;

static void lease_reader(void* raw) {
    Ctx* ctx = raw;
    void* task = ctx->sched_task_view;
    uint64_t word;
    do {
        word = kova_sl_tc_load(task);
    } while (kova_tc_phase(word) == KOVA_TC_ARMING);
    CHECK(kova_tc_phase(word) == KOVA_TC_EARLY_NOTIFIED);
    CHECK(ctx->park_cancel_fn == withdraw && ctx->park_cancel_arg == ctx);
    CHECK(!kova_sl_tc_cancel_lease_release(task, kova_tc_gen(word)));
}

static int32_t fail(Frame* f, Ctx* ctx) {
    (void)f;
    void* task = ctx->sched_task_view;
    uint64_t gen = kova_sl_tc_begin_arm(task, NULL);
    CHECK(gen);
    kova_sl_task_set_wait_mode(task, KOVA_WAIT_MODE_ATOMIC, gen);
    ctx->park_cancel_arg = ctx;
    ctx->park_cancel_fn = withdraw;
    ctx->park_kind = KEEL_SL_PARK_WAIT_OP;
    bool leased = false;
    CHECK(kova_sl_tc_cancel_request(task, &leased, NULL) == KOVA_TC_CANCEL_LEASED);
    CHECK(leased && keel_os_thread_start(&reader, lease_reader, ctx));
    ctx->vthread_scope = NULL; /* The driver must use the pre-resume key. */
    keel_trap("isolated child");
    return KEEL_POLL_READY;
}

static int32_t release(Frame* f, Ctx* ctx) {
    CHECK(f->flags & KEEL_CORO_HDR_CANCELLING);
    CHECK(!attached || attached->phase == KOVA_DROP);
    ++drops;
    keel_task_frame_free(ctx, f, sizeof(*f), f->flags);
    return KEEL_POLL_READY;
}

static int32_t count(Frame* f, Ctx* ctx) {
    (void)f;
    (void)ctx;
    ++resumes;
    return KEEL_POLL_READY;
}

static int32_t cleanup_child(Frame* f, Ctx* ctx) {
    if (attached) {
        CHECK(attached->phase == KOVA_CLEANUP);
        uint64_t cleanup = attached->view.cleanup_ns;
        uint64_t drop = attached->view.cascade_drop_ns;
        /* Close a deterministic CPU interval inside the continuation. */
        kova_meter_transition(attached, KOVA_CLEANUP, 0, attached->start + 100);
        CHECK(attached->view.cleanup_ns == cleanup + 100);
        CHECK(attached->view.cascade_drop_ns == drop);
    }
    return count(f, ctx);
}

static int32_t pending(Frame* f, Ctx* ctx) {
    CHECK(!attached || attached->phase == KOVA_DROP);
    ++drops;
    if (!f->state++) return KEEL_POLL_PENDING;
    if (f->state == 2) {
        keel_coro_frame_link(ctx, f + 1, cleanup_child, NULL, "cleanup", sizeof(*f), 0);
        return KEEL_POLL_TAILCALL;
    }
    return KEEL_POLL_READY;
}

static void orphan(void* arg, keel_cleanup_reason_t reason) {
    CHECK(reason == KEEL_CLEANUP_CANCEL);
    ++*(int*)arg;
}

static void exercise(int mode) {
    keel_sl_task_layout_t* task = kova_sl_task_alloc(256);
    KovaExecutionMeter meter;
    kova_meter_init(&meter, 42, 32, 0);
    attached = mode == 2 ? &meter : NULL;
    if (attached) CHECK(kova_execution_attach((uintptr_t)task, attached));
    kova_execution_phase((uintptr_t)task, KOVA_RUNNING);
    kova_sl_bind_ctx(task);
    Ctx* ctx = keel_sl_current_ctx();
    ctx->is_m23_frame = ctx->m23_started = 1;
    kova_sl_tc_init(task, false);
    Scope outer = {0}, inner = {0};
    uintptr_t key = (uintptr_t)&inner;
    CHECK(keel_task_timeout_trap_register((uintptr_t)&outer, (uintptr_t)&outer));
    CHECK(keel_task_timeout_trap_register(key, key));
    ctx->vthread_scope = (struct keel_vscope*)key;
    Frame frames[8];
    keel_coro_frame_link(ctx, frames, count, pending, "parent", sizeof(Frame), 0);
    uint32_t flags = KEEL_CORO_HDR_HEAP_FALLBACK;
    Frame* child = keel_task_frame_alloc(ctx, sizeof(Frame), &flags);
    CHECK(child);
    keel_coro_frame_link(ctx, child, fail, release, "child", sizeof(Frame), flags);
    callbacks = drops = resumes = 0;
    task->run.budget = 16;
    int32_t status = mode ? kova_execution_step((void*)task) : kova_sl_task_step_m23((void*)task);
    keel_os_thread_join(reader);
    CHECK(status == KEEL_POLL_PENDING && drops == 2 && callbacks == 1);
    CHECK(inner.trapped && !outer.trapped && !ctx->park_kind && !resumes);
    CHECK(!attached || meter.phase == KOVA_RUNNING);
    kova_execution_phase((uintptr_t)task, KOVA_DROP);
    CHECK(keel_sl_trampoline_cancel(ctx) == KEEL_POLL_READY);
    CHECK(!attached || meter.phase == KOVA_DROP);
    kova_execution_phase((uintptr_t)task, KOVA_RUNNING);
    CHECK(resumes == 1 && drops == 4 && !ctx->active_frame && !ctx->frame_head);
    keel_task_timeout_trap_unregister(key);
    keel_task_timeout_trap_unregister((uintptr_t)&outer);

    int unwound = 0;
    keel_cleanup_node_t node;
    keel_coro_frame_link(ctx, frames, count, NULL, "noop", sizeof(Frame), 0);
    keel_cleanup_push(&node, KEEL_CLEANUP_KIND_DEFER, orphan, &unwound);
    CHECK(keel_sl_trampoline_cancel(ctx) == KEEL_POLL_READY && unwound == 1);
    CHECK(!ctx->cleanup_top && !keel_task_ctx_cold_ro(ctx)->frame_cleanups);

    for (int i = 0; i < 8; ++i)
        keel_coro_frame_link(ctx, frames + i, count, NULL, "chain", sizeof(Frame), 0);
    task->run.budget = 3;
    CHECK(keel_sl_trampoline_run(ctx) == KEEL_POLL_PENDING && resumes == 4);
    CHECK(ctx->park_kind == KEEL_SL_PARK_YIELD && ctx->active_frame == frames + 4);
    task->run.budget = 5;
    ctx->park_kind = KEEL_SL_PARK_NONE;
    CHECK(keel_sl_trampoline_run(ctx) == KEEL_POLL_READY && resumes == 9);
    kova_sl_unbind_ctx(task);
    kova_execution_phase((uintptr_t)task, KOVA_FINISHED);
    kova_sl_task_free((void*)task);
}

static int32_t nested(Frame* frame, Ctx* ctx) {
    (void)frame;
    uintptr_t task = (uintptr_t)ctx->sched_task_view;
    KovaExecutionFactsViewV1 facts;
    CHECK(kova_execution_read(&facts) && facts.task_id == 91);
    uint32_t saved = kova_execution_pause(task);
    CHECK(saved == KOVA_RUNNING);
    exercise(2);
    CHECK(keel_sl_current_ctx() == ctx);
    kova_execution_phase(task, (KovaExecutionPhase)saved);
    CHECK(kova_execution_read(&facts) && facts.task_id == 91 && facts.fuel == 6);
    return KEEL_POLL_READY;
}

static void nested_driver(void) {
    keel_sl_task_layout_t* task = kova_sl_task_alloc(256);
    KovaExecutionMeter meter;
    kova_meter_init(&meter, 91, 7, 0);
    CHECK(kova_execution_attach((uintptr_t)task, &meter));
    kova_execution_phase((uintptr_t)task, KOVA_RUNNING);
    kova_sl_bind_ctx(task);
    Ctx* ctx = keel_sl_current_ctx();
    Scope scope = {0};
    uintptr_t key = (uintptr_t)&scope;
    CHECK(keel_task_timeout_trap_register(key, key));
    ctx->vthread_scope = (struct keel_vscope*)key;
    Frame frame;
    keel_coro_frame_link(ctx, &frame, nested, NULL, "outer", sizeof(frame), 0);
    task->run.budget = 2;
    CHECK(keel_sl_trampoline_run(ctx) == KEEL_POLL_READY);
    CHECK(!scope.trapped && meter.phase == KOVA_RUNNING);
    keel_task_timeout_trap_unregister(key);
    ctx->vthread_scope = NULL;
    kova_sl_unbind_ctx(task);
    kova_execution_phase((uintptr_t)task, KOVA_FINISHED);
    kova_sl_task_free((void*)task);
}

static void dispatch(void* raw) {
    keel_sl_task_layout_t* task = raw;
    while (!__atomic_load_n(&task->frame_head, __ATOMIC_ACQUIRE)) {}
    kova_execution_ready_begin(task);
    KovaExecutionFactsViewV1 snapshot;
    CHECK(kova_execution_ready_snapshot((uintptr_t)task, &snapshot));
    CHECK(snapshot.task_id == 42 && snapshot.fuel == 17);
    kova_execution_phase((uintptr_t)task, KOVA_FINISHED);
}

static void publication(void) {
    keel_sl_task_layout_t task = {0};
    KovaExecutionMeter meter;
    keel_os_thread_t worker;
    CHECK(keel_os_thread_start(&worker, dispatch, &task));
    kova_meter_init(&meter, 42, 17, 0);
    CHECK(kova_execution_attach((uintptr_t)&task, &meter));
    keel_os_thread_join(worker);
    CHECK(!task.frame_head && meter.phase == KOVA_FINISHED);

    enum { N = 4097 };
    keel_sl_task_layout_t* tasks = calloc(N, sizeof(*tasks));
    KovaExecutionMeter* meters = calloc(N, sizeof(*meters));
    CHECK(tasks && meters);
    for (int i = 0; i < N; ++i) {
        kova_meter_init(&meters[i], i + 1, 10, 0);
        CHECK(kova_execution_attach((uintptr_t)&tasks[i], &meters[i]));
        CHECK(!kova_execution_attach((uintptr_t)&tasks[i], &meter));
    }
    for (int i = 0; i < N; ++i)
        kova_execution_phase((uintptr_t)&tasks[i], KOVA_FINISHED);
    free(tasks);
    free(meters);
}

static void* limited(Ctx* ctx, uint64_t* limit) {
    static kova_frame_counters_t owner;
    (void)ctx;
    *limit = 80;
    return &owner;
}

static int32_t trap_destroy(Frame* f, Ctx* ctx) {
    CHECK(f->flags & KEEL_CORO_HDR_CANCELLING);
    CHECK(kova_frame_usage(ctx).live == 2 * sizeof(Frame));
    ++drops;
    keel_trap("cancel destructor");
    return KEEL_POLL_READY;
}

static Frame* trap_init(Ctx* ctx, void* arg, void* out) {
    (void)out;
    uint32_t parent_flags = arg ? KEEL_CORO_HDR_HEAP_FALLBACK : 0;
    uint32_t child_flags = parent_flags;
    Frame* parent = keel_task_frame_alloc(ctx, sizeof(Frame), &parent_flags);
    Frame* child = keel_task_frame_alloc(ctx, sizeof(Frame), &child_flags);
    CHECK(parent && child);
    keel_coro_frame_link(ctx, parent, NULL, release, "parent", sizeof(Frame), parent_flags);
    keel_coro_frame_link(ctx, child, NULL, trap_destroy, "child", sizeof(Frame), child_flags);
    keel_trap("cancel chain");
    return child;
}

static int64_t cancel_chain(void* arg) {
    return keel_sl_block_on_init(trap_init, arg, NULL);
}

static keel_trap_decision_t recover(void* arg, const keel_trap_info_t* info, bool locked) {
    (void)arg;
    (void)info;
    CHECK(!locked);
    return KEEL_TRAP_DECISION_ISOLATE_TASK;
}

static void trapped_reservations(bool heap) {
    keel_trap_info_t info;
    void* task = kova_sl_task_alloc(256);
    kova_sl_bind_ctx(task);
    drops = 0;
    attached = NULL;
    CHECK(!keel_rt_isolate_call(cancel_chain, heap ? &info : NULL, recover, NULL, NULL, &info));
    KovaFrameUsage usage = kova_frame_usage(NULL);
    CHECK(drops == 2 && usage.live == 0 && usage.heap_live == 0);
    kova_sl_unbind_ctx(task);
    kova_sl_task_free(task);
}

static void reservations(void) {
    void* task = kova_sl_task_alloc(256);
    kova_sl_bind_ctx(task);
    Ctx* ctx = keel_sl_current_ctx();
    kova_frame_install_owner(limited);
    uint32_t flags = KEEL_CORO_HDR_HEAP_FALLBACK;
    void* local = keel_task_frame_alloc(ctx, 0, NULL);
    void* heap = keel_task_frame_alloc(ctx, 17, &flags);
    void* slab = keel_task_frame_alloc(ctx, 31, NULL);
    CHECK(local && heap && slab);
    CHECK(!keel_task_frame_alloc(ctx, 1, NULL));
    CHECK(!keel_task_frame_alloc(ctx, SIZE_MAX, NULL));
    KovaFrameUsage usage = kova_frame_usage(ctx);
    CHECK(usage.live == 80 && usage.heap_live == 32 && usage.inline_live == 16);
    keel_task_frame_free(ctx, slab, 31, 0);
    keel_task_frame_free(ctx, heap, 17, flags);
    keel_task_frame_free(ctx, local, 0, 0);
    usage = kova_frame_usage(ctx);
    CHECK(!usage.live && !usage.inline_live && !usage.heap_live && usage.peak == 80);
    kova_frame_install_owner(NULL);
    kova_sl_unbind_ctx(task);
    kova_sl_task_free(task);
}

int main(void) {
    reservations();
    publication();
    init_cases();
    const char* rounds = getenv("RT053_REPLAY_ROUNDS");
    int repeat = rounds ? atoi(rounds) : 1;
    CHECK(repeat > 0);
    for (int i = 0; i < repeat; ++i) {
        trapped_reservations(false);
        trapped_reservations(true);
        exercise(0);
        exercise(1);
        nested_driver();
    }
    return 0;
}
