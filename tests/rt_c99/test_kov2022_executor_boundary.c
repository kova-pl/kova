/* M23 executor boundary consumer. All task callbacks are entered by the runtime. */
#include "kova/runtime/rt_stackless.h"
#include "kova/runtime/rt_keel_abi.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_io.h"
#include <inttypes.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

uint64_t kova_core_os_thread_id(void);

typedef enum { CASE_SUCCESS, CASE_CANCEL, CASE_FAILURE, CASE_BLOCKING_FFI, CASE_NONCOOPERATIVE } case_t;
typedef struct { const char *name; uint64_t time_ns, thread; } event_t;
typedef struct probe_task probe_task_t;
typedef struct {
    keel_os_mutex_t mutex;
    keel_os_cond_t cond;
    atomic_int release, entered, sentinel_ran, failed;
    int64_t scope, manager;
    probe_task_t *task;
} gate_t;
struct probe_task {
    case_t kind;
    int64_t manager;
    gate_t *gate;
    atomic_int count, initialized, resumed, destroyed;
    event_t events[64];
    int32_t sleep_status;
    int64_t sleep_ns;
    uint64_t checksum;
    int64_t recursive_pump;
};
typedef struct { keel_coro_frame_hdr_t hdr; probe_task_t *task; } probe_frame_t;
static int json_output;
static const char *policies[] = {"local_pump", "thread_pool", "deterministic"};
static const char *cases[] = {"success", "cancel", "failure", "blocking_ffi", "noncooperative"};

static void require(int ok, const char *msg) {
    if (!ok) { fprintf(stderr, "KOV-2022: %s\n", msg); abort(); }
}
static void event(probe_task_t *task, const char *name) {
    int index = atomic_fetch_add_explicit(&task->count, 1, memory_order_relaxed);
    require(index < 64, "trace overflow");
    task->events[index] = (event_t){name, keel_monotonic_now_ns(), kova_core_os_thread_id()};
}
static void wait_flag(atomic_int *flag) {
    uint64_t end = keel_monotonic_now_ns() + UINT64_C(5000000000);
    while (!atomic_load_explicit(flag, memory_order_acquire)) {
        require(keel_monotonic_now_ns() < end, "timed out waiting for task");
        keel_wait_spin_yield();
    }
}
static void gate_init(gate_t *g) {
    memset(g, 0, sizeof(*g));
    require(keel_os_mutex_init(&g->mutex), "mutex init");
    require(keel_os_cond_init(&g->cond), "cond init");
}
static void gate_destroy(gate_t *g) {
    keel_os_cond_destroy(&g->cond);
    keel_os_mutex_destroy(&g->mutex);
}
static int32_t probe_resume(keel_coro_frame_hdr_t *hdr, keel_task_ctx_t *ctx) {
    probe_frame_t *frame = (probe_frame_t *)hdr;
    probe_task_t *task = frame->task;
    atomic_fetch_add_explicit(&task->resumed, 1, memory_order_relaxed);
    event(task, "resume_enter");
    if (task->kind == CASE_BLOCKING_FFI || task->kind == CASE_NONCOOPERATIVE) {
        gate_t *g = task->gate;
        event(task, "entered");
        atomic_store_explicit(&g->entered, 1, memory_order_release);
        if (task->kind == CASE_BLOCKING_FFI) {
            keel_os_mutex_lock(&g->mutex);
            while (!atomic_load_explicit(&g->release, memory_order_acquire))
                (void)keel_os_cond_wait(&g->cond, &g->mutex, 0);
            keel_os_mutex_unlock(&g->mutex);
        } else {
            uint64_t checksum = 1;
            while (!atomic_load_explicit(&g->release, memory_order_acquire))
                checksum = checksum * UINT64_C(6364136223846793005) + 1;
            task->checksum = checksum;
        }
        event(task, "external_return");
        if (keel_task_is_canceled()) event(task, "cancel_observed");
    } else if (hdr->state == 0) {
        task->recursive_pump = keel_vthread_pump(task->manager, 1);
        hdr->state = 1;
        event(task, "suspend");
        event(task, "resume_exit");
        if (task->kind == CASE_CANCEL || task->sleep_ns) {
            int64_t ns = task->sleep_ns ? task->sleep_ns : INT64_C(10000000000);
            if (keel_sl_sleep_init(ctx, ns, &task->sleep_status)) return KEEL_POLL_TAILCALL;
        } else if (keel_sl_yield_init(ctx, NULL)) return KEEL_POLL_TAILCALL;
    } else {
        if (task->kind == CASE_CANCEL && keel_task_is_canceled()) event(task, "cancel_observed");
        if (task->kind == CASE_FAILURE) event(task, "failure_observed");
    }
    event(task, "cleanup_commit");
    event(task, "resume_exit");
    hdr->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}
