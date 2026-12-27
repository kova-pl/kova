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
    atomic_int count, initialized, resumed, cleaned, destroyed;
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
    atomic_init(&g->release, 0); atomic_init(&g->entered, 0);
    atomic_init(&g->sentinel_ran, 0); atomic_init(&g->failed, 0);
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
    atomic_fetch_add_explicit(&task->cleaned, 1, memory_order_release);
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
    event(g->task, "sentinel_complete");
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
        atomic_load_explicit(&g->task->cleaned, memory_order_acquire) ||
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
    int n = atomic_load_explicit(&task->count, memory_order_acquire);
    uint64_t enter = 0, leave = 0;
    for (int i = 0; i < n; ++i) {
        if (!enter && !strcmp(task->events[i].name, "resume_enter")) enter = task->events[i].time_ns;
        if (enter && !strcmp(task->events[i].name, "resume_exit")) { leave = task->events[i].time_ns; break; }
    }
    require(enter && leave >= enter, "resume elapsed interval");
    printf("{\"type\":\"trace\",\"policy\":\"%s\",\"case\":\"%s\",\"task_id\":1,\"owner\":%" PRIu64 ",\"pump_requested_steps\":%d,\"pump_returned_steps\":%" PRId64 ",\"pump_elapsed_ns\":%" PRIu64 ",\"resume_enter_ns\":%" PRIu64 ",\"resume_exit_ns\":%" PRIu64 ",\"continuous_resume_ns\":%" PRIu64 ",\"checksum\":%" PRIu64 ",\"events\":[", policies[policy], cases[task->kind], owner, policy == 1 ? 0 : 1, steps, elapsed, enter, leave, leave - enter, task->checksum);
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
    require(atomic_load(&task.initialized) == 1 && atomic_load(&task.cleaned) == 1 &&
            atomic_load(&task.destroyed) == 1, "frame lifecycle");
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
    probe_task_t timer = {0};
    int timer_suspended = 0;
    for (int attempt = 0; attempt < 5; ++attempt) {
        memset(&timer, 0, sizeof(timer));
        timer.manager = local; timer.sleep_ns = INT64_C(20000000);
        require(keel_vthread_spawn_stackless_frame(local, probe_init, &timer, NULL) == KEEL_SPAWN_OK, "timer task");
        require(keel_vthread_pump(local, 1) == 1, "timer first dispatch");
        if (atomic_load(&timer.resumed) == 1 && atomic_load(&timer.cleaned) == 0) {
            timer_suspended = 1;
            break;
        }
        require(atomic_load(&timer.resumed) >= 2, "inline timer dispatch incomplete");
        require(keel_vthread_join(local, 0) == 1, "inline timer drain");
        require(atomic_load(&timer.cleaned) == 1 && atomic_load(&timer.destroyed) == 1,
                "inline timer teardown");
        require(keel_vthread_active(local) == 0, "inline timer leaked");
    }
    require(timer_suspended, "timer never suspended across bounded attempts");
    gate_t pause; gate_init(&pause); keel_os_mutex_lock(&pause.mutex);
    uint64_t until = keel_monotonic_now_ns() + (uint64_t)timer.sleep_ns + UINT64_C(20000000);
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
    int published[2];
    require(keel_vthread_spawn_stackless_frame(manager, probe_init, &tasks[first], NULL) == 0, "first ordered admission");
    published[0] = first + 1;
    require(keel_vthread_spawn_stackless_frame(manager, probe_init, &tasks[second], NULL) == 0, "second ordered admission");
    published[1] = second + 1;
    while (keel_vthread_active(manager)) require(keel_vthread_pump(manager, 1) >= 0, "ordered pump");
    require(keel_vthread_join(manager, 0) == 1, "ordered join");
    require(atomic_load(&tasks[0].destroyed) == 1 && atomic_load(&tasks[1].destroyed) == 1, "ordered cleanup");
    if (json_output) printf("{\"type\":\"deterministic_order\",\"seed\":42,\"order\":[%d,%d]}\n", published[0], published[1]);
    require(keel_vthread_destroy_checked(manager) == 0, "order destroy");
}
typedef struct {
    gate_t *gate;
    atomic_int init_count, resume_count, destroy_count, completed;
} admission_payload_t;
typedef struct { keel_coro_frame_hdr_t hdr; admission_payload_t *payload; } admission_frame_t;
typedef struct {
    const char *name, *entrypoint;
    int id, task_id, pool, limit, status, before, after, sampled;
    admission_payload_t *payload;
} admission_record_t;
typedef struct {
    gate_t gate;
    admission_payload_t payloads[32];
    admission_record_t records[32];
    int count, pool, limit;
    int64_t manager;
} admission_run_t;
static int admission_next_id = 1;
static void admission_wait(admission_payload_t *payload) {
    gate_t *g = payload->gate;
    atomic_store_explicit(&g->entered, 1, memory_order_release);
    keel_os_mutex_lock(&g->mutex);
    while (!atomic_load_explicit(&g->release, memory_order_acquire))
        (void)keel_os_cond_wait(&g->cond, &g->mutex, 0);
    keel_os_mutex_unlock(&g->mutex);
}
static void *admission_entry(void *arg) {
    admission_payload_t *p = arg;
    atomic_fetch_add(&p->resume_count, 1);
    admission_wait(p);
    atomic_fetch_add(&p->completed, 1);
    return NULL;
}
static int32_t admission_resume(keel_coro_frame_hdr_t *hdr, keel_task_ctx_t *ctx) {
    (void)ctx;
    admission_frame_t *f = (admission_frame_t *)hdr;
    atomic_fetch_add(&f->payload->resume_count, 1);
    admission_wait(f->payload);
    atomic_fetch_add(&f->payload->completed, 1);
    hdr->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}
