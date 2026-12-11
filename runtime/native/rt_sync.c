#include "keel/runtime/rt_conc.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_keel_abi.h"
#include "keel/runtime/rt_types.h"
#include "rt_cancel_internal.h"
#include "rt_sched_sync_internal.h"

#if defined(__linux__)
#include "flight_recorder.h"
#pragma weak keel_obs_flight_lock_wait
#endif

#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#include <malloc.h>
#endif

#if defined(_MSC_VER)
/* LLD/COFF resolves externals in extracted archive members before /OPT:REF.
 * The cold seed never calls these leaf APIs. Normal links resolve their
 * strong definitions from kova_rt_core, as with the vthread entry fallback. */
_Noreturn void keel_sync_kova_archive_required(void) {
    keel_rt_fatal_trap("native sync operation requires libkova_rt_core.a");
}
#define KEEL_SYNC_COFF_FALLBACK(name) \
    __pragma(comment(linker, "/alternatename:" #name "=keel_sync_kova_archive_required"))
KEEL_SYNC_COFF_FALLBACK(keel_comutex_init)
KEEL_SYNC_COFF_FALLBACK(keel_comutex_lock)
KEEL_SYNC_COFF_FALLBACK(keel_comutex_unlock)
KEEL_SYNC_COFF_FALLBACK(keel_mpmc_chan_close)
KEEL_SYNC_COFF_FALLBACK(keel_mpmc_chan_create)
KEEL_SYNC_COFF_FALLBACK(keel_mpmc_chan_create_with_permits)
KEEL_SYNC_COFF_FALLBACK(keel_mpmc_chan_finish_permit)
KEEL_SYNC_COFF_FALLBACK(keel_mpmc_chan_recv_wait)
KEEL_SYNC_COFF_FALLBACK(keel_mpmc_chan_reserve_wait)
KEEL_SYNC_COFF_FALLBACK(keel_mpmc_chan_send_wait)
KEEL_SYNC_COFF_FALLBACK(keel_mpmc_chan_try_recv)
KEEL_SYNC_COFF_FALLBACK(keel_mpmc_chan_try_recv_status)
KEEL_SYNC_COFF_FALLBACK(keel_mpmc_chan_try_send_status)
KEEL_SYNC_COFF_FALLBACK(keel_mpmc_chan_wait_op_arm_recv)
KEEL_SYNC_COFF_FALLBACK(keel_mpmc_chan_wait_op_arm_send)
KEEL_SYNC_COFF_FALLBACK(keel_select_wait)
KEEL_SYNC_COFF_FALLBACK(keel_semaphore_acquire_wait)
KEEL_SYNC_COFF_FALLBACK(keel_semaphore_init)
KEEL_SYNC_COFF_FALLBACK(keel_semaphore_release)
KEEL_SYNC_COFF_FALLBACK(keel_sync_flight_apply)
KEEL_SYNC_COFF_FALLBACK(keel_sync_flight_publish)
KEEL_SYNC_COFF_FALLBACK(keel_sync_once_elect)
KEEL_SYNC_COFF_FALLBACK(keel_sync_once_map_enter)
KEEL_SYNC_COFF_FALLBACK(keel_sync_once_map_leave)
KEEL_SYNC_COFF_FALLBACK(keel_sync_once_publish)
KEEL_SYNC_COFF_FALLBACK(keel_wait_queue_push)
#undef KEEL_SYNC_COFF_FALLBACK
#endif

typedef struct {
    keel_os_mutex_t* gate;
    keel_carrier_wait_queue_t queue;
    struct flight_entry* flights;
} sync_source_t;

extern keel_os_mutex_t* keel_os_mutex_create(void);
extern void keel_os_mutex_delete(keel_os_mutex_t* mutex);
extern sync_source_t* kova_sync_source_for(const void* resource);

static bool source_init(sync_source_t* source) {
    keel_carrier_wait_queue_init(&source->queue);
    source->flights = NULL;
    source->gate = keel_os_mutex_create();
    return source->gate != NULL;
}

_Static_assert((int)KEEL_WAIT_OK == (int)KEEL_WAIT_COMPLETED, "wait status mismatch");
_Static_assert((int)KEEL_SYNC_WAIT_CANCELED == (int)KEEL_WAIT_CANCELED, "wait status mismatch");
_Static_assert((int)KEEL_SYNC_WAIT_TIMED_OUT == (int)KEEL_WAIT_TIMED_OUT, "wait status mismatch");
_Static_assert((int)KEEL_SYNC_WAIT_CLOSED == (int)KEEL_WAIT_CLOSED, "wait status mismatch");

typedef struct {
    uint64_t deadline;
    size_t deadline_arm;
    keel_cancel_state_t* cancel;
    size_t cancel_arm;
    keel_exec_rec_t* task;
    bool uninterruptible;
    const keel_select_arm_t* arms;
    size_t count;
} sync_limits_t;

typedef struct {
    keel_wait_op_t* op;
    sync_limits_t limits;
} sync_request_t;

typedef struct {
    sync_request_t* request;
    size_t arm;
    keel_cancel_subscription_t subscription;
} sync_cancellation_t;

typedef struct sync_waiter sync_waiter_t;
/* Test readiness and commit under the resource lock and the operation gate.
 * A false return must leave the predicate and caller outputs untouched. */
typedef keel_wait_outcome_t (*sync_apply_fn)(sync_waiter_t*);
typedef int32_t (*sync_native_predicate_fn)(uintptr_t, uintptr_t, uintptr_t, uintptr_t, uintptr_t);
struct sync_waiter {
    keel_carrier_wait_node_t* node;
    keel_carrier_wait_node_t embedded;
    sync_source_t* source;
    const void* owner;
    sync_apply_fn apply;
    void* data;
    size_t arm;
    void (*retire)(sync_waiter_t*);
    /* Bounded channels publish a relaxed waiter hint that senders and
     * receivers consult before taking the gate. The waiter that registers
     * owns the matching decrement. */
    atomic_size_t* parked_counter;
    sync_native_predicate_fn native_predicate;
    uintptr_t native_args[3];
#if defined(__linux__)
    uint64_t flight_task;
#endif
    uint16_t wait_kind;
};

static void sync_cancel(void* arg) {
    sync_cancellation_t* cancel = arg;
    keel_wait_op_try_complete(cancel->request->op, KEEL_WAIT_CANCELED, cancel->arm, 0);
}

static void sync_subscribe(sync_cancellation_t* reg, sync_request_t* request,
                           size_t arm, keel_cancel_state_t* cancel) {
    reg->request = request;
    reg->arm = arm;
    kova_cancel_attach(&reg->subscription, cancel, NULL, sync_cancel, reg);
}

static void sync_unsubscribe(sync_cancellation_t* reg) {
    if (reg->subscription.state) kova_cancel_detach(&reg->subscription);
}

static void sync_add_deadline(sync_limits_t* limits, int64_t deadline, size_t arm) {
    if (deadline > 0 && (!limits->deadline || (uint64_t)deadline < limits->deadline)) {
        limits->deadline = (uint64_t)deadline;
        limits->deadline_arm = arm;
    }
}

static sync_limits_t sync_limits(keel_cancel_state_t* cancel, int64_t deadline) {
    sync_limits_t limits = {
        .deadline_arm = KEEL_WAIT_NO_ARM, .cancel = cancel, .cancel_arm = KEEL_WAIT_NO_ARM,
        .task = keel_task_interruptible_exec(),
    };
    uint64_t shield_deadline = keel_task_shield_state().deadline_ns;
    sync_add_deadline(&limits, shield_deadline > INT64_MAX ? INT64_MAX : (int64_t)shield_deadline,
                       KEEL_WAIT_NO_ARM);
    sync_add_deadline(&limits, deadline, KEEL_WAIT_NO_ARM);
    if (cancel) sync_add_deadline(&limits, cancel->deadline_ns, KEEL_WAIT_NO_ARM);
    return limits;
}

extern void kova_sync_pump_unlock(sync_source_t*, const void*);
extern void kova_sync_unregister(sync_waiter_t*);

_Static_assert(offsetof(keel_wait_op_t, user) == 96, "wait operation user layout");

static void sync_waiter_init(sync_waiter_t* w, sync_source_t* source, const void* owner,
                             sync_apply_fn apply, void* data, size_t arm) {
    *w = (sync_waiter_t){
        .source = source, .owner = owner, .apply = apply, .data = data, .arm = arm,
        .node = &w->embedded, .embedded = {.arm_index = arm, .owner_ctx = w},
    };
}

static void sync_waiter_bind_node(sync_waiter_t* w, keel_wait_op_t* op) {
    atomic_store_explicit(&w->node->done, 0, memory_order_relaxed);
    w->node->op = op;
    w->node->arm_index = w->arm;
    w->node->owner_ctx = w;
}

static void sync_register(sync_waiter_t* waiter) {
    sync_source_t* source = waiter->source;
    keel_os_mutex_lock(source->gate);
    keel_carrier_wait_queue_push(&source->queue, waiter->node);
    kova_sync_pump_unlock(source, waiter->owner);
}

typedef struct {
    sync_waiter_t waiter;
    sync_request_t request;
} sync_frame_t;

/* Channel waits extend the scheduler snapshot wait kinds with wire value 6. */
enum { KEEL_OBS_WAIT_CHANNEL = 6 };

bool keel_sched_obs_begin_resource_wait(uint16_t wait_kind, const void* resource);
void keel_sched_obs_end_resource_wait(void);

static keel_wait_outcome_t sync_park(sync_waiter_t* waiter, const sync_request_t* request) {
    /* A retired waiter has published a terminal outcome with its done store.
     * Registration can complete the operation without ever needing to park. */
    if (atomic_load_explicit(&waiter->node->done, memory_order_acquire)) return keel_wait_op_outcome(request->op);
    return keel_wait_op_park_resource(request->op, request->limits.deadline,
                                        !request->limits.uninterruptible, waiter->wait_kind,
                                        waiter->owner);
}

static keel_wait_outcome_t sync_run_wait(sync_waiter_t* waiter, sync_request_t* request,
                                         void (*register_waiter)(sync_waiter_t*)) {
    request->op->user = request;
    sync_waiter_bind_node(waiter, request->op);
    sync_cancellation_t registration;
    sync_subscribe(&registration, request, KEEL_WAIT_NO_ARM, request->limits.cancel);
    register_waiter(waiter);
    keel_wait_outcome_t outcome = sync_park(waiter, request);
    kova_sync_unregister(waiter);
    sync_unsubscribe(&registration);
    return outcome;
}

static keel_wait_status_t sync_wait_blocking(sync_waiter_t* waiter, sync_limits_t limits,
                                             void (*register_waiter)(sync_waiter_t*),
                                             bool data_on_stack) {
    bool may_freeze = keel_carrier_may_freeze();
    bool pin = may_freeze && (data_on_stack || limits.cancel || limits.count);
    if (!may_freeze || pin) {
        keel_wait_op_t op;
        keel_wait_outcome_t outcome = KEEL_WAIT_CLOSED;
        if (pin) keel_coro_pin_freeze();
        if (keel_wait_op_init(&op)) {
            sync_request_t request = {.op = &op, .limits = limits};
            outcome = sync_run_wait(waiter, &request, register_waiter);
            keel_wait_op_destroy(&op);
        }
        if (pin) keel_coro_unpin_freeze();
        return (keel_wait_status_t)outcome;
    }

    sync_frame_t* frame = calloc(1, sizeof(*frame));
    if (!frame) return KEEL_SYNC_WAIT_CLOSED;
    sync_waiter_init(&frame->waiter, waiter->source, waiter->owner, waiter->apply,
                     waiter->data, waiter->arm);
    frame->waiter.retire = waiter->retire;
    frame->waiter.native_predicate = waiter->native_predicate;
    memcpy(frame->waiter.native_args, waiter->native_args, sizeof(waiter->native_args));
#if defined(__linux__)
    frame->waiter.flight_task = waiter->flight_task;
#endif
    frame->waiter.wait_kind = waiter->wait_kind;
    bool inline_op = false;
    frame->request = (sync_request_t){
        .op = keel_carrier_acquire_wait_op(&inline_op), .limits = limits,
    };
    if (!frame->request.op) {
        free(frame);
        return KEEL_SYNC_WAIT_CLOSED;
    }
    keel_wait_outcome_t outcome = sync_run_wait(&frame->waiter, &frame->request, register_waiter);
    keel_carrier_release_wait_op(frame->request.op, inline_op);
    free(frame);
    return (keel_wait_status_t)outcome;
}

static keel_wait_status_t sync_wait(sync_source_t* source, const void* owner,
                                    sync_apply_fn apply, void* data,
                                    keel_cancel_state_t* cancel, int64_t deadline) {
    if (keel_task_is_canceled()) return KEEL_SYNC_WAIT_CANCELED;
    sync_waiter_t waiter;
    sync_waiter_init(&waiter, source, owner, apply, data, KEEL_WAIT_NO_ARM);
    return sync_wait_blocking(&waiter, sync_limits(cancel, deadline), sync_register,
                              data != NULL);
}

enum { SYNC_NATIVE_ONCE_LEADER = 7 };

extern int32_t keel_sync_wait_once(keel_once_t*, keel_cancel_state_t*, int64_t);
extern void keel_sync_once_publish(keel_once_t* once, bool initialized);

/* Invoke foreign initializers on a native frame so native exceptions can unwind. */
keel_wait_status_t keel_once_call(keel_once_t* once, keel_once_init_fn init, void* arg,
                                keel_cancel_state_t* cancel, int64_t deadline_ns) {
    keel_wait_status_t status = keel_sync_wait_once(once, cancel, deadline_ns);
    if (status != SYNC_NATIVE_ONCE_LEADER) return status;
    bool initialized = init && init(arg);
    keel_sync_once_publish(once, initialized);
    return initialized ? KEEL_WAIT_OK : KEEL_SYNC_WAIT_INIT_FAILED;
}

typedef struct flight_entry {
    struct flight_entry* next;
    keel_singleflight_t* flight;
    int64_t key;
    int64_t value;
    bool cache;
    bool ready;
} flight_entry_t;

typedef struct {
    flight_entry_t entry;
    bool shared;
} flight_call_t;

extern bool keel_sync_flight_apply(flight_call_t* call, flight_entry_t** head);
extern void keel_sync_flight_publish(flight_call_t* call, flight_entry_t** head, int64_t value);

_Static_assert(sizeof(flight_entry_t) == 40 && sizeof(flight_call_t) == 48, "flight call layout");
_Static_assert(sizeof(keel_singleflight_entry_t) == 24, "flight cache entry layout");
_Static_assert(offsetof(keel_singleflight_t, count) == 768, "flight cache count offset");

static keel_wait_outcome_t flight_apply(sync_waiter_t* waiter) {
    return keel_sync_flight_apply(waiter->data, &waiter->source->flights) ? KEEL_WAIT_COMPLETED : KEEL_WAIT_PENDING;
}

static keel_wait_status_t flight_execute(keel_singleflight_t* sf, int64_t key, keel_sf_loader_fn loader,
                                        void* ctx, bool cache, int64_t* out, bool* shared,
                                        keel_cancel_state_t* cancel, int64_t deadline_ns) {
    sync_source_t* source = kova_sync_source_for(sf);
    flight_call_t call = {.entry = {.flight = sf, .key = key, .cache = cache}};
    keel_wait_status_t status = sync_wait(source, sf, flight_apply, &call, cancel, deadline_ns);
    if (status != KEEL_WAIT_OK) return status;
    if (!call.shared) {
        int64_t value = loader ? loader(key, ctx) : 0;
        keel_sync_flight_publish(&call, &source->flights, value);
    }
    if (out) *out = call.entry.value;
    if (shared) *shared = call.shared;
    return status;
}

int64_t keel_singleflight_do(keel_singleflight_t* sf, int64_t key, keel_sf_loader_fn loader,
                             void* ctx, bool* shared) {
    int64_t value = 0;
    if (flight_execute(sf, key, loader, ctx, true, &value, shared, NULL, 0) != KEEL_WAIT_OK) abort();
    return value;
}

keel_wait_status_t keel_singleflight_do_wait(keel_singleflight_t* sf, int64_t key,
                                           keel_sf_loader_fn loader, void* ctx, int64_t* out,
                                           bool* shared, keel_cancel_state_t* cancel, int64_t deadline_ns) {
    return flight_execute(sf, key, loader, ctx, false, out, shared, cancel, deadline_ns);
}

typedef struct once_map_entry {
    struct once_map_entry* next;
    keel_once_t once;
    int64_t key;
    int64_t value;
    size_t users;
    bool cached;
} once_map_entry_t;

#define ONCE_MAP_BUCKETS 64
struct keel_once_map {
    once_map_entry_t* buckets[ONCE_MAP_BUCKETS];
    keel_os_mutex_t gate;
};

_Static_assert(sizeof(once_map_entry_t) == 48, "once map entry layout");
_Static_assert(offsetof(keel_once_map_t, gate) == 512, "once map gate offset");

keel_once_map_t* keel_sync_once_map_allocate(void) {
    keel_once_map_t* map = calloc(1, sizeof(*map));
    if (!map) return NULL;
    if (keel_os_mutex_init(&map->gate)) return map;
    free(map);
    return NULL;
}

void keel_sync_once_map_release(keel_once_map_t* map) {
    keel_os_mutex_destroy(&map->gate);
    free(map);
}

extern once_map_entry_t* keel_sync_once_map_enter(keel_once_map_t* map, int64_t key);
extern void keel_sync_once_map_leave(keel_once_map_t* map, once_map_entry_t* entry,
                                     bool success, int64_t* out);

typedef struct {
    once_map_entry_t* entry;
    keel_sf_loader_fn load;
    void* ctx;
} once_map_load_t;

static bool once_map_load(void* arg) {
    once_map_load_t* load = arg;
    load->entry->value = load->load ? load->load(load->entry->key, load->ctx) : 0;
    return true;
}

keel_wait_status_t keel_once_map_get_wait(keel_once_map_t* map, int64_t key, keel_sf_loader_fn loader,
                                        void* ctx, int64_t* out, keel_cancel_state_t* cancel,
                                        int64_t deadline_ns) {
    if (keel_task_is_canceled()) return KEEL_SYNC_WAIT_CANCELED;
    once_map_entry_t* entry = keel_sync_once_map_enter(map, key);
    if (!entry) return KEEL_SYNC_WAIT_CLOSED;
    once_map_load_t load = {.entry = entry, .load = loader, .ctx = ctx};
    keel_wait_status_t status = keel_once_call(&entry->once, once_map_load, &load, cancel, deadline_ns);
    keel_sync_once_map_leave(map, entry, status == KEEL_WAIT_OK, out);
    return status;
}

static bool scope_deadline_expired(int64_t deadline_ns) {
    return deadline_ns > 0 && keel_monotonic_now_ns() >= (uint64_t)deadline_ns;
}

typedef struct {
    sync_source_t drain;
    keel_ws_sched_t* ws;
    keel_local_sched_t* local;
    keel_cancel_state_t* cancel;
    size_t active;
    size_t limit;
    bool detached;
    bool sticky_children;
    bool closing;
    bool canceled_child;
    bool failed_fast;
    bool has_failure;
    int first_error;
    keel_cold_err_t first_failure;
    keel_cold_err_t last_failure;
} task_group_t;

struct keel_vscope {
    task_group_t group;
};

struct keel_vsupervisor {
    task_group_t group;
};

typedef struct {
    task_group_t* group;
    keel_scoped_task_fn fn;
    void* arg;
    keel_cancel_subscription_t task_cancellation;
} group_child_t;

static bool task_group_init(task_group_t* group, keel_ws_sched_t* ws, keel_local_sched_t* local,
                            keel_cancel_state_t* parent, int64_t deadline_ns) {
    if ((!ws && !local) || !source_init(&group->drain)) return false;
    group->ws = ws;
    group->local = local;
    group->cancel = kova_cancel_create_owned(parent, deadline_ns);
    if (group->cancel) return true;
    keel_os_mutex_delete(group->drain.gate);
    return false;
}

static void task_group_deinit(task_group_t* group) {
    keel_os_mutex_delete(group->drain.gate);
    keel_cancel_owner_release(group->cancel->owner);
}

keel_cancel_state_t* keel_cancel_current(void) {
    return keel_task_io_cancel();
}

static void task_group_release(task_group_t* group) {
    sync_source_t* source = &group->drain;
    keel_os_mutex_lock(source->gate);
    --group->active;
    if (!group->active && group->closing) kova_sync_pump_unlock(source, group);
    else keel_os_mutex_unlock(source->gate);
}

static void group_child_exited(void* arg, keel_switch_stage_t stage) {
    if (stage != KEEL_SWITCH_AFTER_RETURN) abort();
    group_child_t* child = arg;
    task_group_t* group = child->group;
    free(child);
    task_group_release(group);
}

static void group_cancel_child(void* arg) { keel_task_cancel_exec(arg); }

static void group_child_run(void* arg) {
    group_child_t* child = arg;
    task_group_t* group = child->group;
    keel_context_frame_t* frame = keel_current_frame();
    frame->cancel_state = group->cancel;
    frame->deadline_ns = group->cancel->deadline_ns > 0 ? (uint64_t)group->cancel->deadline_ns : 0;
    if (group->detached) {
        /* The adopter's scoped allocator and domain may end before this task. */
        frame->mem_mgr = NULL;
        frame->domain = NULL;
    }

    if (group->sticky_children) {
        kova_cancel_attach(&child->task_cancellation, group->cancel, NULL, group_cancel_child,
                      keel_task_current_exec());
    }
    int64_t result = 0;
    int status = child->fn(group->cancel, child->arg, &result);
    if (group->sticky_children) kova_cancel_detach(&child->task_cancellation);
    if (status && !group->detached) {
        keel_os_mutex_lock(group->drain.gate);
        bool fail_fast = status > 0 && !group->first_error;
        if (fail_fast) {
            group->first_error = status;
            group->closing = true;
        }
        if (status < 0) group->canceled_child = true;
        keel_os_mutex_unlock(group->drain.gate);
        if (fail_fast) keel_cancel_trigger(group->cancel);
    }
    frame->cancel_state = NULL;
    frame->deadline_ns = 0;

    /* Install only at the terminal return. The scheduler invokes this
     * once, on its own stack, after this child has left its stack. */
    keel_carrier_set_switch_observer(group_child_exited, child);
}

keel_spawn_err_t keel_sync_task_group_spawn(task_group_t* group, keel_scoped_task_fn fn, void* arg) {
    keel_os_mutex_lock(group->drain.gate);
    if (group->closing || scope_deadline_expired(group->cancel->deadline_ns) ||
        keel_cancel_is_canceled(group->cancel)) {
        keel_os_mutex_unlock(group->drain.gate);
        return KEEL_SPAWN_SHUTTING_DOWN;
    }
    if (group->limit && group->active >= group->limit) {
        keel_os_mutex_unlock(group->drain.gate);
        return KEEL_SPAWN_OVERLOADED;
    }
    ++group->active;
    keel_os_mutex_unlock(group->drain.gate);

    keel_spawn_err_t status = KEEL_SPAWN_OVERLOADED;
    group_child_t* child = fn ? malloc(sizeof(*child)) : NULL;
    if (child) {
        *child = (group_child_t){.group = group, .fn = fn, .arg = arg};
        status = group->ws ? keel_ws_sched_spawn(group->ws, group_child_run, child)
                           : keel_local_sched_spawn(group->local, group_child_run, child);
        if (status == KEEL_SPAWN_OK) return status;
        free(child);
    }
    task_group_release(group);
    return status;
}

static keel_wait_outcome_t task_group_drained(sync_waiter_t* waiter) {
    const task_group_t* group = waiter->owner;
    return !group->active ? KEEL_WAIT_COMPLETED : KEEL_WAIT_PENDING;
}

static void task_group_close(task_group_t* group) {
    keel_os_mutex_lock(group->drain.gate);
    group->closing = true;
    keel_os_mutex_unlock(group->drain.gate);
}

void keel_sync_task_group_wait(task_group_t* group) {
    sync_waiter_t waiter;
    sync_waiter_init(&waiter, &group->drain, group, task_group_drained, NULL, KEEL_WAIT_NO_ARM);
    sync_limits_t limits = {.uninterruptible = true};
    if (sync_wait_blocking(&waiter, limits, sync_register, false) != KEEL_WAIT_OK) abort();
}

static keel_vscope_t* vscope_create(keel_ws_sched_t* ws, keel_local_sched_t* local,
                                   keel_cancel_state_t* parent, int64_t deadline_ns) {
    keel_vscope_t* scope = calloc(1, sizeof(*scope));
    if (!scope) return NULL;
    if (!parent) parent = keel_task_ambient_cancel();
    if (task_group_init(&scope->group, ws, local, parent, deadline_ns)) return scope;
    free(scope);
    return NULL;
}

keel_vscope_t* keel_vscope_create_ws(keel_ws_sched_t* sched, keel_cancel_state_t* parent,
                                    int64_t deadline_ns) {
    return vscope_create(sched, NULL, parent, deadline_ns);
}

keel_vscope_t* keel_vscope_create_local(keel_local_sched_t* sched, keel_cancel_state_t* parent,
                                       int64_t deadline_ns) {
    return vscope_create(NULL, sched, parent, deadline_ns);
}

keel_spawn_err_t keel_vscope_spawn(keel_vscope_t* scope, keel_scoped_task_fn fn, void* arg) {
    if (!scope) return KEEL_SPAWN_SHUTTING_DOWN;
    return keel_sync_task_group_spawn(&scope->group, fn, arg);
}

void keel_vscope_cancel(keel_vscope_t* scope) {
    keel_cancel_trigger(scope->group.cancel);
}

void keel_vthread_scope_record_error(int64_t handle, int64_t error, bool fail_fast) {
    keel_vscope_t* scope = (keel_vscope_t*)(intptr_t)handle;
    task_group_t* group = &scope->group;
    keel_os_mutex_lock(group->drain.gate);
    if (group->last_failure) keel_cold_err_link_cause(group->last_failure, error);
    else group->first_failure = error;
    group->last_failure = error;
    group->has_failure = true;
    bool cancel = fail_fast && !group->failed_fast;
    if (cancel) {
        group->failed_fast = true;
        group->closing = true;
    }
    keel_os_mutex_unlock(group->drain.gate);
    if (cancel) keel_cancel_trigger(group->cancel);
}

int keel_vscope_join(keel_vscope_t* scope) {
    task_group_t* group = &scope->group;
    task_group_close(group);
    int64_t deadline = group->cancel->deadline_ns;
    keel_wait_status_t status = sync_wait(&group->drain, group, task_group_drained, NULL, NULL, deadline);
    if (status == KEEL_SYNC_WAIT_TIMED_OUT || status == KEEL_SYNC_WAIT_CANCELED) {
        keel_cancel_trigger(group->cancel);
        keel_sync_task_group_wait(group);
    } else if (status != KEEL_WAIT_OK) {
        abort();
    }
    if (group->first_error) return group->first_error;
    if (group->has_failure) return 1;
    if (group->canceled_child || keel_cancel_is_canceled(group->cancel)) return -1;
    return 0;
}

int64_t keel_vthread_scope_join_error(int64_t handle) {
    keel_vscope_t* scope = (keel_vscope_t*)(intptr_t)handle;
    int status = keel_vscope_join(scope);
    task_group_t* group = &scope->group;
    keel_os_mutex_lock(group->drain.gate);
    keel_cold_err_t first = group->first_failure;
    keel_cold_err_t last = group->last_failure;
    group->first_failure = group->last_failure = 0;
    keel_os_mutex_unlock(group->drain.gate);
    if (first) {
        return first == last ? first : keel_cold_err_group(first);
    }
    if (status < 0) return keel_cold_err_new("TASK_CANCELED", "task scope canceled", 0);
    if (status != 0) return keel_cold_err_new("TASK_FAILED", "task scope failed", 0);
    return 0;
}

void keel_vscope_destroy(keel_vscope_t* scope) {
    if (!scope) return;
    task_group_t* group = &scope->group;
    task_group_close(group);
    keel_cancel_trigger(group->cancel);
    keel_sync_task_group_wait(group);
    for (keel_cold_err_t error = group->first_failure; error;) {
        keel_cold_err_t next = keel_cold_err_next_cause(error);
        keel_cold_err_free(error);
        error = next;
    }
    task_group_deinit(group);
    free(scope);
}

static void task_scope_guard_cleanup(void* ctx, keel_cleanup_reason_t reason) {
    keel_task_scope_guard_t* guard = ctx;
    keel_vscope_t* scope = guard->scope;
    if (reason != KEEL_CLEANUP_NORMAL) keel_vscope_cancel(scope);
    guard->result = keel_vscope_join(scope);
    task_group_deinit(&scope->group);
    free(scope);
    guard->scope = NULL;
    if (guard->pinned) keel_coro_unpin_freeze();
}

static bool task_scope_guard_enter(keel_task_scope_guard_t* guard, keel_vscope_t* scope) {
    *guard = (keel_task_scope_guard_t){.scope = scope};
    if (!scope) return false;
    scope->group.sticky_children = true;
    /* Children may borrow addresses in the owner's stack until join. */
    guard->pinned = keel_carrier_may_freeze();
    if (guard->pinned) keel_coro_pin_freeze();
    keel_cleanup_push(&guard->cleanup, KEEL_CLEANUP_KIND_TASK_SCOPE, task_scope_guard_cleanup, guard);
    return true;
}

bool keel_task_scope_guard_enter_ws(keel_task_scope_guard_t* guard, keel_ws_sched_t* sched,
                                    int64_t deadline_ns) {
    return task_scope_guard_enter(guard, keel_vscope_create_ws(sched, NULL, deadline_ns));
}

bool keel_task_scope_guard_enter_local(keel_task_scope_guard_t* guard, keel_local_sched_t* sched,
                                       int64_t deadline_ns) {
    return task_scope_guard_enter(guard, keel_vscope_create_local(sched, NULL, deadline_ns));
}

keel_spawn_err_t keel_task_scope_guard_spawn(keel_task_scope_guard_t* guard,
                                             keel_scoped_task_fn fn, void* arg) {
    if (keel_task_is_canceled()) return KEEL_SPAWN_SHUTTING_DOWN;
    return keel_vscope_spawn(guard->scope, fn, arg);
}

int keel_task_scope_guard_leave(keel_task_scope_guard_t* guard, keel_cleanup_reason_t reason) {
    keel_cleanup_pop(&guard->cleanup);
    if (guard->scope) task_scope_guard_cleanup(guard, reason);
    return guard->result;
}

keel_vsupervisor_t* keel_sync_vsupervisor_create(keel_ws_sched_t* ws, keel_local_sched_t* local,
                                             size_t max_detached) {
    keel_vsupervisor_t* supervisor = calloc(1, sizeof(*supervisor));
    if (!supervisor) return NULL;
    if (!task_group_init(&supervisor->group, ws, local, NULL, 0)) {
        free(supervisor);
        return NULL;
    }
    supervisor->group.detached = true;
    supervisor->group.limit = max_detached;
    return supervisor;
}

void keel_sync_task_group_stop(task_group_t* group) {
    task_group_close(group);
    keel_cancel_trigger(group->cancel);
}

void keel_sync_task_group_destroy(task_group_t* group) {
    task_group_deinit(group);
    free(group);
}

void keel_supervisor_init(keel_supervisor_t* sup, size_t max_detached) {
    memset(sup, 0, sizeof(*sup));
    sup->max_detached = max_detached;
    keel_task_mgr_init(&sup->mgr, KEEL_CONC_ISOLATED, max_detached);
    keel_cancel_init(&sup->shutdown_cancel, NULL, 0);
}

keel_spawn_err_t keel_supervisor_spawn_detached(keel_supervisor_t* sup, keel_coro_fn_t fn, void* arg) {
    if (sup->stopping) return KEEL_SPAWN_SHUTTING_DOWN;
    if (sup->spawned_detached >= sup->max_detached) return KEEL_SPAWN_OVERLOADED;
    keel_spawn_err_t rc = keel_task_mgr_spawn(&sup->mgr, fn, arg);
    if (rc == KEEL_SPAWN_OK) sup->spawned_detached++;
    return rc;
}

void keel_supervisor_shutdown_and_drain(keel_supervisor_t* sup, keel_chunk_pool_t* pool, void* stuck_chunk) {
    sup->stopping = true;
    keel_cancel_trigger(&sup->shutdown_cancel);
    keel_task_mgr_run_all(&sup->mgr);
    keel_task_mgr_shutdown(&sup->mgr);
    if (pool && stuck_chunk) {
        keel_chunk_pool_freeze_64k(pool, stuck_chunk);
        sup->frozen_chunk_alerts++;
    }
}