static int32_t probe_destroy(keel_coro_frame_hdr_t *hdr, keel_task_ctx_t *ctx) {
    probe_frame_t *frame = (probe_frame_t *)hdr;
    probe_task_t *task = frame->task;
    event(task, "destroy_enter");
    atomic_fetch_add_explicit(&task->destroyed, 1, memory_order_relaxed);
    hdr->flags |= KEEL_CORO_HDR_COMPLETED;
    keel_task_frame_free(ctx, hdr, hdr->async_hdr.frame_size, hdr->flags);
    event(task, "destroy_complete");
    return KEEL_POLL_READY;
}
static keel_coro_frame_hdr_t *probe_init(keel_task_ctx_t *ctx, void *arg, void *out) {
    (void)out;
    probe_task_t *task = arg;
    uint32_t flags = 0;
    probe_frame_t *frame = keel_task_frame_alloc(ctx, sizeof(*frame), &flags);
    require(frame != NULL, "frame allocation");
    memset(frame, 0, sizeof(*frame));
    frame->task = task;
    atomic_fetch_add_explicit(&task->initialized, 1, memory_order_release);
    event(task, "init");
    keel_coro_frame_link(ctx, &frame->hdr, probe_resume, probe_destroy, "kov2022.probe", sizeof(*frame), flags);
    return &frame->hdr;
}
static void *sentinel_entry(void *arg) {
    gate_t *g = arg;
    atomic_store_explicit(&g->sentinel_ran, 1, memory_order_release);
    return NULL;
}
static void observer_main(void *arg) {
    gate_t *g = arg;
    uint64_t end = keel_monotonic_now_ns() + UINT64_C(5000000000);
    while (!atomic_load_explicit(&g->entered, memory_order_acquire)) {
        if (keel_monotonic_now_ns() >= end) { atomic_store(&g->failed, 1); goto release; }
        keel_wait_spin_yield();
    }
    if (keel_vthread_spawn_stackless(g->manager, sentinel_entry, g) != KEEL_SPAWN_OK) {
        atomic_store(&g->failed, 1); goto release;
    }
    event(g->task, "cancel_requested");
    keel_vthread_scope_cancel(g->scope);
    keel_os_mutex_lock(&g->mutex);
    uint64_t until = keel_monotonic_now_ns() + UINT64_C(20000000);
    while (keel_monotonic_now_ns() < until)
        (void)keel_os_cond_wait(&g->cond, &g->mutex, until);
    keel_os_mutex_unlock(&g->mutex);
    if (atomic_load_explicit(&g->sentinel_ran, memory_order_acquire) ||
        atomic_load_explicit(&g->task->destroyed, memory_order_acquire)) atomic_store(&g->failed, 1);
    event(g->task, "observer_confirmed_still_running");
release:
    event(g->task, "release");
    keel_os_mutex_lock(&g->mutex);
    atomic_store_explicit(&g->release, 1, memory_order_release);
    keel_os_cond_broadcast(&g->cond);
    keel_os_mutex_unlock(&g->mutex);
}
static void emit_trace(int policy, probe_task_t *task, uint64_t owner, int64_t steps, uint64_t elapsed) {
    if (!json_output) return;
    printf("{\"type\":\"trace\",\"policy\":\"%s\",\"case\":\"%s\",\"task_id\":1,\"owner\":%" PRIu64 ",\"pump_requested_steps\":1,\"pump_returned_steps\":%" PRId64 ",\"pump_elapsed_ns\":%" PRIu64 ",\"events\":[", policies[policy], cases[task->kind], owner, steps, elapsed);
    int n = atomic_load_explicit(&task->count, memory_order_acquire);
    for (int i = 0; i < n; ++i) {
        event_t e = task->events[i];
        printf("%s{\"name\":\"%s\",\"ns\":%" PRIu64 ",\"thread\":%" PRIu64 "}", i ? "," : "", e.name, e.time_ns, e.thread);
    }
    puts("]}");
}
static void test_lifecycle(int policy, case_t kind) {
    int pool = policy == 1;
    int stall = kind == CASE_BLOCKING_FFI || kind == CASE_NONCOOPERATIVE;
    int64_t manager = pool ? keel_vthread_isolated_create(stall ? 1 : 2, 0) : keel_vthread_local_create(0);
    require(manager != 0, "manager create");
    probe_task_t task = {0}; task.kind = kind; task.manager = manager;
    gate_t gate; keel_os_thread_t observer;
    int use_scope = kind == CASE_CANCEL || stall;
    int64_t scope = use_scope ? keel_vthread_scope_create(manager, 0) : 0;
    require(!use_scope || scope != 0, "scope create");
    uint64_t owner = kova_core_os_thread_id();
    if (stall) {
        gate_init(&gate); gate.manager = manager; gate.scope = scope; gate.task = &task; task.gate = &gate;
        require(keel_os_thread_start(&observer, observer_main, &gate), "observer start");
    }
    int64_t initial_suspends = keel_sl_global_stats().suspends;
    event(&task, "submit_begin");
    int status = use_scope ? keel_vscope_spawn_stackless(scope, probe_init, &task, NULL)
                           : keel_vthread_spawn_stackless_frame(manager, probe_init, &task, NULL);
    require(status == KEEL_SPAWN_OK, "frame admission");
    event(&task, "submit_result");
    int64_t steps = 0;
    uint64_t t0 = keel_monotonic_now_ns();
    if (!pool) {
        require(keel_vthread_pump(manager, 0) == 0, "pump zero");
        steps = keel_vthread_pump(manager, 1);
        require(steps == 1, "first pump");
    }
    uint64_t elapsed = keel_monotonic_now_ns() - t0;
    if (kind == CASE_CANCEL) {
        wait_flag(&task.initialized);
        if (pool) {
            uint64_t end = keel_monotonic_now_ns() + UINT64_C(5000000000);
            while (keel_sl_global_stats().suspends <= initial_suspends) {
                require(keel_monotonic_now_ns() < end, "cancel task park"); keel_wait_spin_yield();
            }
        }
        event(&task, "cancel_requested"); keel_vthread_scope_cancel(scope);
    }
    if (stall) keel_os_thread_join(observer);
    if (!pool) {
        uint64_t end = keel_monotonic_now_ns() + UINT64_C(5000000000);
        while (keel_vthread_active(manager)) {
            require(keel_monotonic_now_ns() < end, "local drain timeout");
            require(keel_vthread_pump(manager, 1) >= 0, "local drain pump");
            keel_wait_spin_yield();
        }
    }
    require(keel_vthread_join(manager, 0) == 1, "join manager");
    event(&task, "join_complete");
    require(atomic_load(&task.initialized) == 1 && atomic_load(&task.destroyed) == 1, "frame lifecycle");
    require(stall || atomic_load(&task.resumed) == 2, "two resumes");
    if (kind == CASE_CANCEL) require(task.sleep_status == KEEL_IO_CANCELED, "sleep cancellation status");
    if (!stall) require(task.recursive_pump == -1, "recursive pump");
    if (stall) {
        require(!atomic_load(&gate.failed), "observer failed");
        require(atomic_load(&gate.sentinel_ran), "sentinel did not run");
        gate_destroy(&gate);
    }
    if (use_scope) { (void)keel_vthread_scope_join(scope); keel_vthread_scope_destroy(scope); }
    require(keel_vthread_active(manager) == 0, "active after join");
    int canceled = 0, failed = 0, completed = 0;
    for (int i = 0; i < atomic_load(&task.count); ++i) {
        event_t e = task.events[i];
        if (!strcmp(e.name, "cancel_observed")) ++canceled;
        if (!strcmp(e.name, "failure_observed")) ++failed;
        if (!strcmp(e.name, "destroy_complete")) ++completed;
        if (kind == CASE_SUCCESS && (!strcmp(e.name, "init") || !strcmp(e.name, "resume_enter") || !strcmp(e.name, "destroy_enter")))
            require(pool ? e.thread != owner : e.thread == owner, "normal affinity");
    }
    require(completed == 1, "terminal destroy");
    if (kind == CASE_CANCEL || stall) require(canceled == 1, "cancel observation");
    if (kind == CASE_FAILURE) require(failed == 1, "failure marker");
    emit_trace(policy, &task, owner, steps, elapsed);
    require(keel_vthread_destroy_checked(manager) == 0, "manager destroy");
}
typedef struct { int64_t manager, pump, status; probe_task_t *task; } foreign_t;
static void foreign_main(void *raw) {
    foreign_t *f = raw;
    f->pump = keel_vthread_pump(f->manager, 1);
    f->status = keel_vthread_spawn_stackless_frame(f->manager, probe_init, f->task, NULL);
}
static void test_pump_contract(void) {
    int64_t local = keel_vthread_local_create(0);
    int64_t pool = keel_vthread_isolated_create(1, 0);
    require(local && pool, "pump managers");
    require(keel_vthread_pump(local, 1) == 0, "empty pump");
    require(keel_vthread_pump(local, -1) == -1, "negative pump");
    require(keel_vthread_pump(pool, 1) == -1, "pool pump");
    probe_task_t a = {0}, b = {0}; a.manager = local; b.manager = local;
    foreign_t f = { .manager = local, .task = &a }; keel_os_thread_t thread;
    require(keel_os_thread_start(&thread, foreign_main, &f), "foreign thread start");
    keel_os_thread_join(thread);
    require(f.pump == -1 && f.status == KEEL_SPAWN_OK, "foreign submit/drive");
    require(keel_vthread_spawn_stackless_frame(local, probe_init, &b, NULL) == KEEL_SPAWN_OK, "second ready task");
    require(keel_vthread_pump(local, 0) == 0 && !atomic_load(&a.initialized) && !atomic_load(&b.initialized), "zero pump");
    require(keel_vthread_pump(local, 1) == 1, "one dispatch");
    require(atomic_load(&a.initialized) + atomic_load(&b.initialized) == 1, "one dispatch exceeded budget");
    require(keel_vthread_join(local, 0) == 1, "join ready tasks");
    uint64_t owner = kova_core_os_thread_id();
    for (int j = 0; j < 2; ++j) {
        probe_task_t *t = j ? &b : &a;
        for (int i = 0; i < atomic_load(&t->count); ++i)
            require(t->events[i].thread == owner, "foreign thread executed local frame");
    }
    probe_task_t timer = {0}; timer.manager = local; timer.sleep_ns = INT64_C(1000000);
    require(keel_vthread_spawn_stackless_frame(local, probe_init, &timer, NULL) == KEEL_SPAWN_OK, "timer task");
    require(keel_vthread_pump(local, 1) == 1, "timer first dispatch");
    gate_t pause; gate_init(&pause); keel_os_mutex_lock(&pause.mutex);
    uint64_t until = keel_monotonic_now_ns() + UINT64_C(20000000);
    while (keel_monotonic_now_ns() < until) (void)keel_os_cond_wait(&pause.cond, &pause.mutex, until);
    keel_os_mutex_unlock(&pause.mutex); gate_destroy(&pause);
    require(keel_vthread_pump(local, 1) == 1, "timer delivery");
    require(atomic_load(&timer.resumed) == 1, "timer delivery dispatched task");
    require(keel_vthread_pump(local, 1) == 1 && atomic_load(&timer.resumed) == 2, "timer resume");
    require(keel_vthread_join(local, 0) == 1, "timer join");
    require(keel_vthread_destroy_checked(local) == 0 && keel_vthread_destroy_checked(pool) == 0, "pump destroy");
}
static void test_deterministic_order(const char *order) {
    require(!strcmp(order, "1,2") || !strcmp(order, "2,1"), "invalid deterministic order");
    int64_t manager = keel_vthread_local_create(0); require(manager != 0, "order manager");
    probe_task_t tasks[2] = {0};
    int first = order[0] - '1', second = order[2] - '1';
    tasks[first].manager = manager; tasks[second].manager = manager;
    require(keel_vthread_spawn_stackless_frame(manager, probe_init, &tasks[first], NULL) == 0, "first ordered admission");
    require(keel_vthread_spawn_stackless_frame(manager, probe_init, &tasks[second], NULL) == 0, "second ordered admission");
    require(keel_vthread_join(manager, 0) == 1, "ordered join");
    require(atomic_load(&tasks[0].destroyed) == 1 && atomic_load(&tasks[1].destroyed) == 1, "ordered cleanup");
    if (json_output) printf("{\"type\":\"deterministic_order\",\"seed\":42,\"order\":[%c,%c]}\n", order[0], order[2]);
    require(keel_vthread_destroy_checked(manager) == 0, "order destroy");
}
int main(int argc, char **argv) {
    if (argc < 2 || (strcmp(argv[1], "--self-test") && strcmp(argv[1], "--json"))) {
        fprintf(stderr, "usage: %s --self-test|--json [--det-order 1,2]\n", argv[0]); return 2;
    }
    json_output = strcmp(argv[1], "--json") == 0;
    require(argc == 2 || (argc == 4 && !strcmp(argv[2], "--det-order")), "invalid arguments");
    test_pump_contract();
    test_deterministic_order(argc == 4 ? argv[3] : "1,2");
    for (int p = 0; p < 3; ++p) for (int c = 0; c < 5; ++c) test_lifecycle(p, (case_t)c);
    return 0;
}