static int32_t admission_destroy(keel_coro_frame_hdr_t *hdr, keel_task_ctx_t *ctx) {
    admission_frame_t *f = (admission_frame_t *)hdr;
    admission_payload_t *p = f->payload;
    hdr->flags |= KEEL_CORO_HDR_COMPLETED;
    keel_task_frame_free(ctx, hdr, hdr->async_hdr.frame_size, hdr->flags);
    atomic_fetch_add(&p->destroy_count, 1);
    return KEEL_POLL_READY;
}
static keel_coro_frame_hdr_t *admission_init(keel_task_ctx_t *ctx, void *arg, void *out) {
    (void)out;
    admission_payload_t *p = arg;
    uint32_t flags = 0;
    admission_frame_t *f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    require(f != NULL, "admission frame allocation");
    memset(f, 0, sizeof(*f)); f->payload = p;
    atomic_fetch_add(&p->init_count, 1);
    keel_coro_frame_link(ctx, &f->hdr, admission_resume, admission_destroy,
                         "kov2022.admission", sizeof(*f), flags);
    return &f->hdr;
}
static void admission_run_init(admission_run_t *run, int pool, int limit) {
    memset(run, 0, sizeof(*run)); run->pool = pool; run->limit = limit;
    for (int i = 0; i < 32; ++i) {
        atomic_init(&run->payloads[i].init_count, 0);
        atomic_init(&run->payloads[i].resume_count, 0);
        atomic_init(&run->payloads[i].destroy_count, 0);
        atomic_init(&run->payloads[i].completed, 0);
    }
    gate_init(&run->gate);
    run->manager = pool ? keel_vthread_isolated_create(1, limit) : keel_vthread_local_create(limit);
    require(run->manager != 0, "admission manager create");
}
static void admission_attempt(admission_run_t *run, const char *name, int frame, int null_fn,
                              int expected, int sampled) {
    require(run->count < 32, "admission records overflow");
    int idx = run->count++;
    admission_payload_t *p = &run->payloads[idx]; p->gate = &run->gate;
    admission_record_t *r = &run->records[idx];
    r->name = name; r->entrypoint = frame ? "m23_frame" : "legacy_entry";
    r->id = admission_next_id++; r->task_id = r->id + 1000;
    r->pool = run->pool; r->limit = run->limit; r->payload = p; r->sampled = sampled;
    if (sampled) r->before = (int)keel_vthread_active(run->manager);
    r->status = frame ? keel_vthread_spawn_stackless_frame(run->manager, null_fn ? NULL : admission_init, p, NULL)
                      : (int)keel_vthread_spawn_stackless(run->manager, null_fn ? NULL : admission_entry, p);
    if (sampled) r->after = (int)keel_vthread_active(run->manager);
    require(r->status == expected, "unexpected admission status");
    if (sampled) require(r->after == r->before + (expected == KEEL_SPAWN_OK), "frozen active accounting");
}
static void admission_release(admission_run_t *run) {
    keel_os_mutex_lock(&run->gate.mutex);
    atomic_store_explicit(&run->gate.release, 1, memory_order_release);
    keel_os_cond_broadcast(&run->gate.cond);
    keel_os_mutex_unlock(&run->gate.mutex);
}
static void admission_drain(admission_run_t *run) {
    require(keel_vthread_join(run->manager, 0) == 1, "admission join");
    require(keel_vthread_active(run->manager) == 0, "admission active after drain");
}
static void admission_finish(admission_run_t *run) {
    admission_drain(run);
    for (int i = 0; i < run->count; ++i) {
        admission_record_t *r = &run->records[i]; admission_payload_t *p = r->payload;
        int accepted = r->status == KEEL_SPAWN_OK;
        int is_frame = !strcmp(r->entrypoint, "m23_frame");
        require(atomic_load(&p->init_count) == (accepted && is_frame), "admission init ownership");
        require(atomic_load(&p->resume_count) == accepted, "admission body ownership");
        require(atomic_load(&p->destroy_count) == (accepted && is_frame), "admission frame cleanup");
        require(atomic_load(&p->completed) == accepted, "admission completion");
        if (json_output) {
            printf("{\"type\":\"admission\",\"schema_version\":1,\"case\":\"%s\",\"attempt_id\":%d,\"task_id\":%d,\"task_kind\":\"stackless\",\"policy\":\"%s\",\"executor\":\"%s\",\"entrypoint\":\"%s\",\"workers_requested\":%d,\"limit_requested\":%d,", r->name, r->id, r->task_id, r->pool ? "thread_pool" : "local_pump", r->pool ? "pool" : "local_pump", r->entrypoint, r->pool ? 1 : 0, r->limit);
            if (r->sampled) printf("\"active_before\":%d,\"active_after\":%d,\"active_source\":\"manager_stackless_only_quiescent\",", r->before, r->after);
            else printf("\"active_before\":null,\"active_after\":null,\"active_source\":\"not_sampled_concurrent\",");
            printf("\"status\":%d,\"accepted\":%s,\"published\":%s,\"init_count\":%d,\"resume_count\":%d,\"destroy_complete_count\":%d,\"payload_owner\":\"%s\"}\n", r->status, accepted ? "true" : "false", accepted ? "true" : "false", atomic_load(&p->init_count), atomic_load(&p->resume_count), atomic_load(&p->destroy_count), accepted ? "runtime" : "submitter");
        }
    }
    require(keel_vthread_destroy_checked(run->manager) == 0, "admission destroy");
    gate_destroy(&run->gate);
}
static void test_capacity_case(int pool, int frame_first) {
    admission_run_t run; admission_run_init(&run, pool, 2);
    const char *order = frame_first ? "frame_then_entry" : "entry_then_frame";
    admission_attempt(&run, order, frame_first, 0, KEEL_SPAWN_OK, 1);
    if (pool) wait_flag(&run.gate.entered);
    admission_attempt(&run, order, !frame_first, 0, KEEL_SPAWN_OK, 1);
    admission_attempt(&run, "capacity_full", 0, 0, KEEL_SPAWN_OVERLOADED, 1);
    admission_attempt(&run, "capacity_full", 1, 0, KEEL_SPAWN_OVERLOADED, 1);
    admission_release(&run); admission_drain(&run);
    admission_attempt(&run, "capacity_recovery", 1, 0, KEEL_SPAWN_OK, 0);
    admission_drain(&run);
    admission_finish(&run);
}
static void test_close_case(int pool) {
    admission_run_t run; admission_run_init(&run, pool, 2);
    admission_attempt(&run, "full_before_close", 0, 0, KEEL_SPAWN_OK, 1);
    if (pool) wait_flag(&run.gate.entered);
    admission_attempt(&run, "full_before_close", 1, 0, KEEL_SPAWN_OK, 1);
    keel_vthread_close(run.manager);
    admission_attempt(&run, "full_and_closed", 0, 0, KEEL_SPAWN_SHUTTING_DOWN, 1);
    admission_attempt(&run, "full_and_closed", 1, 0, KEEL_SPAWN_SHUTTING_DOWN, 1);
    admission_release(&run); admission_drain(&run);
    admission_attempt(&run, "closed", 0, 0, KEEL_SPAWN_SHUTTING_DOWN, 1);
    admission_attempt(&run, "closed", 1, 0, KEEL_SPAWN_SHUTTING_DOWN, 1);
    admission_finish(&run);
}
static void test_unlimited_and_null(int pool) {
    admission_run_t run; admission_run_init(&run, pool, 0);
    admission_attempt(&run, "null_entry", 0, 1, KEEL_SPAWN_SHUTTING_DOWN, 1);
    admission_attempt(&run, "null_entry", 1, 1, KEEL_SPAWN_SHUTTING_DOWN, 1);
    admission_attempt(&run, "limit_zero", 0, 0, KEEL_SPAWN_OK, 1);
    if (pool) wait_flag(&run.gate.entered);
    admission_attempt(&run, "limit_zero", 1, 0, KEEL_SPAWN_OK, 1);
    admission_attempt(&run, "limit_zero", 1, 0, KEEL_SPAWN_OK, 1);
    admission_release(&run); admission_finish(&run);
}
static void test_isolation(int pool) {
    admission_run_t a, b; admission_run_init(&a, pool, 2); admission_run_init(&b, pool, 2);
    admission_attempt(&a, "isolation_full", 0, 0, KEEL_SPAWN_OK, 1);
    if (pool) wait_flag(&a.gate.entered);
    admission_attempt(&a, "isolation_full", 1, 0, KEEL_SPAWN_OK, 1);
    admission_attempt(&a, "isolation_rejected", 1, 0, KEEL_SPAWN_OVERLOADED, 1);
    admission_attempt(&b, "isolation_other", 1, 0, KEEL_SPAWN_OK, 1);
    admission_release(&a); admission_release(&b);
    admission_finish(&a); admission_finish(&b);
}
static void test_admission_matrix(void) {
    keel_sl_stats_t before = keel_sl_global_stats();
    for (int pool = 0; pool < 2; ++pool) {
        test_capacity_case(pool, 0); test_capacity_case(pool, 1);
        test_close_case(pool); test_unlimited_and_null(pool); test_isolation(pool);
    }
    keel_sl_stats_t after = keel_sl_global_stats();
    require(after.active == before.active, "admission leaked active tasks");
    require(after.frame_bytes_live == before.frame_bytes_live, "admission leaked frames");
}

int main(int argc, char **argv) {
    if (argc < 2 || (strcmp(argv[1], "--self-test") && strcmp(argv[1], "--json"))) {
        fprintf(stderr, "usage: %s --self-test|--json [--det-order 1,2]\n", argv[0]); return 2;
    }
    json_output = strcmp(argv[1], "--json") == 0;
    require(argc == 2 || (argc == 4 && !strcmp(argv[2], "--det-order")), "invalid arguments");
    test_pump_contract();
    test_admission_matrix();
    test_deterministic_order(argc == 4 ? argv[3] : "1,2");
    for (int p = 0; p < 3; ++p) for (int c = 0; c < 5; ++c) test_lifecycle(p, (case_t)c);
    return 0;
}
