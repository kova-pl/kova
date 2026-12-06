#include "keel/runtime/rt_conc.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_keel_abi.h"
#include "keel/runtime/rt_types.h"

#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#include <malloc.h>
#endif

void keel_wait_queue_init(keel_wait_queue_t* q) { memset(q, 0, sizeof(*q)); }

void keel_wait_queue_push(keel_wait_queue_t* q, keel_wait_node_t* node) {
    node->next = NULL;
    node->woken = false;
    if (!q->tail) {
        q->head = q->tail = node;
    } else {
        q->tail->next = node;
        q->tail = node;
    }
    q->count++;
}

bool keel_wait_queue_remove(keel_wait_queue_t* q, keel_wait_node_t* node) {
    keel_wait_node_t* prev = NULL;
    keel_wait_node_t* cur = q->head;
    while (cur) {
        if (cur == node) {
            if (prev) prev->next = cur->next;
            else q->head = cur->next;
            if (q->tail == cur) q->tail = prev;
            cur->next = NULL;
            q->count--;
            return true;
        }
        prev = cur;
        cur = cur->next;
    }
    return false;
}

bool keel_wait_queue_wake_one(keel_wait_queue_t* q) {
    if (!q->head) return false;
    keel_wait_node_t* n = q->head;
    q->head = n->next;
    if (!q->head) q->tail = NULL;
    n->next = NULL;
    q->count--;
    n->woken = true;
    if (n->waker.wake_fn) n->waker.wake_fn(n->waker.carrier_ctx);
    return true;
}

size_t keel_wait_queue_wake_all(keel_wait_queue_t* q) {
    size_t woken = 0;
    while (keel_wait_queue_wake_one(q)) woken++;
    return woken;
}

/* Only live subscriptions enter the registry. A child with no waiters
 * needs no registration or destructor, and a parent never retains a child
 * stack address after its last subscription is removed. */
struct keel_cancel_subscription {
    keel_cancel_subscription_t* prev;
    keel_cancel_subscription_t* next;
    keel_cancel_state_t* state;
    keel_exec_rec_t* task;
    keel_cancel_notify_fn notify;
    void* arg;
    bool linked;
    bool firing;
};

static keel_os_mutex_t cancel_gate;
static keel_os_cond_t cancel_drained;
static keel_cancel_subscription_t* subscriptions;

typedef struct {
    keel_os_mutex_t gate;
    keel_carrier_wait_queue_t queue;
    struct flight_entry* flights;
} sync_source_t;

/* Legacy stack-allocated primitives retain their ABI and need no destructor.
 * Their predicates and intrusive waiters share a lock selected by address. */
#define SYNC_SHARDS 64
static sync_source_t shards[SYNC_SHARDS];

static bool source_init(sync_source_t* source) {
    keel_carrier_wait_queue_init(&source->queue);
    source->flights = NULL;
    return keel_os_mutex_init(&source->gate);
}

static void sync_init(void) {
    if (!keel_os_mutex_init(&cancel_gate) || !keel_os_cond_init(&cancel_drained)) abort();
    for (size_t i = 0; i < SYNC_SHARDS; ++i) {
        if (!source_init(&shards[i])) abort();
    }
}

#if defined(_WIN32)
static BOOL CALLBACK sync_init_win(PINIT_ONCE once, PVOID arg, PVOID* context) {
    (void)once;
    (void)arg;
    (void)context;
    sync_init();
    return TRUE;
}

static void sync_ensure_init(void) {
    static INIT_ONCE once = INIT_ONCE_STATIC_INIT;
    if (!InitOnceExecuteOnce(&once, sync_init_win, NULL, NULL)) abort();
}
#else
static void sync_ensure_init(void) {
    static pthread_once_t once = PTHREAD_ONCE_INIT;
    if (pthread_once(&once, sync_init)) abort();
}
#endif

static bool cancel_is_set_locked(const keel_cancel_state_t* cs) {
    for (; cs; cs = cs->shielded ? NULL : cs->parent) {
        if (cs->canceled) return true;
    }
    return false;
}

static void cancel_unlink_locked(keel_cancel_subscription_t* sub) {
    if (sub->prev) sub->prev->next = sub->next;
    else subscriptions = sub->next;
    if (sub->next) sub->next->prev = sub->prev;
    sub->linked = false;
}

static bool cancel_attach(keel_cancel_subscription_t* sub, keel_cancel_state_t* state,
                          keel_exec_rec_t* task, keel_cancel_notify_fn notify, void* arg) {
    *sub = (keel_cancel_subscription_t){.state = state, .task = task, .notify = notify, .arg = arg};
    if (!state) return false;
    sync_ensure_init();
    keel_os_mutex_lock(&cancel_gate);
    bool canceled = cancel_is_set_locked(state) || keel_task_exec_canceled(task);
    if (!canceled) {
        sub->next = subscriptions;
        if (subscriptions) subscriptions->prev = sub;
        subscriptions = sub;
        sub->linked = true;
    }
    keel_os_mutex_unlock(&cancel_gate);
    if (canceled) notify(arg);
    return !canceled;
}

static void cancel_detach(keel_cancel_subscription_t* sub) {
    keel_os_mutex_lock(&cancel_gate);
    if (sub->linked) cancel_unlink_locked(sub);
    while (sub->firing) keel_os_cond_wait(&cancel_drained, &cancel_gate, 0);
    keel_os_mutex_unlock(&cancel_gate);
}

void keel_cancel_init(keel_cancel_state_t* cs, keel_cancel_state_t* parent, int64_t deadline_ns) {
    memset(cs, 0, sizeof(*cs));
    cs->parent = parent;
    cs->deadline_ns = deadline_ns;
    /* Parent links and deadlines are immutable once published. */
    if (parent && parent->deadline_ns > 0 &&
        (deadline_ns <= 0 || parent->deadline_ns < deadline_ns)) {
        cs->deadline_ns = parent->deadline_ns;
    }
}

void keel_cancel_init_shielded(keel_cancel_state_t* cs, int64_t own_deadline_ns) {
    keel_cancel_init(cs, NULL, own_deadline_ns);
    cs->shielded = true;
}

static void cancel_trigger(keel_cancel_state_t* cs, keel_exec_rec_t* task) {
    if (!cs) return;
    sync_ensure_init();
    keel_os_mutex_lock(&cancel_gate);
    bool first = !cs->canceled;
    if (!first && !task) {
        keel_os_mutex_unlock(&cancel_gate);
        return;
    }
    keel_wait_queue_t legacy_waiters = {0};
    if (first) {
        cs->canceled = true;
        legacy_waiters = cs->waiters;
        keel_wait_queue_init(&cs->waiters);
    }
    keel_cancel_subscription_t* pending = NULL;
    for (keel_cancel_subscription_t* sub = subscriptions; sub;) {
        keel_cancel_subscription_t* next = sub->next;
        if ((task && sub->task == task) || (first && cancel_is_set_locked(sub->state))) {
            cancel_unlink_locked(sub);
            sub->firing = true;
            sub->next = pending;
            pending = sub;
        }
        sub = next;
    }
    keel_os_mutex_unlock(&cancel_gate);

    while (pending) {
        keel_cancel_subscription_t* sub = pending;
        pending = sub->next;
        sub->notify(sub->arg);
        keel_os_mutex_lock(&cancel_gate);
        sub->firing = false;
        keel_os_cond_broadcast(&cancel_drained);
        keel_os_mutex_unlock(&cancel_gate);
    }
    keel_wait_queue_wake_all(&legacy_waiters);
}

void keel_cancel_trigger(keel_cancel_state_t* cs) { cancel_trigger(cs, NULL); }

void keel_cancel_notify_task(keel_exec_rec_t* task, keel_cancel_state_t* task_state) {
    /* The carrier publishes sticky cancellation before we scan. Concurrent
     * attaches either join this scan or observe cancellation themselves. */
    cancel_trigger(task_state, task);
}

bool keel_cancel_is_canceled(const keel_cancel_state_t* cs) {
    if (!cs) return false;
    sync_ensure_init();
    keel_os_mutex_lock(&cancel_gate);
    bool canceled = cancel_is_set_locked(cs);
    keel_os_mutex_unlock(&cancel_gate);
    return canceled;
}

keel_cancel_subscription_t* keel_cancel_subscribe(keel_cancel_state_t* cs,
                                                  keel_cancel_notify_fn notify, void* arg) {
    if (!cs || !notify) return NULL;
    keel_cancel_subscription_t* sub = malloc(sizeof(*sub));
    if (!sub) abort();
    keel_exec_rec_t* task = cs->shielded ? NULL : keel_task_interruptible_exec();
    if (task) keel_exec_retain(task);
    if (cancel_attach(sub, cs, task, notify, arg)) return sub;
    if (task) keel_exec_release(task);
    free(sub);
    return NULL;
}

void keel_cancel_unsubscribe(keel_cancel_subscription_t* sub) {
    if (!sub) return;
    cancel_detach(sub);
    if (sub->task) keel_exec_release(sub->task);
    free(sub);
}

_Static_assert((int)KEEL_WAIT_OK == (int)KEEL_WAIT_COMPLETED, "wait status mismatch");
_Static_assert((int)KEEL_SYNC_WAIT_CANCELED == (int)KEEL_WAIT_CANCELED, "wait status mismatch");
_Static_assert((int)KEEL_SYNC_WAIT_TIMED_OUT == (int)KEEL_WAIT_TIMED_OUT, "wait status mismatch");
_Static_assert((int)KEEL_SYNC_WAIT_CLOSED == (int)KEEL_WAIT_CLOSED, "wait status mismatch");

static sync_source_t* source_for(const void* resource) {
    sync_ensure_init();
    uintptr_t addr = (uintptr_t)resource;
    return &shards[((addr >> 3) ^ (addr >> 10)) % SYNC_SHARDS];
}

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

typedef struct {
    bool send;
    bool reserve;
    int64_t value;
    int64_t* out;
    uint64_t wait_order;
    /* On a fixed-VA stack a foreign waker must not write through a pointer
     * that lives in the frozen slice. The value lands here and the resumed
     * task copies it out. */
    int64_t out_value;
    int64_t* deferred_out;
} channel_transfer_t;

typedef struct sync_waiter sync_waiter_t;
/* Test readiness and commit under the resource lock and the operation gate.
 * A false return must leave the predicate and caller outputs untouched. */
typedef bool (*sync_apply_fn)(sync_waiter_t*, keel_wait_outcome_t*);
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
};

static void sync_cancel(void* arg) {
    sync_cancellation_t* cancel = arg;
    keel_wait_op_try_complete(cancel->request->op, KEEL_WAIT_CANCELED, cancel->arm, 0);
}

static void sync_subscribe(sync_cancellation_t* reg, sync_request_t* request,
                           size_t arm, keel_cancel_state_t* cancel) {
    reg->request = request;
    reg->arm = arm;
    cancel_attach(&reg->subscription, cancel, NULL, sync_cancel, reg);
}

static void sync_unsubscribe(sync_cancellation_t* reg) {
    if (reg->subscription.state) cancel_detach(&reg->subscription);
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

static bool sync_has_cancel(const sync_limits_t* limits) {
    return limits && (limits->cancel || limits->count);
}

static keel_wait_outcome_t sync_interrupted_locked(const sync_limits_t* limits, size_t* arm) {
    if (!limits) return KEEL_WAIT_PENDING;
    if (keel_task_exec_canceled(limits->task) || cancel_is_set_locked(limits->cancel)) {
        *arm = limits->cancel_arm;
        return KEEL_WAIT_CANCELED;
    }
    for (size_t i = 0; i < limits->count; ++i) {
        const keel_select_arm_t* candidate = &limits->arms[i];
        if (candidate->kind == KEEL_SELECT_CANCEL && cancel_is_set_locked(candidate->as.cancel)) {
            *arm = i;
            return KEEL_WAIT_CANCELED;
        }
    }
    if (limits->deadline && keel_monotonic_now_ns() >= limits->deadline) {
        *arm = limits->deadline_arm;
        return KEEL_WAIT_TIMED_OUT;
    }
    return KEEL_WAIT_PENDING;
}

static keel_wait_outcome_t sync_interrupted(const sync_limits_t* limits, size_t* arm) {
    bool check_cancel = sync_has_cancel(limits);
    if (check_cancel) {
        sync_ensure_init();
        keel_os_mutex_lock(&cancel_gate);
    }
    keel_wait_outcome_t outcome = sync_interrupted_locked(limits, arm);
    if (check_cancel) keel_os_mutex_unlock(&cancel_gate);
    return outcome;
}

/* Called with the source lock held. The interruption check is the commit
 * decision, serialized with other changes to the resource or wait outcome. */
static keel_wait_outcome_t sync_try_commit(sync_waiter_t* waiter,
                                           const sync_limits_t* limits, size_t* arm) {
    keel_wait_outcome_t outcome = sync_interrupted(limits, arm);
    if (outcome != KEEL_WAIT_PENDING) return outcome;
    outcome = KEEL_WAIT_COMPLETED;
    if (!waiter->apply(waiter, &outcome)) return KEEL_WAIT_PENDING;
    *arm = waiter->arm;
    return outcome;
}

static keel_wait_outcome_t sync_try_apply(sync_waiter_t* waiter, size_t* arm) {
    keel_wait_outcome_t outcome = KEEL_WAIT_COMPLETED;
    if (!waiter->apply(waiter, &outcome)) return KEEL_WAIT_PENDING;
    *arm = waiter->arm;
    return outcome;
}

static void sync_notify(keel_carrier_waker_t notification) {
    keel_waker_wake(notification);
    keel_waker_release(notification);
}

static void sync_waiter_init(sync_waiter_t* w, sync_request_t* request, size_t arm,
                             sync_source_t* source, const void* owner,
                             sync_apply_fn apply, void* data) {
    *w = (sync_waiter_t){
        .source = source, .owner = owner, .apply = apply, .data = data, .arm = arm,
    };
    w->embedded = (keel_carrier_wait_node_t){
        .op = request->op, .arm_index = arm, .owner_ctx = w, .done = 0,
    };
    w->node = &w->embedded;
}

static void sync_waiter_bind_node(sync_waiter_t* w, keel_wait_op_t* op) {
    atomic_store_explicit(&w->node->done, 0, memory_order_relaxed);
    w->node->op = op;
    w->node->arm_index = w->arm;
    w->node->owner_ctx = w;
}

static keel_carrier_waker_t sync_claim_ready(sync_waiter_t* waiter, bool* retired) {
    keel_wait_op_t* op = waiter->node->op;
    keel_carrier_waker_t notification = {0};
    static const sync_limits_t no_limits;
    sync_request_t* request = op->user;
    const sync_limits_t* limits = request ? &request->limits : &no_limits;
    size_t arm = KEEL_WAIT_NO_ARM;
    keel_wait_outcome_t outcome = sync_interrupted(limits, &arm);
    keel_wait_gate_lock(&op->gate);
    if (op->outcome == KEEL_WAIT_PENDING) {
        if (outcome == KEEL_WAIT_PENDING) outcome = sync_try_apply(waiter, &arm);
        if (outcome != KEEL_WAIT_PENDING) {
            notification = keel_wait_op_claim_locked(op, outcome, arm, 0);
        }
    }
    *retired = op->outcome != KEEL_WAIT_PENDING;
    keel_wait_gate_unlock(&op->gate);
    return notification;
}

/* Called under the source gate. done publishes the last access to the node and
 * its owner, which may be released by the blocked caller as soon as it sees it. */
static void sync_retire(sync_waiter_t* waiter) {
    keel_carrier_wait_node_t* node = waiter->node;
    if (node->queue) keel_carrier_wait_queue_remove(node->queue, node);
    if (waiter->parked_counter) {
        atomic_fetch_sub_explicit(waiter->parked_counter, 1, memory_order_release);
        waiter->parked_counter = NULL;
    }
    if (waiter->retire) waiter->retire(waiter);
    atomic_store_explicit(&node->done, 1, memory_order_release);
}

/* Drop the source lock before delivering retained notifications. */
static void sync_pump_unlock(sync_source_t* source, const void* owner) {
    for (;;) {
        keel_carrier_waker_t notifications[16];
        size_t count = 0;
        for (keel_carrier_wait_node_t* node = source->queue.head;
             node && count < sizeof(notifications) / sizeof(notifications[0]);) {
            keel_carrier_wait_node_t* next = node->next;
            sync_waiter_t* waiter = node->owner_ctx;
            if (waiter->owner == owner) {
                bool retired;
                keel_carrier_waker_t notification = sync_claim_ready(waiter, &retired);
                if (retired) sync_retire(waiter);
                if (notification.target) notifications[count++] = notification;
            }
            node = next;
        }
        keel_os_mutex_unlock(&source->gate);
        for (size_t i = 0; i < count; ++i) sync_notify(notifications[i]);
        if (count < sizeof(notifications) / sizeof(notifications[0])) return;
        keel_os_mutex_lock(&source->gate);
    }
}

static void sync_register(sync_waiter_t* waiter) {
    sync_source_t* source = waiter->source;
    keel_os_mutex_lock(&source->gate);
    keel_carrier_wait_queue_push(&source->queue, waiter->node);
    sync_pump_unlock(source, waiter->owner);
}

/* The predicate is rechecked under the same lock that publishes the node. */
static keel_carrier_waker_t sync_register_ready_locked(sync_waiter_t* waiter,
                                                        keel_carrier_wait_queue_t* queue) {
    bool retired;
    keel_carrier_waker_t notification = sync_claim_ready(waiter, &retired);
    if (retired) sync_retire(waiter);
    else keel_carrier_wait_queue_push(queue, waiter->node);
    return notification;
}

static void sync_unregister(sync_waiter_t* waiter) {
    if (atomic_load_explicit(&waiter->node->done, memory_order_acquire)) return;
    sync_source_t* source = waiter->source;
    keel_os_mutex_lock(&source->gate);
    if (!atomic_load_explicit(&waiter->node->done, memory_order_relaxed)) sync_retire(waiter);
    keel_os_mutex_unlock(&source->gate);
}

typedef struct {
    sync_waiter_t waiter;
    sync_request_t request;
    channel_transfer_t transfer;
    bool has_transfer;
} sync_frame_t;

/* Only these resource predicates carry a wait edge. Determine the kind here
 * so immediate lock and channel operations need no observation argument. */
static bool comutex_apply(sync_waiter_t* waiter, keel_wait_outcome_t* outcome);
static bool rw_apply(sync_waiter_t* waiter, keel_wait_outcome_t* outcome);
static bool channel_apply(sync_waiter_t* waiter, keel_wait_outcome_t* outcome);

/* Channel waits extend the scheduler snapshot wait kinds with wire value 6. */
enum { KEEL_OBS_WAIT_CHANNEL = 6 };

bool keel_sched_obs_begin_resource_wait(uint16_t wait_kind, const void* resource);
void keel_sched_obs_end_resource_wait(void);

static keel_wait_outcome_t sync_park(sync_waiter_t* waiter, const sync_request_t* request) {
    /* A retired waiter has published a terminal outcome with its done store.
     * Registration can complete the operation without ever needing to park. */
    if (atomic_load_explicit(&waiter->node->done, memory_order_acquire)) return request->op->outcome;
    uint16_t wait_kind = 0;
    if (waiter->apply == comutex_apply || waiter->apply == rw_apply) wait_kind = KEEL_OBS_WAIT_LOCK;
    else if (waiter->apply == channel_apply) wait_kind = KEEL_OBS_WAIT_CHANNEL;
    bool observed = wait_kind && keel_sched_obs_begin_resource_wait(wait_kind, waiter->owner);
    keel_wait_outcome_t outcome = request->limits.uninterruptible
        ? keel_wait_op_park_uninterruptible(request->op)
        : keel_wait_op_park(request->op, request->limits.deadline);
    /* A wake can complete the operation before the carrier switches out.
     * In that case the scheduler's READY callback never runs. */
    if (observed) keel_sched_obs_end_resource_wait();
    return outcome;
}

static keel_wait_status_t sync_wait_blocking(sync_waiter_t* waiter, sync_limits_t limits,
                                             void (*register_waiter)(sync_waiter_t*),
                                             bool data_on_stack,
                                             const channel_transfer_t* transfer) {
    bool may_freeze = keel_carrier_may_freeze();
    bool pin = may_freeze && (data_on_stack || limits.cancel || limits.count);
    bool heap = may_freeze && !pin;
    if (pin) keel_coro_pin_freeze();

    keel_wait_status_t result;
    if (!heap) {
        keel_wait_op_t op;
        sync_request_t request = {.op = &op, .limits = limits};
        if (!keel_wait_op_init(request.op)) {
            if (pin) keel_coro_unpin_freeze();
            return KEEL_SYNC_WAIT_CLOSED;
        }
        request.op->user = &request;
        sync_waiter_bind_node(waiter, request.op);
        sync_cancellation_t registration;
        sync_subscribe(&registration, &request, KEEL_WAIT_NO_ARM, limits.cancel);
        register_waiter(waiter);
        keel_wait_outcome_t outcome = sync_park(waiter, &request);
        sync_unregister(waiter);
        sync_unsubscribe(&registration);
        keel_wait_op_destroy(request.op);
        result = (keel_wait_status_t)outcome;
    } else {
        sync_frame_t* frame = calloc(1, sizeof(*frame));
        if (!frame) {
            if (pin) keel_coro_unpin_freeze();
            return KEEL_SYNC_WAIT_CLOSED;
        }
        frame->waiter = *waiter;
        frame->waiter.node = &frame->waiter.embedded;
        frame->waiter.embedded.prev = NULL;
        frame->waiter.embedded.next = NULL;
        frame->waiter.embedded.queue = NULL;
        frame->request.limits = limits;
        if (transfer) {
            frame->transfer = *transfer;
            if (frame->transfer.out) {
                frame->transfer.deferred_out = frame->transfer.out;
                frame->transfer.out = &frame->transfer.out_value;
            }
            frame->has_transfer = true;
            frame->waiter.data = &frame->transfer;
        }
        bool inline_op = false;
        frame->request.op = keel_carrier_acquire_wait_op(&inline_op);
        if (!frame->request.op) {
            free(frame);
            if (pin) keel_coro_unpin_freeze();
            return KEEL_SYNC_WAIT_CLOSED;
        }
        frame->request.op->user = &frame->request;
        sync_waiter_bind_node(&frame->waiter, frame->request.op);
        sync_cancellation_t registration;
        sync_subscribe(&registration, &frame->request, KEEL_WAIT_NO_ARM, limits.cancel);
        register_waiter(&frame->waiter);
        keel_wait_outcome_t outcome = sync_park(&frame->waiter, &frame->request);
        sync_unregister(&frame->waiter);
        sync_unsubscribe(&registration);
        if (outcome == KEEL_WAIT_COMPLETED && frame->has_transfer &&
            frame->transfer.deferred_out) {
            *frame->transfer.deferred_out = frame->transfer.out_value;
        }
        keel_carrier_release_wait_op(frame->request.op, inline_op);
        free(frame);
        result = (keel_wait_status_t)outcome;
    }
    if (pin) keel_coro_unpin_freeze();
    return result;
}

static keel_wait_status_t sync_wait(sync_source_t* source, const void* owner,
                                    sync_apply_fn apply, void* data,
                                    keel_cancel_state_t* cancel, int64_t deadline) {
    if (keel_task_is_canceled()) return KEEL_SYNC_WAIT_CANCELED;
    sync_waiter_t waiter = {
        .source = source, .owner = owner, .apply = apply, .data = data,
        .arm = KEEL_WAIT_NO_ARM,
    };
    waiter.node = &waiter.embedded;
    return sync_wait_blocking(&waiter, sync_limits(cancel, deadline), sync_register,
                              data != NULL, NULL);
}

static keel_wait_status_t sync_wait_fast(sync_source_t* source, const void* owner,
                                         sync_apply_fn apply, keel_cancel_state_t* cancel,
                                         int64_t deadline) {
    if (keel_task_is_canceled()) return KEEL_SYNC_WAIT_CANCELED;
    sync_waiter_t waiter = {
        .source = source, .owner = owner, .apply = apply, .arm = KEEL_WAIT_NO_ARM,
    };
    waiter.node = &waiter.embedded;
    sync_limits_t limits = sync_limits(cancel, deadline);
    size_t arm;
    keel_os_mutex_lock(&source->gate);
    keel_wait_outcome_t outcome = sync_try_commit(&waiter, &limits, &arm);
    keel_os_mutex_unlock(&source->gate);
    return outcome != KEEL_WAIT_PENDING ? (keel_wait_status_t)outcome
         : sync_wait_blocking(&waiter, limits, sync_register, false, NULL);
}

/* Bounded channels use Vyukov's lock-free MPMC ring. Each slot publishes its
 * sequence number with release ordering; producers and consumers claim a
 * position with a CAS and then rendezvous with the slot sequence.
 *
 * The physical ring is rounded up to a power of two so positions wrap without
 * the discontinuity of a non-power-of-two modulo. The caller's exact capacity
 * is still enforced by an occupancy check, so backpressure matches the
 * previous locked implementation at every capacity, not just powers of two.
 *
 * The low bit of enqueue_pos is a terminal-closed flag. close() flips it with
 * a CAS, and producer admission is the CAS that advances the remaining bits.
 * Admission and closure therefore commute linearly: a producer is either
 * rejected or admitted before the frozen head, and a receiver can tell that
 * an unpublished position below the frozen head was admitted and must finish
 * publishing before CLOSED is final.
 *
 * Sequences are doubled: slot i starts at 2*i, a producer publishes 2*pos+1,
 * and a consumer releases 2*(pos+ring_size). Plain Vyukov numbering lets the
 * published marker of position p collide with the free marker of p+1 when the
 * capacity is one, which would let a second producer overwrite a live item. */
typedef struct {
    _Alignas(64) atomic_size_t seq;
    int64_t value;
} keel_mpmc_slot_t;

struct keel_mpmc_chan {
    sync_source_t source;
    keel_carrier_wait_queue_t recv_queue;
    keel_carrier_wait_queue_t send_queue;
    uint64_t wait_order;
    size_t capacity;
    /* Permit-capable channels serialize admission and publication with source.gate.
     * A permit holds capacity without occupying a FIFO position. */
    bool permits;
    size_t reserved;
    /* A rendezvous reservation claims the reserving selection's receive
     * opportunity. Every arm of one select shares its wait op, so excluding
     * that op keeps an ordinary sender from consuming a different arm. */
    keel_wait_op_t* reserved_receiver_op;
    size_t ring_size;
    size_t mask;
    /* (position << 1) | closed */
    _Alignas(64) atomic_size_t enqueue_pos;
    _Alignas(64) atomic_size_t dequeue_pos;
    _Alignas(64) atomic_bool closed;
    /* Hint: parked waiters publish their presence before re-checking the ring
     * so a producer or consumer can close the lost-wakeup window. */
    _Alignas(64) atomic_size_t recv_waiters;
    _Alignas(64) atomic_size_t send_waiters;
    _Alignas(64) keel_mpmc_slot_t buffer[];
};

static void* chan_alloc(size_t size) {
#if defined(_WIN32)
    return _aligned_malloc(size, 64);
#else
    size_t rounded = (size + 63) & ~(size_t)63;
    if (rounded < size) return NULL;
    return aligned_alloc(64, rounded);
#endif
}

static void chan_free(void* ptr) {
#if defined(_WIN32)
    _aligned_free(ptr);
#else
    free(ptr);
#endif
}

static size_t chan_ring_size(size_t capacity) {
    if (!capacity) return 0;
    if (capacity > (SIZE_MAX >> 1)) return 0;
    size_t size = 1;
    while (size < capacity) size <<= 1;
    return size;
}

static bool chan_publish(keel_mpmc_chan_t* ch, int64_t value, bool permitted) {
    size_t cur = atomic_load_explicit(&ch->enqueue_pos, memory_order_acquire);
    for (;;) {
        if ((cur & 1u) && !permitted) return false;
        size_t pos = cur >> 1;
        size_t dequeue = atomic_load_explicit(&ch->dequeue_pos, memory_order_acquire);
        if (pos - dequeue >= (ch->capacity ? ch->capacity : 1)) return false;
        keel_mpmc_slot_t* slot = &ch->buffer[pos & ch->mask];
        size_t seq = atomic_load_explicit(&slot->seq, memory_order_seq_cst);
        intptr_t diff = (intptr_t)(seq - 2 * pos);
        if (diff == 0) {
            if (atomic_compare_exchange_weak_explicit(&ch->enqueue_pos, &cur, cur + 2,
                                                      memory_order_acq_rel, memory_order_acquire)) {
                slot->value = value;
                atomic_store_explicit(&slot->seq, 2 * pos + 1, memory_order_seq_cst);
                return true;
            }
        } else if (diff < 0) {
            return false;
        } else {
            cur = atomic_load_explicit(&ch->enqueue_pos, memory_order_acquire);
        }
    }
}

static bool chan_push(keel_mpmc_chan_t* ch, int64_t value) {
    return chan_publish(ch, value, false);
}

static size_t chan_count(const keel_mpmc_chan_t* ch) {
    return (atomic_load_explicit(&ch->enqueue_pos, memory_order_relaxed) >> 1) -
           atomic_load_explicit(&ch->dequeue_pos, memory_order_relaxed);
}

static bool chan_pop(keel_mpmc_chan_t* ch, int64_t* out, size_t* empty_pos) {
    size_t pos = atomic_load_explicit(&ch->dequeue_pos, memory_order_seq_cst);
    for (;;) {
        keel_mpmc_slot_t* slot = &ch->buffer[pos & ch->mask];
        size_t seq = atomic_load_explicit(&slot->seq, memory_order_seq_cst);
        intptr_t diff = (intptr_t)(seq - (2 * pos + 1));
        if (diff == 0) {
            if (atomic_compare_exchange_weak_explicit(&ch->dequeue_pos, &pos, pos + 1,
                                                      memory_order_seq_cst,
                                                      memory_order_relaxed)) {
                if (out) *out = slot->value;
                atomic_store_explicit(&slot->seq, 2 * (pos + ch->ring_size), memory_order_seq_cst);
                return true;
            }
        } else if (diff < 0) {
            if (empty_pos) *empty_pos = pos;
            return false;
        } else {
            pos = atomic_load_explicit(&ch->dequeue_pos, memory_order_seq_cst);
        }
    }
}

static bool chan_is_closed(const keel_mpmc_chan_t* ch) {
    if (!ch->capacity) return atomic_load_explicit(&ch->closed, memory_order_acquire);
    return (atomic_load_explicit(&ch->enqueue_pos, memory_order_acquire) & 1u) != 0;
}

static bool channel_rendezvous_locked(sync_waiter_t* waiter, const sync_limits_t* limits,
                                      keel_carrier_waker_t wakes[2]);

static const sync_limits_t* channel_waiter_limits(sync_waiter_t* waiter) {
    sync_request_t* request = waiter->node->op->user;
    return request ? &request->limits : NULL;
}

/* Merge the two FIFO heads in registration order so a select with arms in
 * both queues sees the same order on close. An unsuccessful head probe blocks
 * that direction until an opposite transfer changes the ring predicate. A
 * concurrent ring transfer that changes it will notify through the same gate. */
static void chan_pump_unlock(keel_mpmc_chan_t* ch) {
    for (;;) {
        keel_carrier_waker_t notifications[16];
        size_t count = 0;
        unsigned blocked = 0;
        while (count + 1 < sizeof(notifications) / sizeof(notifications[0])) {
            sync_waiter_t* recv = !(blocked & 1) && ch->recv_queue.head
                ? ch->recv_queue.head->owner_ctx : NULL;
            sync_waiter_t* send = !(blocked & 2) && ch->send_queue.head
                ? ch->send_queue.head->owner_ctx : NULL;
            if (!recv && !send) break;
            bool receive = !send || (recv &&
                ((channel_transfer_t*)send->data)->wait_order -
                ((channel_transfer_t*)recv->data)->wait_order <= UINT64_MAX / 2);
            sync_waiter_t* waiter = receive ? recv : send;
            keel_carrier_waker_t wakes[2];
            if (!receive && ch->permits && !ch->capacity &&
                channel_rendezvous_locked(waiter, channel_waiter_limits(waiter), wakes)) {
                sync_retire(waiter);
                if (wakes[0].target) notifications[count++] = wakes[0];
                if (wakes[1].target) notifications[count++] = wakes[1];
                blocked = 0;
                continue;
            }
            bool retired;
            keel_carrier_waker_t notification = sync_claim_ready(waiter, &retired);
            if (retired) sync_retire(waiter);
            else blocked |= receive ? 1u : 2u;
            if (notification.target) {
                notifications[count++] = notification;
                blocked &= receive ? 1u : 2u;
            }
        }
        keel_os_mutex_unlock(&ch->source.gate);
        for (size_t i = 0; i < count; ++i) sync_notify(notifications[i]);
        if (count + 1 < sizeof(notifications) / sizeof(notifications[0])) return;
        keel_os_mutex_lock(&ch->source.gate);
    }
}

/* C11 seq_cst on the slot publication and this waiter-hint load forms a
 * Dekker pair: a waiter publishes its hint before re-probing the slot, so
 * either the probe sees the value or this load sees the waiter and wakes it.
 * ARM64 uses stlr/ldar without a separate dmb ish; x86-64 keeps TSO ordering. */
static void chan_notify_opposite(keel_mpmc_chan_t* ch, bool sent) {
    atomic_size_t* counter = sent ? &ch->recv_waiters : &ch->send_waiters;
    if (!atomic_load_explicit(counter, memory_order_seq_cst)) return;
    keel_os_mutex_lock(&ch->source.gate);
    chan_pump_unlock(ch);
}

static bool channel_apply(sync_waiter_t* waiter, keel_wait_outcome_t* outcome) {
    keel_mpmc_chan_t* ch = (keel_mpmc_chan_t*)waiter->owner;
    channel_transfer_t* transfer = waiter->data;
    if (ch->permits) {
        if (transfer->send && !chan_is_closed(ch)) {
            size_t used = chan_count(ch) + ch->reserved;
            if (transfer->reserve) {
                size_t limit = ch->capacity;
                /* A parked receiver gives a rendezvous channel one opportunity
                 * to reserve. If it cancels, the committed value remains queued. */
                if (!limit && ch->recv_queue.head) limit = 1;
                if (used >= limit) return false;
                if (!ch->capacity) {
                    sync_waiter_t* receiver = ch->recv_queue.head
                        ? ch->recv_queue.head->owner_ctx : NULL;
                    ch->reserved_receiver_op = receiver ? receiver->node->op : NULL;
                }
                ++ch->reserved;
                return true;
            }
            if (used >= ch->capacity) return false;
            return chan_push(ch, transfer->value);
        }
        if (!transfer->send) {
            if (chan_pop(ch, transfer->out, NULL)) return true;
            if (!chan_is_closed(ch) || ch->reserved) return false;
        }
    } else if (ch->capacity) {
        if (transfer->send) {
            if (chan_push(ch, transfer->value)) return true;
            if (!chan_is_closed(ch)) return false;
        } else {
            size_t probe = 0;
            if (chan_pop(ch, transfer->out, &probe)) return true;
            size_t head = atomic_load_explicit(&ch->enqueue_pos, memory_order_acquire);
            if (!(head & 1u)) return false;
            /* Positions below the frozen head were admitted before close.
             * If one is still unpublished, its producer must finish before a
             * draining receiver can observe terminal closure. */
            if (probe < (head >> 1)) return false;
        }
    } else if (!atomic_load_explicit(&ch->closed, memory_order_acquire)) {
        return false;
    }
    *outcome = KEEL_WAIT_CLOSED;
    return true;
}

static void channel_retire(sync_waiter_t* waiter) {
    keel_mpmc_chan_t* ch = (keel_mpmc_chan_t*)waiter->owner;
    if (ch->reserved_receiver_op == waiter->node->op) ch->reserved_receiver_op = NULL;
}

static keel_mpmc_chan_t* chan_create(size_t capacity, bool permits) {
    size_t ring_size = chan_ring_size(permits && !capacity ? 1 : capacity);
    if (capacity && !ring_size) return NULL;
    if (ring_size > (SIZE_MAX - sizeof(keel_mpmc_chan_t)) / sizeof(keel_mpmc_slot_t)) {
        return NULL;
    }
    size_t bytes = sizeof(keel_mpmc_chan_t) + ring_size * sizeof(keel_mpmc_slot_t);
    keel_mpmc_chan_t* ch = chan_alloc(bytes);
    if (!ch) return NULL;
    memset(ch, 0, bytes);
    if (!source_init(&ch->source)) {
        chan_free(ch);
        return NULL;
    }
    ch->capacity = capacity;
    ch->permits = permits;
    ch->ring_size = ring_size;
    ch->mask = ring_size ? ring_size - 1 : 0;
    atomic_init(&ch->enqueue_pos, 0);
    atomic_init(&ch->dequeue_pos, 0);
    atomic_init(&ch->closed, false);
    atomic_init(&ch->recv_waiters, 0);
    atomic_init(&ch->send_waiters, 0);
    for (size_t i = 0; i < ring_size; ++i) atomic_init(&ch->buffer[i].seq, 2 * i);
    return ch;
}

keel_mpmc_chan_t* keel_mpmc_chan_create(size_t capacity) {
    return chan_create(capacity, false);
}

keel_mpmc_chan_t* keel_mpmc_chan_create_with_permits(size_t capacity) {
    return chan_create(capacity, true);
}

void keel_mpmc_chan_close(keel_mpmc_chan_t* ch) {
    if (ch->permits) keel_os_mutex_lock(&ch->source.gate);
    atomic_store_explicit(&ch->closed, true, memory_order_release);
    if (ch->capacity) {
        size_t cur = atomic_load_explicit(&ch->enqueue_pos, memory_order_acquire);
        while (!(cur & 1u) &&
               !atomic_compare_exchange_weak_explicit(&ch->enqueue_pos, &cur, cur | 1u,
                                                      memory_order_acq_rel, memory_order_acquire)) {
        }
    }
    if (!ch->permits) keel_os_mutex_lock(&ch->source.gate);
    chan_pump_unlock(ch);
}

void keel_mpmc_chan_destroy(keel_mpmc_chan_t* ch) {
    if (!ch) return;
    if (ch->reserved) keel_trap("channel destroyed with an outstanding send permit");
    keel_os_mutex_destroy(&ch->source.gate);
    chan_free(ch);
}

/* Rendezvous is the only path with two operation gates. Take them in address
 * order because two selects can have opposite arms on different channels. */
static bool channel_pair_locked(sync_waiter_t* waiter, sync_waiter_t* peer,
                                 const sync_limits_t* limits, keel_carrier_waker_t wakes[2]) {
    keel_wait_op_t* actor = waiter->node->op;
    keel_wait_op_t* other = peer->node->op;
    if (actor == other) return false;

    const sync_limits_t* peer_limits = channel_waiter_limits(peer);
    bool check_cancel = sync_has_cancel(limits) || sync_has_cancel(peer_limits);
    size_t interrupted_arm = KEEL_WAIT_NO_ARM;
    if (check_cancel) {
        sync_ensure_init();
        keel_os_mutex_lock(&cancel_gate);
    }
    bool interrupted = sync_interrupted_locked(limits, &interrupted_arm) != KEEL_WAIT_PENDING ||
                       sync_interrupted_locked(peer_limits, &interrupted_arm) != KEEL_WAIT_PENDING;
    if (check_cancel) keel_os_mutex_unlock(&cancel_gate);
    if (interrupted) return false;

    keel_wait_op_t* first = other;
    keel_wait_op_t* second = actor;
    if (actor && (uintptr_t)actor < (uintptr_t)other) {
        first = actor;
        second = other;
    }
    keel_wait_gate_lock(&first->gate);
    if (second) keel_wait_gate_lock(&second->gate);

    bool stale = other->outcome != KEEL_WAIT_PENDING;
    bool matched = !stale && (!actor || actor->outcome == KEEL_WAIT_PENDING);
    if (matched) {
        channel_transfer_t* send = waiter->data;
        channel_transfer_t* recv = peer->data;
        if (!send->send) {
            send = peer->data;
            recv = waiter->data;
        }
        if (recv->out) *recv->out = send->value;
        if (actor) {
            wakes[0] = keel_wait_op_claim_locked(actor, KEEL_WAIT_COMPLETED,
                                                  waiter->arm, 0);
        }
        wakes[1] = keel_wait_op_claim_locked(other, KEEL_WAIT_COMPLETED, peer->arm, 0);
    }
    if (second) keel_wait_gate_unlock(&second->gate);
    keel_wait_gate_unlock(&first->gate);
    if (stale || matched) sync_retire(peer);
    return matched;
}

static bool channel_rendezvous_locked(sync_waiter_t* waiter, const sync_limits_t* limits,
                                       keel_carrier_waker_t wakes[2]) {
    const keel_mpmc_chan_t* ch = waiter->owner;
    if (atomic_load_explicit(&ch->closed, memory_order_acquire)) return false;
    const channel_transfer_t* transfer = waiter->data;
    if (transfer->reserve || (ch->permits && chan_count(ch))) return false;
    if (!transfer->send && ch->reserved_receiver_op &&
        waiter->node->op == ch->reserved_receiver_op) return false;
    const keel_carrier_wait_queue_t* opposite = transfer->send ? &ch->recv_queue : &ch->send_queue;
    for (keel_carrier_wait_node_t* node = opposite->head; node;) {
        sync_waiter_t* peer = node->owner_ctx;
        node = node->next;
        if (peer->node->op != ch->reserved_receiver_op &&
            !((channel_transfer_t*)peer->data)->reserve &&
            channel_pair_locked(waiter, peer, limits, wakes)) return true;
    }
    return false;
}

/* A parked receiver makes a buffered send a direct rendezvous when the ring is
 * empty. Reserving both ring positions before delivering preserves the same
 * linear order as a push followed by a pop, without bypassing a concurrently
 * admitted producer. */
static bool chan_try_direct_send(keel_mpmc_chan_t* ch, int64_t value) {
    if (!ch->capacity ||
        !atomic_load_explicit(&ch->recv_waiters, memory_order_relaxed)) {
        return false;
    }

    sync_source_t* source = &ch->source;
    keel_carrier_waker_t notification = {0};
    keel_os_mutex_lock(&source->gate);
    for (keel_carrier_wait_node_t* node = ch->recv_queue.head; node;) {
        sync_waiter_t* waiter = node->owner_ctx;
        node = node->next;
        channel_transfer_t* transfer = waiter->data;
        keel_wait_op_t* op = waiter->node->op;

        static const sync_limits_t no_limits;
        sync_request_t* request = op->user;
        const sync_limits_t* limits = request ? &request->limits : &no_limits;
        size_t interrupted_arm = KEEL_WAIT_NO_ARM;
        if (sync_interrupted(limits, &interrupted_arm) != KEEL_WAIT_PENDING) continue;

        keel_wait_gate_lock(&op->gate);
        if (op->outcome != KEEL_WAIT_PENDING) {
            keel_wait_gate_unlock(&op->gate);
            sync_retire(waiter);
            continue;
        }

        size_t cur = atomic_load_explicit(&ch->enqueue_pos, memory_order_acquire);
        size_t dequeue = atomic_load_explicit(&ch->dequeue_pos, memory_order_acquire);
        if ((cur & 1u) || (cur >> 1) != dequeue) {
            keel_wait_gate_unlock(&op->gate);
            break;
        }
        size_t pos = cur >> 1;
        keel_mpmc_slot_t* slot = &ch->buffer[pos & ch->mask];
        if (atomic_load_explicit(&slot->seq, memory_order_seq_cst) != 2 * pos) {
            keel_wait_gate_unlock(&op->gate);
            break;
        }
        if (!atomic_compare_exchange_weak_explicit(&ch->enqueue_pos, &cur, cur + 2,
                                                   memory_order_acq_rel, memory_order_acquire)) {
            keel_wait_gate_unlock(&op->gate);
            break;
        }

        pos = cur >> 1;
        size_t expected = pos;
        slot = &ch->buffer[pos & ch->mask];
        if (!atomic_compare_exchange_weak_explicit(&ch->dequeue_pos, &expected, pos + 1,
                                                   memory_order_acq_rel, memory_order_relaxed)) {
            slot->value = value;
            atomic_store_explicit(&slot->seq, 2 * pos + 1, memory_order_seq_cst);
            keel_wait_gate_unlock(&op->gate);
            keel_os_mutex_unlock(&source->gate);
            return true;
        }
        atomic_store_explicit(&slot->seq, 2 * (pos + ch->ring_size), memory_order_seq_cst);

        if (transfer->out) *transfer->out = value;
        notification = keel_wait_op_claim_locked(op, KEEL_WAIT_COMPLETED, waiter->arm, 0);
        keel_wait_gate_unlock(&op->gate);
        if (!notification.target) break;

        sync_retire(waiter);
        keel_os_mutex_unlock(&source->gate);
        sync_notify(notification);
        return true;
    }
    keel_os_mutex_unlock(&source->gate);
    return chan_push(ch, value);
}

static keel_wait_outcome_t channel_try_commit(sync_waiter_t* waiter,
                                              const sync_limits_t* limits, size_t* arm,
                                              keel_wait_op_t* probe_op) {
    sync_source_t* source = waiter->source;
    keel_mpmc_chan_t* ch = (keel_mpmc_chan_t*)waiter->owner;
    if (ch->capacity && !ch->permits) {
        /* Buffered transfers never need source.gate on the hot path. A waiter
         * that loses this attempt registers and re-checks under the gate. */
        keel_wait_outcome_t outcome = sync_interrupted(limits, arm);
        if (outcome != KEEL_WAIT_PENDING) return outcome;
        if (((channel_transfer_t*)waiter->data)->send &&
            chan_try_direct_send(ch, ((channel_transfer_t*)waiter->data)->value)) {
            *arm = waiter->arm;
            chan_notify_opposite(ch, true);
            return KEEL_WAIT_COMPLETED;
        }
        outcome = KEEL_WAIT_COMPLETED;
        if (!waiter->apply(waiter, &outcome)) return KEEL_WAIT_PENDING;
        *arm = waiter->arm;
        if (outcome == KEEL_WAIT_COMPLETED) {
            chan_notify_opposite(ch, ((channel_transfer_t*)waiter->data)->send);
        }
        return outcome;
    }
    keel_carrier_waker_t wakes[2];
    keel_os_mutex_lock(&source->gate);
    bool reserved_probe = probe_op && !((channel_transfer_t*)waiter->data)->send &&
                          probe_op == ch->reserved_receiver_op;
    if (!ch->capacity && !reserved_probe && channel_rendezvous_locked(waiter, limits, wakes)) {
        keel_os_mutex_unlock(&source->gate);
        sync_notify(wakes[1]);
        *arm = waiter->arm;
        return KEEL_WAIT_COMPLETED;
    }
    keel_wait_outcome_t outcome = sync_try_commit(waiter, limits, arm);
    if (ch->permits && outcome == KEEL_WAIT_COMPLETED) chan_pump_unlock(ch);
    else keel_os_mutex_unlock(&source->gate);
    return outcome;
}

static void channel_register(sync_waiter_t* waiter) {
    keel_mpmc_chan_t* ch = (keel_mpmc_chan_t*)waiter->owner;
    channel_transfer_t* transfer = waiter->data;
    keel_carrier_wait_queue_t* queue = transfer->send ? &ch->send_queue : &ch->recv_queue;
    sync_source_t* source = &ch->source;
    keel_os_mutex_lock(&source->gate);
    transfer->wait_order = ch->wait_order++;
    if (ch->permits && ch->capacity) {
        keel_carrier_wait_queue_push(queue, waiter->node);
        chan_pump_unlock(ch);
        return;
    }
    if (ch->capacity) {
        /* Publish waiter presence under the gate, then re-check the ring from
         * the same critical section that a waker uses to drain the queue. */
        atomic_size_t* counter = transfer->send ? &ch->send_waiters : &ch->recv_waiters;
        waiter->parked_counter = counter;
        atomic_fetch_add_explicit(counter, 1, memory_order_seq_cst);
        keel_carrier_waker_t notification = sync_register_ready_locked(waiter, queue);
        if (notification.target) {
            chan_pump_unlock(ch);
            sync_notify(notification);
        } else {
            keel_os_mutex_unlock(&source->gate);
        }
        return;
    }
    keel_carrier_waker_t wakes[2];
    if (channel_rendezvous_locked(waiter, channel_waiter_limits(waiter), wakes)) {
        sync_retire(waiter);
        keel_os_mutex_unlock(&source->gate);
        sync_notify(wakes[0]);
        sync_notify(wakes[1]);
    } else {
        keel_carrier_waker_t notification = sync_register_ready_locked(waiter, queue);
        if (ch->permits) chan_pump_unlock(ch);
        else keel_os_mutex_unlock(&source->gate);
        if (notification.target) sync_notify(notification);
    }
}

static void channel_waiter(sync_waiter_t* waiter, keel_mpmc_chan_t* ch,
                           channel_transfer_t* transfer, size_t arm) {
    *waiter = (sync_waiter_t){
        .embedded = {.arm_index = arm, .done = 0}, .source = &ch->source,
        .owner = ch, .apply = channel_apply, .data = transfer, .arm = arm,
        .retire = ch->permits && !ch->capacity ? channel_retire : NULL,
    };
    waiter->node = &waiter->embedded;
    waiter->embedded.owner_ctx = waiter;
}

static bool channel_try(keel_mpmc_chan_t* ch, channel_transfer_t* transfer) {
    sync_waiter_t waiter;
    channel_waiter(&waiter, ch, transfer, KEEL_WAIT_NO_ARM);
    size_t arm;
    return channel_try_commit(&waiter, NULL, &arm, NULL) == KEEL_WAIT_COMPLETED;
}

static bool channel_try_status(keel_mpmc_chan_t* ch, channel_transfer_t* transfer,
                               keel_wait_status_t* status_out) {
    sync_waiter_t waiter;
    channel_waiter(&waiter, ch, transfer, KEEL_WAIT_NO_ARM);
    size_t arm = KEEL_WAIT_NO_ARM;
    keel_wait_outcome_t outcome = channel_try_commit(&waiter, NULL, &arm, NULL);
    if (status_out) *status_out = (keel_wait_status_t)outcome;
    return outcome != KEEL_WAIT_PENDING;
}

bool keel_mpmc_chan_try_send_status(keel_mpmc_chan_t* ch, int64_t value,
                                    keel_wait_status_t* status_out) {
    channel_transfer_t transfer = {.send = true, .value = value};
    return channel_try_status(ch, &transfer, status_out);
}

bool keel_mpmc_chan_try_recv_status(keel_mpmc_chan_t* ch, int64_t* out,
                                    keel_wait_status_t* status_out) {
    channel_transfer_t transfer = {.out = out};
    return channel_try_status(ch, &transfer, status_out);
}

bool keel_mpmc_chan_try_send(keel_mpmc_chan_t* ch, int64_t value) {
    return channel_try(ch, &(channel_transfer_t){.send = true, .value = value});
}

bool keel_mpmc_chan_try_recv(keel_mpmc_chan_t* ch, int64_t* out) {
    if (!ch->capacity || ch->permits) return channel_try(ch, &(channel_transfer_t){.out = out});
    if (!chan_pop(ch, out, NULL)) return false;
    chan_notify_opposite(ch, false);
    return true;
}

static keel_wait_status_t channel_wait(keel_mpmc_chan_t* ch, channel_transfer_t* transfer,
                                       keel_cancel_state_t* cancel, int64_t deadline) {
    if (keel_task_is_canceled()) return KEEL_SYNC_WAIT_CANCELED;
    sync_waiter_t waiter;
    channel_waiter(&waiter, ch, transfer, KEEL_WAIT_NO_ARM);
    sync_limits_t limits = sync_limits(cancel, deadline);
    size_t arm;
    keel_wait_outcome_t outcome = channel_try_commit(&waiter, &limits, &arm, NULL);
    return outcome != KEEL_WAIT_PENDING ? (keel_wait_status_t)outcome
         : sync_wait_blocking(&waiter, limits, channel_register, false, transfer);
}

keel_wait_status_t keel_mpmc_chan_reserve_wait(keel_mpmc_chan_t* ch,
                                             keel_cancel_state_t* cancel, int64_t deadline_ns) {
    if (!ch->permits) return KEEL_SYNC_WAIT_INIT_FAILED;
    channel_transfer_t transfer = {.send = true, .reserve = true};
    return channel_wait(ch, &transfer, cancel, deadline_ns);
}

void keel_mpmc_chan_finish_permit(keel_mpmc_chan_t* ch, bool send, int64_t value) {
    keel_os_mutex_lock(&ch->source.gate);
    --ch->reserved;
    ch->reserved_receiver_op = NULL;
    if (send && !chan_publish(ch, value, true)) {
        keel_os_mutex_unlock(&ch->source.gate);
        keel_rt_fatal_trap("channel send permit lost its reserved capacity");
    }
    chan_pump_unlock(ch);
}

keel_wait_status_t keel_mpmc_chan_send_wait(keel_mpmc_chan_t* ch, int64_t value,
                                          keel_cancel_state_t* cancel, int64_t deadline_ns) {
    channel_transfer_t transfer = {.send = true, .value = value};
    return channel_wait(ch, &transfer, cancel, deadline_ns);
}

keel_wait_status_t keel_mpmc_chan_recv_wait(keel_mpmc_chan_t* ch, int64_t* out,
                                          keel_cancel_state_t* cancel, int64_t deadline_ns) {
    channel_transfer_t transfer = {.out = out};
    return channel_wait(ch, &transfer, cancel, deadline_ns);
}

typedef struct {
    sync_waiter_t waiter;
    channel_transfer_t transfer;
} mpmc_arm_t;

static void mpmc_arm_retire(sync_waiter_t* waiter) {
    channel_retire(waiter);
    if (waiter->node) waiter->node->owner_ctx = NULL;
    free((mpmc_arm_t*)waiter); /* waiter is the first member */
}

static bool mpmc_arm(keel_mpmc_chan_t* ch, channel_transfer_t transfer, keel_wait_op_t* op,
                     keel_carrier_wait_node_t* node, keel_wait_status_t* out_status) {
    if (!ch || !op || !node) {
        if (out_status) *out_status = KEEL_SYNC_WAIT_CLOSED;
        return true;
    }
    sync_waiter_t probe;
    channel_waiter(&probe, ch, &transfer, KEEL_WAIT_NO_ARM);
    size_t arm;
    keel_wait_outcome_t immediate = channel_try_commit(&probe, NULL, &arm, op);
    if (immediate != KEEL_WAIT_PENDING) {
        if (out_status) *out_status = (keel_wait_status_t)immediate;
        return true;
    }
    mpmc_arm_t* armed = calloc(1, sizeof(*armed));
    if (!armed) {
        if (out_status) *out_status = KEEL_SYNC_WAIT_CLOSED;
        return true;
    }
    armed->transfer = transfer;
    channel_waiter(&armed->waiter, ch, &armed->transfer, KEEL_WAIT_NO_ARM);
    armed->waiter.node = node;
    armed->waiter.retire = mpmc_arm_retire;
    node->prev = NULL;
    node->next = NULL;
    node->queue = NULL;
    node->op = op;
    node->arm_index = KEEL_WAIT_NO_ARM;
    node->owner_ctx = &armed->waiter;
    atomic_store_explicit(&node->done, 0, memory_order_relaxed);
    if (out_status) *out_status = KEEL_WAIT_PENDING;
    channel_register(&armed->waiter);
    return false;
}

bool keel_mpmc_chan_wait_op_arm_recv(keel_mpmc_chan_t* ch, keel_wait_op_t* op,
                                    keel_carrier_wait_node_t* node, int64_t* out_val,
                                    keel_wait_status_t* out_status) {
    channel_transfer_t transfer = {.out = out_val};
    return mpmc_arm(ch, transfer, op, node, out_status);
}

void keel_mpmc_chan_wait_op_cancel_recv(keel_mpmc_chan_t* ch, keel_wait_op_t* op,
                                       keel_carrier_wait_node_t* node) {
    if (!ch || !node) return;
    keel_os_mutex_lock(&ch->source.gate);
    bool queued = node->queue == &ch->recv_queue || node->queue == &ch->send_queue;
    if (queued) sync_retire(node->owner_ctx);
    keel_os_mutex_unlock(&ch->source.gate);
    if (queued && op) keel_wait_op_try_complete(op, KEEL_WAIT_CANCELED, KEEL_WAIT_NO_ARM, 0);
}

bool keel_mpmc_chan_wait_op_arm_send(keel_mpmc_chan_t* ch, int64_t value, keel_wait_op_t* op,
                                    keel_carrier_wait_node_t* node,
                                    keel_wait_status_t* out_status) {
    channel_transfer_t transfer = {.send = true, .value = value};
    return mpmc_arm(ch, transfer, op, node, out_status);
}

void keel_mpmc_chan_wait_op_cancel_send(keel_mpmc_chan_t* ch, keel_wait_op_t* op,
                                       keel_carrier_wait_node_t* node) {
    keel_mpmc_chan_wait_op_cancel_recv(ch, op, node);
}

static keel_wait_queue_t legacy_take_waiters(keel_wait_queue_t* waiters) {
    keel_wait_queue_t queue = *waiters;
    keel_wait_queue_init(waiters);
    return queue;
}

static void sync_publish_unlock(sync_source_t* source, const void* owner,
                                 keel_wait_queue_t* legacy_waiters) {
    keel_wait_queue_t legacy = legacy_take_waiters(legacy_waiters);
    sync_pump_unlock(source, owner);
    keel_wait_queue_wake_all(&legacy);
}

void keel_oneshot_i64_init(keel_oneshot_i64_t* ch) { memset(ch, 0, sizeof(*ch)); }

bool keel_oneshot_i64_send(keel_oneshot_i64_t* ch, int64_t val) {
    sync_source_t* source = source_for(ch);
    keel_os_mutex_lock(&source->gate);
    if (ch->sent || ch->closed) {
        keel_os_mutex_unlock(&source->gate);
        return false;
    }
    ch->value = val;
    ch->sent = true;
    sync_publish_unlock(source, ch, &ch->waiters);
    return true;
}

static bool oneshot_take(keel_oneshot_i64_t* ch, int64_t* out) {
    if (!ch->sent || ch->closed) return false;
    if (out) *out = ch->value;
    ch->closed = true;
    return true;
}

bool keel_oneshot_i64_try_recv(keel_oneshot_i64_t* ch, int64_t* out) {
    sync_source_t* source = source_for(ch);
    keel_os_mutex_lock(&source->gate);
    bool received = oneshot_take(ch, out);
    keel_os_mutex_unlock(&source->gate);
    return received;
}

static bool oneshot_apply(sync_waiter_t* waiter, keel_wait_outcome_t* outcome) {
    keel_oneshot_i64_t* ch = (keel_oneshot_i64_t*)waiter->owner;
    if (oneshot_take(ch, waiter->data)) return true;
    if (!ch->closed) return false;
    *outcome = KEEL_WAIT_CLOSED;
    return true;
}

void keel_oneshot_i64_close(keel_oneshot_i64_t* ch) {
    sync_source_t* source = source_for(ch);
    keel_os_mutex_lock(&source->gate);
    if (!ch->sent) ch->closed = true;
    sync_publish_unlock(source, ch, &ch->waiters);
}

keel_wait_status_t keel_oneshot_i64_recv_wait(keel_oneshot_i64_t* ch, int64_t* out,
                                            keel_cancel_state_t* cancel, int64_t deadline_ns) {
    return sync_wait(source_for(ch), ch, oneshot_apply, out, cancel, deadline_ns);
}

void keel_watch_i64_init(keel_watch_i64_t* ch, int64_t initial) {
    memset(ch, 0, sizeof(*ch));
    ch->value = initial;
    ch->version = 1;
}

void keel_watch_i64_send(keel_watch_i64_t* ch, int64_t val) {
    sync_source_t* source = source_for(ch);
    keel_os_mutex_lock(&source->gate);
    if (ch->version == UINT64_MAX) abort();
    ch->value = val;
    ++ch->version;
    sync_publish_unlock(source, ch, &ch->waiters);
}

static bool watch_changed(const keel_watch_i64_t* ch, uint64_t* last_seen_ver, int64_t* out) {
    if (ch->version == *last_seen_ver) return false;
    *last_seen_ver = ch->version;
    if (out) *out = ch->value;
    return true;
}

bool keel_watch_i64_changed(const keel_watch_i64_t* ch, uint64_t* last_seen_ver, int64_t* out) {
    if (!last_seen_ver) return false;
    sync_source_t* source = source_for(ch);
    keel_os_mutex_lock(&source->gate);
    bool changed = watch_changed(ch, last_seen_ver, out);
    keel_os_mutex_unlock(&source->gate);
    return changed;
}

typedef struct {
    uint64_t* cursor;
    int64_t* out;
} watch_receive_t;

static bool watch_apply(sync_waiter_t* waiter, keel_wait_outcome_t* outcome) {
    (void)outcome;
    watch_receive_t* receive = waiter->data;
    return watch_changed(waiter->owner, receive->cursor, receive->out);
}

keel_wait_status_t keel_watch_i64_changed_wait(const keel_watch_i64_t* ch, uint64_t* last_seen_ver,
                                              int64_t* out, keel_cancel_state_t* cancel,
                                              int64_t deadline_ns) {
    if (!last_seen_ver) return KEEL_SYNC_WAIT_CLOSED;
    watch_receive_t receive = {last_seen_ver, out};
    return sync_wait(source_for(ch), ch, watch_apply, &receive, cancel, deadline_ns);
}

void keel_broadcast_i64_init(keel_broadcast_i64_t* ch) { memset(ch, 0, sizeof(*ch)); }

void keel_broadcast_i64_send(keel_broadcast_i64_t* ch, int64_t val) {
    sync_source_t* source = source_for(ch);
    keel_os_mutex_lock(&source->gate);
    if (ch->head_seq == UINT64_MAX) abort();
    ch->ring[ch->head_seq % KEEL_BROADCAST_CAP] = val;
    ++ch->head_seq;
    sync_publish_unlock(source, ch, &ch->waiters);
}

uint64_t keel_broadcast_i64_subscribe(const keel_broadcast_i64_t* ch) {
    sync_source_t* source = source_for(ch);
    keel_os_mutex_lock(&source->gate);
    uint64_t cursor = ch->head_seq;
    keel_os_mutex_unlock(&source->gate);
    return cursor;
}

static keel_bcast_status_t broadcast_take(const keel_broadcast_i64_t* ch, uint64_t* cursor,
                                          int64_t* out, uint64_t* skipped) {
    if (*cursor >= ch->head_seq) return KEEL_BCAST_EMPTY;
    uint64_t oldest = ch->head_seq > KEEL_BROADCAST_CAP ? ch->head_seq - KEEL_BROADCAST_CAP : 0;
    if (*cursor < oldest) {
        if (skipped) *skipped = oldest - *cursor;
        *cursor = oldest;
        return KEEL_BCAST_LAGGED;
    }
    if (out) *out = ch->ring[*cursor % KEEL_BROADCAST_CAP];
    ++*cursor;
    return KEEL_BCAST_OK;
}

keel_bcast_status_t keel_broadcast_i64_try_recv(const keel_broadcast_i64_t* ch, uint64_t* cursor,
                                              int64_t* out, uint64_t* skipped) {
    if (!cursor) return KEEL_BCAST_EMPTY;
    sync_source_t* source = source_for(ch);
    keel_os_mutex_lock(&source->gate);
    keel_bcast_status_t status = broadcast_take(ch, cursor, out, skipped);
    keel_os_mutex_unlock(&source->gate);
    return status;
}

typedef struct {
    uint64_t* cursor;
    int64_t* out;
    uint64_t* skipped;
    keel_bcast_status_t status;
} broadcast_receive_t;

static bool broadcast_apply(sync_waiter_t* waiter, keel_wait_outcome_t* outcome) {
    (void)outcome;
    broadcast_receive_t* receive = waiter->data;
    receive->status = broadcast_take(waiter->owner, receive->cursor, receive->out, receive->skipped);
    return receive->status != KEEL_BCAST_EMPTY;
}

keel_wait_status_t keel_broadcast_i64_recv_wait(const keel_broadcast_i64_t* ch, uint64_t* cursor,
                                               int64_t* out, uint64_t* skipped,
                                               keel_cancel_state_t* cancel, int64_t deadline_ns) {
    if (!cursor) return KEEL_SYNC_WAIT_CLOSED;
    broadcast_receive_t receive = {.cursor = cursor, .out = out, .skipped = skipped};
    keel_wait_status_t status = sync_wait(source_for(ch), ch, broadcast_apply, &receive, cancel, deadline_ns);
    if (status == KEEL_WAIT_OK && receive.status == KEEL_BCAST_LAGGED) return KEEL_SYNC_WAIT_LAGGED;
    return status;
}

void keel_completion_init(keel_completion_t* c) { memset(c, 0, sizeof(*c)); }

static bool completion_apply(sync_waiter_t* waiter, keel_wait_outcome_t* outcome) {
    (void)outcome;
    const keel_completion_t* completion = waiter->owner;
    return completion->completed;
}

void keel_completion_signal(keel_completion_t* c) {
    sync_source_t* source = source_for(c);
    keel_os_mutex_lock(&source->gate);
    c->completed = true;
    sync_publish_unlock(source, c, &c->waiters);
}

void keel_completion_complete(keel_completion_t* c) { keel_completion_signal(c); }

bool keel_completion_is_done(const keel_completion_t* c) {
    if (!c) return false;
    sync_source_t* source = source_for(c);
    keel_os_mutex_lock(&source->gate);
    bool done = c->completed;
    keel_os_mutex_unlock(&source->gate);
    return done;
}

keel_wait_status_t keel_completion_wait(keel_completion_t* c, keel_cancel_state_t* cancel,
                                       int64_t deadline_ns) {
    return sync_wait(source_for(c), c, completion_apply, NULL, cancel, deadline_ns);
}

void keel_shutdown_init(keel_shutdown_t* shutdown) {
    keel_completion_init(&shutdown->completion);
}

void keel_shutdown_trigger(keel_shutdown_t* shutdown) {
    keel_completion_signal(&shutdown->completion);
}

keel_wait_status_t keel_shutdown_wait(keel_shutdown_t* shutdown, keel_cancel_state_t* cancel,
                                     int64_t deadline_ns) {
    return keel_completion_wait(&shutdown->completion, cancel, deadline_ns);
}

typedef struct {
    sync_waiter_t waiter;
    channel_transfer_t transfer;
    sync_cancellation_t cancellation;
} select_registration_t;

static void select_channel(sync_waiter_t* waiter, const keel_select_arm_t* arm, size_t index,
                           channel_transfer_t* transfer) {
    if (arm->kind == KEEL_SELECT_SEND) {
        *transfer = (channel_transfer_t){.send = true, .value = arm->as.send.value};
        channel_waiter(waiter, arm->as.send.channel, transfer, index);
        return;
    }
    *transfer = (channel_transfer_t){.out = arm->as.recv.out};
    channel_waiter(waiter, arm->as.recv.channel, transfer, index);
}

static keel_wait_outcome_t select_probe(const keel_select_arm_t* arm, size_t index,
                                         const sync_limits_t* limits, size_t* winner) {
    switch (arm->kind) {
    case KEEL_SELECT_SEND:
    case KEEL_SELECT_RECV: {
        channel_transfer_t transfer;
        sync_waiter_t waiter;
        select_channel(&waiter, arm, index, &transfer);
        return channel_try_commit(&waiter, limits, winner, NULL);
    }
    case KEEL_SELECT_COMPLETION: {
        sync_source_t* source = source_for(arm->as.completion);
        sync_waiter_t waiter = {
            .embedded = {.arm_index = index}, .source = source, .arm = index,
            .owner = arm->as.completion, .apply = completion_apply,
        };
        waiter.node = &waiter.embedded;
        waiter.embedded.owner_ctx = &waiter;
        keel_os_mutex_lock(&source->gate);
        keel_wait_outcome_t outcome = sync_try_commit(&waiter, limits, winner);
        keel_os_mutex_unlock(&source->gate);
        return outcome;
    }
    case KEEL_SELECT_CANCEL:
    case KEEL_SELECT_DEADLINE:
        return KEEL_WAIT_PENDING;
    default:
        *winner = index;
        return KEEL_WAIT_CLOSED;
    }
}

/* The language ABI supplies probe order, including zero ticks and the
 * explicit arm for an already interrupted scope. */
static keel_wait_outcome_t select_ordered_probe(const keel_select_arm_t* arms, size_t count,
                                                  int64_t origin, int64_t deadline_ns, const sync_limits_t* limits,
                                                  size_t* winner) {
    uint64_t shield_deadline = keel_task_shield_state().deadline_ns;
    if (shield_deadline && keel_monotonic_now_ns() >= shield_deadline) return KEEL_WAIT_TIMED_OUT;
    bool canceled = keel_task_exec_canceled(limits->task) || keel_cancel_is_canceled(limits->cancel);
    int64_t deadline = limits->cancel ? limits->cancel->deadline_ns : 0;
    keel_wait_outcome_t interruption = canceled ? KEEL_WAIT_CANCELED
        : deadline > 0 && (uint64_t)deadline <= keel_monotonic_now_ns()
            ? KEEL_WAIT_TIMED_OUT : KEEL_WAIT_PENDING;
    if (interruption != KEEL_WAIT_PENDING && limits->cancel_arm == KEEL_WAIT_NO_ARM) {
        return interruption;
    }
    if (deadline_ns > 0 && keel_monotonic_now_ns() >= (uint64_t)deadline_ns) {
        if (canceled) *winner = limits->cancel_arm;
        return canceled ? KEEL_WAIT_CANCELED : KEEL_WAIT_TIMED_OUT;
    }
    for (size_t i = 0; i < count; ++i) {
        if (i == limits->cancel_arm && interruption != KEEL_WAIT_PENDING) {
            *winner = i;
            return interruption;
        }
        if (arms[i].kind == KEEL_SELECT_DEADLINE && arms[i].as.deadline_ns <= origin) {
            *winner = i;
            return KEEL_WAIT_TIMED_OUT;
        }
        keel_wait_outcome_t outcome = select_probe(&arms[i], i, NULL, winner);
        if (outcome != KEEL_WAIT_PENDING) return outcome;
    }
    return KEEL_WAIT_PENDING;
}

static uint64_t select_random(void) {
    static KEEL_THREAD_LOCAL uint64_t state;
    uint64_t x = state;
    if (!x) x = (uintptr_t)&state | UINT64_C(1);
    x ^= x >> 12;
    x ^= x << 25;
    x ^= x >> 27;
    state = x;
    return x * UINT64_C(2685821657736338717);
}

/* Spread the first probe across arms without a global cursor. */
static KEEL_THREAD_LOCAL uint32_t select_rotation;

static size_t select_gcd(size_t a, size_t b) {
    while (b) {
        size_t remainder = a % b;
        a = b;
        b = remainder;
    }
    return a;
}

static keel_wait_outcome_t select_random_probe(const keel_select_arm_t* arms, size_t count,
                                                 const sync_limits_t* limits, size_t* winner) {
    keel_wait_outcome_t outcome = sync_interrupted(limits, winner);
    if (outcome != KEEL_WAIT_PENDING || count == 0) return outcome;
    if (count == 1) return select_probe(arms, 0, limits, winner);

    size_t order[16];
    if (count <= sizeof(order) / sizeof(order[0])) {
        size_t first = select_rotation++ % count;
        outcome = select_probe(&arms[first], first, limits, winner);
        if (outcome != KEEL_WAIT_PENDING) return outcome;
        size_t remaining_count = 0;
        for (size_t i = 0; i < count; ++i) {
            if (i != first) order[remaining_count++] = i;
        }
        /* Draw one arm at a time from the remaining Fisher-Yates pool. */
        for (size_t remaining = remaining_count; remaining; --remaining) {
            size_t draw = remaining > 1 ? select_random() % remaining : 0;
            size_t index = order[draw];
            outcome = select_probe(&arms[index], index, limits, winner);
            if (outcome != KEEL_WAIT_PENDING) return outcome;
            order[draw] = order[remaining - 1];
        }
    } else {
        /* Walk a full cycle for large selections using constant storage. */
        size_t index = select_rotation++ % count;
        size_t stride;
        do {
            stride = 1 + select_random() % (count - 1);
        } while (select_gcd(stride, count) != 1);
        for (size_t i = 0; i < count; ++i) {
            outcome = select_probe(&arms[index], index, limits, winner);
            if (outcome != KEEL_WAIT_PENDING) return outcome;
            index = index >= count - stride ? index - (count - stride) : index + stride;
        }
    }
    return KEEL_WAIT_PENDING;
}

keel_wait_status_t keel_select_wait(const keel_select_arm_t* arms, size_t count,
                                   keel_cancel_state_t* cancel, int64_t deadline_ns,
                                   size_t* winner) {
    size_t winning_arm = KEEL_WAIT_NO_ARM;
    if (winner) *winner = winning_arm;
    bool ordered = count && arms[0].kind == KEEL_SELECT_ABI_ORDERED;
    int64_t origin = ordered ? arms[0].as.deadline_ns : 0;
    if (ordered) {
        ++arms;
        --count;
    }
    if (count > SIZE_MAX / sizeof(select_registration_t)) return KEEL_SYNC_WAIT_CLOSED;

    sync_limits_t limits = sync_limits(cancel, deadline_ns);
    if (ordered) limits.deadline = keel_task_shield_state().deadline_ns;
    for (size_t i = 0; i < count; ++i) {
        if (arms[i].kind == KEEL_SELECT_DEADLINE) {
            sync_add_deadline(&limits, arms[i].as.deadline_ns, i);
        } else if (arms[i].kind == KEEL_SELECT_CANCEL) {
            if (ordered) {
                if (limits.cancel_arm == KEEL_WAIT_NO_ARM) {
                    limits.cancel_arm = i;
                    if (cancel) sync_add_deadline(&limits, cancel->deadline_ns, i);
                }
            } else if (arms[i].as.cancel) {
                limits.arms = arms;
                limits.count = count;
                sync_add_deadline(&limits, arms[i].as.cancel->deadline_ns, i);
            }
        }
    }
    if (ordered) {
        sync_add_deadline(&limits, deadline_ns, KEEL_WAIT_NO_ARM);
        if (cancel && limits.cancel_arm == KEEL_WAIT_NO_ARM) {
            sync_add_deadline(&limits, cancel->deadline_ns, KEEL_WAIT_NO_ARM);
        }
    }
    keel_wait_outcome_t outcome = ordered
        ? select_ordered_probe(arms, count, origin, deadline_ns, &limits, &winning_arm)
        : select_random_probe(arms, count, &limits, &winning_arm);
    if (outcome != KEEL_WAIT_PENDING) {
        if (winner) *winner = winning_arm;
        return (keel_wait_status_t)outcome;
    }

    select_registration_t local[8];
    select_registration_t* registrations = local;
    if (count > sizeof(local) / sizeof(local[0])) {
        registrations = malloc(count * sizeof(*registrations));
        if (!registrations) return KEEL_SYNC_WAIT_CLOSED;
    }
    for (size_t i = 0; i < count; ++i) {
        registrations[i].waiter.source = NULL;
        registrations[i].cancellation.subscription = (keel_cancel_subscription_t){0};
    }
    /* Resource arms publish stack-resident registration pointers to foreign
     * threads, so keep this task on its fixed-VA stack for the whole wait. */
    bool pin = keel_carrier_may_freeze();
    if (pin) keel_coro_pin_freeze();
    keel_wait_op_t op;
    sync_request_t request = {.limits = limits, .op = &op};
    if (!keel_wait_op_init(request.op)) {
        if (registrations != local) free(registrations);
        if (pin) keel_coro_unpin_freeze();
        return KEEL_SYNC_WAIT_CLOSED;
    }
    request.op->user = &request;
    sync_cancellation_t whole_select;
    sync_subscribe(&whole_select, &request, limits.cancel_arm, cancel);
    if (limits.count) {
        for (size_t i = 0; i < count; ++i) {
            if (arms[i].kind == KEEL_SELECT_CANCEL && arms[i].as.cancel) {
                sync_subscribe(&registrations[i].cancellation, &request, i, arms[i].as.cancel);
            }
        }
    }

    /* This also resolves an interrupted selection with no resource arms. */
    outcome = sync_interrupted(&limits, &winning_arm);
    if (outcome != KEEL_WAIT_PENDING) {
        keel_wait_op_try_complete(request.op, outcome, winning_arm, 0);
    } else {
        for (size_t i = 0; i < count; ++i) {
            const keel_select_arm_t* arm = &arms[i];
            select_registration_t* reg = &registrations[i];
            switch (arm->kind) {
            case KEEL_SELECT_SEND:
            case KEEL_SELECT_RECV:
                select_channel(&reg->waiter, arm, i, &reg->transfer);
                sync_waiter_bind_node(&reg->waiter, request.op);
                channel_register(&reg->waiter);
                break;
            case KEEL_SELECT_COMPLETION:
                sync_waiter_init(&reg->waiter, &request, i, source_for(arm->as.completion),
                                 arm->as.completion, completion_apply, NULL);
                sync_source_t* source = reg->waiter.source;
                keel_os_mutex_lock(&source->gate);
                keel_carrier_waker_t notification = sync_register_ready_locked(&reg->waiter,
                                                                                 &source->queue);
                keel_os_mutex_unlock(&source->gate);
                if (notification.target) sync_notify(notification);
                break;
            default:
                break;
            }
        }
    }

    outcome = keel_wait_op_park(request.op, limits.deadline);
    for (size_t i = 0; i < count; ++i) {
        if (registrations[i].waiter.source) sync_unregister(&registrations[i].waiter);
        sync_unsubscribe(&registrations[i].cancellation);
    }
    sync_unsubscribe(&whole_select);
    if (winner) {
        *winner = request.op->winning_arm;
        if (*winner == KEEL_WAIT_NO_ARM) {
            if (outcome == KEEL_WAIT_TIMED_OUT) *winner = limits.deadline_arm;
            if (outcome == KEEL_WAIT_CANCELED) *winner = limits.cancel_arm;
        }
    }
    keel_wait_op_destroy(request.op);
    if (registrations != local) free(registrations);
    if (pin) keel_coro_unpin_freeze();
    return (keel_wait_status_t)outcome;
}

void keel_comutex_init(keel_comutex_t* mutex) { mutex->locked = false; }

static bool comutex_take(keel_comutex_t* mutex) {
    if (mutex->locked) return false;
    mutex->locked = true;
    return true;
}

bool keel_comutex_try_lock(keel_comutex_t* mutex) {
    sync_source_t* source = source_for(mutex);
    keel_os_mutex_lock(&source->gate);
    bool locked = comutex_take(mutex);
    keel_os_mutex_unlock(&source->gate);
    return locked;
}

static bool comutex_apply(sync_waiter_t* waiter, keel_wait_outcome_t* outcome) {
    (void)outcome;
    return comutex_take((keel_comutex_t*)waiter->owner);
}

keel_wait_status_t keel_comutex_lock(keel_comutex_t* mutex, keel_cancel_state_t* cancel,
                                   int64_t deadline_ns) {
    return sync_wait_fast(source_for(mutex), mutex, comutex_apply, cancel, deadline_ns);
}

void keel_comutex_unlock(keel_comutex_t* mutex) {
    sync_source_t* source = source_for(mutex);
    keel_os_mutex_lock(&source->gate);
    mutex->locked = false;
    sync_pump_unlock(source, mutex);
}

void keel_semaphore_init(keel_semaphore_t* s, int64_t permits) {
    memset(s, 0, sizeof(*s));
    s->permits = permits;
}

static bool semaphore_take(keel_semaphore_t* semaphore) {
    if (semaphore->permits <= 0) return false;
    --semaphore->permits;
    return true;
}

bool keel_semaphore_try_acquire(keel_semaphore_t* s) {
    sync_source_t* source = source_for(s);
    keel_os_mutex_lock(&source->gate);
    bool acquired = semaphore_take(s);
    keel_os_mutex_unlock(&source->gate);
    return acquired;
}

static bool semaphore_apply(sync_waiter_t* waiter, keel_wait_outcome_t* outcome) {
    (void)outcome;
    return semaphore_take((keel_semaphore_t*)waiter->owner);
}

keel_wait_status_t keel_semaphore_acquire_wait(keel_semaphore_t* s, keel_cancel_state_t* cancel,
                                              int64_t deadline_ns) {
    return sync_wait_fast(source_for(s), s, semaphore_apply, cancel, deadline_ns);
}

void keel_semaphore_release(keel_semaphore_t* s) {
    sync_source_t* source = source_for(s);
    keel_os_mutex_lock(&source->gate);
    if (s->permits == INT64_MAX) abort();
    ++s->permits;
    keel_wait_queue_t legacy = {0};
    if (s->waiters.head) {
        keel_wait_node_t* first = s->waiters.head;
        keel_wait_queue_remove(&s->waiters, first);
        keel_wait_queue_push(&legacy, first);
    }
    sync_pump_unlock(source, s);
    keel_wait_queue_wake_one(&legacy);
}

typedef enum {
    RW_READ,
    RW_WRITE,
    RW_UPGRADABLE,
    RW_UPGRADE,
} rw_acquire_t;

void keel_upgradable_rwlock_init(keel_upgradable_rwlock_t* rw) { memset(rw, 0, sizeof(*rw)); }

static bool rw_earlier_exclusive(const sync_source_t* source, const keel_upgradable_rwlock_t* rw,
                                 const keel_carrier_wait_node_t* stop) {
    for (const keel_carrier_wait_node_t* node = source->queue.head; node != stop; node = node->next) {
        const sync_waiter_t* waiter = node->owner_ctx;
        if (waiter->owner != rw) continue;
        rw_acquire_t mode = *(const rw_acquire_t*)waiter->data;
        if (mode == RW_WRITE || mode == RW_UPGRADE) return true;
    }
    return false;
}

static bool rw_take(keel_upgradable_rwlock_t* rw, rw_acquire_t mode, const sync_source_t* source,
                    const keel_carrier_wait_node_t* node) {
    if (rw->poisoned || rw->writing) return false;
    switch (mode) {
    case RW_READ:
        if (rw->readers == INT32_MAX || rw_earlier_exclusive(source, rw, node)) return false;
        ++rw->readers;
        return true;
    case RW_UPGRADABLE:
        if (rw->has_upgrader || rw_earlier_exclusive(source, rw, node)) return false;
        rw->has_upgrader = true;
        return true;
    case RW_WRITE:
        if (rw->has_upgrader || rw->readers) return false;
        rw->writing = true;
        return true;
    case RW_UPGRADE:
        if (!rw->has_upgrader || rw->readers) return false;
        rw->has_upgrader = false;
        rw->writing = true;
        return true;
    }
    return false;
}

static bool rw_try(keel_upgradable_rwlock_t* rw, rw_acquire_t mode) {
    sync_source_t* source = source_for(rw);
    keel_os_mutex_lock(&source->gate);
    bool acquired = rw_take(rw, mode, source, NULL);
    keel_os_mutex_unlock(&source->gate);
    return acquired;
}

bool keel_upgradable_rwlock_try_read(keel_upgradable_rwlock_t* rw) { return rw_try(rw, RW_READ); }
bool keel_upgradable_rwlock_try_upgradable(keel_upgradable_rwlock_t* rw) {
    return rw_try(rw, RW_UPGRADABLE);
}
bool keel_upgradable_rwlock_upgrade_to_write(keel_upgradable_rwlock_t* rw) {
    return rw_try(rw, RW_UPGRADE);
}

static bool rw_apply(sync_waiter_t* waiter, keel_wait_outcome_t* outcome) {
    keel_upgradable_rwlock_t* rw = (keel_upgradable_rwlock_t*)waiter->owner;
    rw_acquire_t mode = *(const rw_acquire_t*)waiter->data;
    if (rw->poisoned || (mode == RW_UPGRADE && !rw->has_upgrader)) {
        *outcome = KEEL_WAIT_CLOSED;
        return true;
    }
    return rw_take(rw, mode, waiter->source, waiter->node);
}

static keel_wait_status_t rw_wait(keel_upgradable_rwlock_t* rw, rw_acquire_t mode,
                                  keel_cancel_state_t* cancel, int64_t deadline_ns) {
    if (keel_task_is_canceled()) return KEEL_SYNC_WAIT_CANCELED;
    sync_source_t* source = source_for(rw);
    keel_wait_status_t status = sync_wait(source, rw, rw_apply, &mode, cancel, deadline_ns);
    if (status != KEEL_WAIT_OK && (mode == RW_WRITE || mode == RW_UPGRADE)) {
        /* A canceled exclusive waiter may have been holding back readers. */
        keel_os_mutex_lock(&source->gate);
        sync_pump_unlock(source, rw);
    }
    return status;
}

keel_wait_status_t keel_upgradable_rwlock_read_wait(keel_upgradable_rwlock_t* rw,
                                                  keel_cancel_state_t* cancel, int64_t deadline_ns) {
    return rw_wait(rw, RW_READ, cancel, deadline_ns);
}

keel_wait_status_t keel_upgradable_rwlock_write_wait(keel_upgradable_rwlock_t* rw,
                                                   keel_cancel_state_t* cancel, int64_t deadline_ns) {
    return rw_wait(rw, RW_WRITE, cancel, deadline_ns);
}

keel_wait_status_t keel_upgradable_rwlock_upgradable_wait(keel_upgradable_rwlock_t* rw,
                                                        keel_cancel_state_t* cancel, int64_t deadline_ns) {
    return rw_wait(rw, RW_UPGRADABLE, cancel, deadline_ns);
}

keel_wait_status_t keel_upgradable_rwlock_upgrade_wait(keel_upgradable_rwlock_t* rw,
                                                     keel_cancel_state_t* cancel, int64_t deadline_ns) {
    return rw_wait(rw, RW_UPGRADE, cancel, deadline_ns);
}

void keel_upgradable_rwlock_read_unlock(keel_upgradable_rwlock_t* rw) {
    sync_source_t* source = source_for(rw);
    keel_os_mutex_lock(&source->gate);
    if (rw->readers > 0) --rw->readers;
    sync_pump_unlock(source, rw);
}

void keel_upgradable_rwlock_upgradable_unlock(keel_upgradable_rwlock_t* rw) {
    sync_source_t* source = source_for(rw);
    keel_os_mutex_lock(&source->gate);
    rw->has_upgrader = false;
    sync_pump_unlock(source, rw);
}

void keel_upgradable_rwlock_write_unlock(keel_upgradable_rwlock_t* rw) {
    sync_source_t* source = source_for(rw);
    keel_os_mutex_lock(&source->gate);
    rw->writing = false;
    sync_pump_unlock(source, rw);
}

enum { ONCE_IDLE, ONCE_RUNNING, ONCE_DONE };

void keel_once_init(keel_once_t* once) { once->state = ONCE_IDLE; }

static bool once_apply(sync_waiter_t* waiter, keel_wait_outcome_t* outcome) {
    (void)outcome;
    keel_once_t* once = (keel_once_t*)waiter->owner;
    if (once->state == ONCE_RUNNING) return false;
    if (once->state == ONCE_IDLE) {
        once->state = ONCE_RUNNING;
        *(bool*)waiter->data = true;
    }
    return true;
}

keel_wait_status_t keel_once_call(keel_once_t* once, keel_once_init_fn init, void* arg,
                                keel_cancel_state_t* cancel, int64_t deadline_ns) {
    sync_source_t* source = source_for(once);
    bool leader = false;
    keel_wait_status_t status = sync_wait(source, once, once_apply, &leader, cancel, deadline_ns);
    if (status != KEEL_WAIT_OK || !leader) return status;
    bool initialized = init && init(arg);
    keel_os_mutex_lock(&source->gate);
    once->state = initialized ? ONCE_DONE : ONCE_IDLE;
    sync_pump_unlock(source, once);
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

static void flight_cache(keel_singleflight_t* sf, int64_t key, int64_t value) {
    if (sf->count < sizeof(sf->entries) / sizeof(sf->entries[0])) {
        sf->entries[sf->count++] = (keel_singleflight_entry_t){key, value, true, 1};
    }
}

static bool flight_apply(sync_waiter_t* waiter, keel_wait_outcome_t* outcome) {
    (void)outcome;
    flight_call_t* call = waiter->data;
    flight_entry_t* own = &call->entry;
    keel_singleflight_t* flight = own->flight;
    if (own->cache) {
        for (size_t i = 0; i < flight->count; ++i) {
            keel_singleflight_entry_t* entry = &flight->entries[i];
            if (entry->key == own->key && entry->ready) {
                ++entry->calls;
                own->value = entry->value;
                call->shared = true;
                return true;
            }
        }
    }
    for (const flight_entry_t* entry = waiter->source->flights; entry; entry = entry->next) {
        if (entry->flight != flight || entry->key != own->key) continue;
        if (!entry->ready) return false;
        own->value = entry->value;
        call->shared = true;
        if (own->cache) flight_cache(flight, own->key, own->value);
        return true;
    }
    own->next = waiter->source->flights;
    waiter->source->flights = own;
    return true;
}

static keel_wait_status_t flight_execute(keel_singleflight_t* sf, int64_t key, keel_sf_loader_fn loader,
                                        void* ctx, bool cache, int64_t* out, bool* shared,
                                        keel_cancel_state_t* cancel, int64_t deadline_ns) {
    sync_source_t* source = source_for(sf);
    flight_call_t call = {.entry = {.flight = sf, .key = key, .cache = cache}};
    keel_wait_status_t status = sync_wait(source, sf, flight_apply, &call, cancel, deadline_ns);
    if (status != KEEL_WAIT_OK) return status;
    if (!call.shared) {
        int64_t value = loader ? loader(key, ctx) : 0;
        keel_os_mutex_lock(&source->gate);
        call.entry.value = value;
        call.entry.ready = true;
        if (cache) flight_cache(sf, key, value);
        sync_pump_unlock(source, sf);

        keel_os_mutex_lock(&source->gate);
        flight_entry_t** link = &source->flights;
        while (*link != &call.entry) link = &(*link)->next;
        *link = call.entry.next;
        keel_os_mutex_unlock(&source->gate);
    }
    if (out) *out = call.entry.value;
    if (shared) *shared = call.shared;
    return status;
}

void keel_singleflight_init(keel_singleflight_t* sf) { memset(sf, 0, sizeof(*sf)); }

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
    keel_os_mutex_t gate;
    once_map_entry_t* buckets[ONCE_MAP_BUCKETS];
};

keel_once_map_t* keel_once_map_create(void) {
    keel_once_map_t* map = calloc(1, sizeof(*map));
    if (!map) return NULL;
    if (keel_os_mutex_init(&map->gate)) return map;
    free(map);
    return NULL;
}

void keel_once_map_destroy(keel_once_map_t* map) {
    if (!map) return;
    for (size_t i = 0; i < ONCE_MAP_BUCKETS; ++i) {
        once_map_entry_t* entry = map->buckets[i];
        while (entry) {
            once_map_entry_t* next = entry->next;
            free(entry);
            entry = next;
        }
    }
    keel_os_mutex_destroy(&map->gate);
    free(map);
}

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
    uint64_t hash = (uint64_t)key;
    size_t bucket = (hash ^ (hash >> 32)) % ONCE_MAP_BUCKETS;
    if (keel_task_is_canceled()) return KEEL_SYNC_WAIT_CANCELED;
    keel_os_mutex_lock(&map->gate);
    once_map_entry_t* entry = map->buckets[bucket];
    while (entry && entry->key != key) entry = entry->next;
    if (!entry) {
        entry = malloc(sizeof(*entry));
        if (entry) {
            *entry = (once_map_entry_t){.next = map->buckets[bucket], .key = key};
            keel_once_init(&entry->once);
            map->buckets[bucket] = entry;
        }
    }
    if (entry) ++entry->users;
    keel_os_mutex_unlock(&map->gate);
    if (!entry) return KEEL_SYNC_WAIT_CLOSED;
    once_map_load_t load = {.entry = entry, .load = loader, .ctx = ctx};
    keel_wait_status_t status = keel_once_call(&entry->once, once_map_load, &load, cancel, deadline_ns);
    keel_os_mutex_lock(&map->gate);
    if (status == KEEL_WAIT_OK) {
        if (out) *out = entry->value;
        entry->cached = true;
    }
    if (--entry->users == 0 && !entry->cached) {
        once_map_entry_t** link = &map->buckets[bucket];
        while (*link != entry) link = &(*link)->next;
        *link = entry->next;
        free(entry);
    }
    keel_os_mutex_unlock(&map->gate);
    return status;
}

void keel_cancel_source_init(keel_cancel_source_t* src) {
    keel_cancel_init(&src->state, NULL, 0);
}
void keel_cancel_source_cancel(keel_cancel_source_t* src) {
    keel_cancel_trigger(&src->state);
}
keel_cancel_state_t* keel_cancel_source_token(keel_cancel_source_t* src) {
    return &src->state;
}

void keel_task_scope_group_init(keel_task_scope_group_t* grp, keel_cancel_state_t* parent, int64_t deadline_ns) {
    memset(grp, 0, sizeof(*grp));
    keel_cancel_init(&grp->root_cancel, parent, deadline_ns);
}

static bool scope_deadline_expired(int64_t deadline_ns) {
    return deadline_ns > 0 && keel_monotonic_now_ns() >= (uint64_t)deadline_ns;
}

int keel_task_scope_spawn(keel_task_scope_group_t* grp, keel_scoped_task_fn fn, void* arg) {
    if (!grp || grp->task_count >= KEEL_SCOPE_MAX_TASKS ||
        scope_deadline_expired(grp->root_cancel.deadline_ns)) return -1;
    int idx = (int)grp->task_count++;
    keel_scoped_task_t* t = &grp->tasks[idx];
    memset(t, 0, sizeof(*t));
    t->fn = fn;
    t->arg = arg;
    keel_cancel_init(&t->cancel, &grp->root_cancel, grp->root_cancel.deadline_ns);
    return idx;
}

int keel_task_scope_join_all(keel_task_scope_group_t* grp) {
    for (size_t i = 0; i < grp->task_count; ++i) {
        keel_scoped_task_t* t = &grp->tasks[i];
        int rc = t->fn(&t->cancel, t->arg, &t->result);
        t->status = rc;
        t->finished = true;
        if (rc > 0) {
            grp->error_count++;
            if (grp->first_error == 0) grp->first_error = rc;
            if (!grp->fail_fast_triggered) {
                grp->fail_fast_triggered = true;
                keel_cancel_trigger(&grp->root_cancel);  // Immediate Fail-Fast broadcast to siblings!
            }
        }
    }
    return grp->first_error;
}

int keel_task_scope_race(keel_task_scope_group_t* grp, size_t* winner_idx, int64_t* winner_val) {
    bool won = false;
    for (size_t i = 0; i < grp->task_count; ++i) {
        keel_scoped_task_t* t = &grp->tasks[i];
        int rc = t->fn(&t->cancel, t->arg, &t->result);
        t->status = rc;
        t->finished = true;
        if (!won && rc == 0) {
            won = true;
            if (winner_idx) *winner_idx = i;
            if (winner_val) *winner_val = t->result;
            keel_cancel_trigger(&grp->root_cancel);  // Cancel losing branches!
        }
    }
    return won ? 0 : (grp->first_error ? grp->first_error : -1);
}

typedef struct {
    sync_source_t drain;
    keel_ws_sched_t* ws;
    keel_local_sched_t* local;
    keel_cancel_state_t cancel;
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
    keel_cancel_init(&group->cancel, parent, deadline_ns);
    return true;
}

keel_cancel_state_t* keel_cancel_current(void) {
    return keel_task_io_cancel();
}

static void task_group_release(task_group_t* group) {
    sync_source_t* source = &group->drain;
    keel_os_mutex_lock(&source->gate);
    --group->active;
    if (!group->active && group->closing) sync_pump_unlock(source, group);
    else keel_os_mutex_unlock(&source->gate);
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
    frame->cancel_state = &group->cancel;
    frame->deadline_ns = group->cancel.deadline_ns > 0 ? (uint64_t)group->cancel.deadline_ns : 0;
    if (group->detached) {
        /* The adopter's scoped allocator and domain may end before this task. */
        frame->mem_mgr = NULL;
        frame->domain = NULL;
    }

    if (group->sticky_children) {
        cancel_attach(&child->task_cancellation, &group->cancel, NULL, group_cancel_child,
                      keel_task_current_exec());
    }
    int64_t result = 0;
    int status = child->fn(&group->cancel, child->arg, &result);
    if (group->sticky_children) cancel_detach(&child->task_cancellation);
    if (status && !group->detached) {
        keel_os_mutex_lock(&group->drain.gate);
        bool fail_fast = status > 0 && !group->first_error;
        if (fail_fast) {
            group->first_error = status;
            group->closing = true;
        }
        if (status < 0) group->canceled_child = true;
        keel_os_mutex_unlock(&group->drain.gate);
        if (fail_fast) keel_cancel_trigger(&group->cancel);
    }
    frame->cancel_state = NULL;
    frame->deadline_ns = 0;

    /* Install only at the terminal return. The scheduler invokes this
     * once, on its own stack, after this child has left its stack. */
    keel_carrier_set_switch_observer(group_child_exited, child);
}

static keel_spawn_err_t task_group_spawn(task_group_t* group, keel_scoped_task_fn fn, void* arg) {
    keel_os_mutex_lock(&group->drain.gate);
    if (group->closing || scope_deadline_expired(group->cancel.deadline_ns) ||
        keel_cancel_is_canceled(&group->cancel)) {
        keel_os_mutex_unlock(&group->drain.gate);
        return KEEL_SPAWN_SHUTTING_DOWN;
    }
    if (group->limit && group->active >= group->limit) {
        keel_os_mutex_unlock(&group->drain.gate);
        return KEEL_SPAWN_OVERLOADED;
    }
    ++group->active;
    keel_os_mutex_unlock(&group->drain.gate);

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

static bool task_group_drained(sync_waiter_t* waiter, keel_wait_outcome_t* outcome) {
    (void)outcome;
    const task_group_t* group = waiter->owner;
    return !group->active;
}

static void task_group_close(task_group_t* group) {
    keel_os_mutex_lock(&group->drain.gate);
    group->closing = true;
    keel_os_mutex_unlock(&group->drain.gate);
}

static void task_group_wait(task_group_t* group) {
    sync_waiter_t waiter = {
        .source = &group->drain, .owner = group, .apply = task_group_drained,
        .arm = KEEL_WAIT_NO_ARM,
    };
    waiter.node = &waiter.embedded;
    sync_limits_t limits = {.uninterruptible = true};
    if (sync_wait_blocking(&waiter, limits, sync_register, false, NULL) != KEEL_WAIT_OK) abort();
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
    return task_group_spawn(&scope->group, fn, arg);
}

void keel_vscope_cancel(keel_vscope_t* scope) {
    keel_cancel_trigger(&scope->group.cancel);
}

void keel_vthread_scope_record_error(int64_t handle, int64_t error, bool fail_fast) {
    keel_vscope_t* scope = (keel_vscope_t*)(intptr_t)handle;
    task_group_t* group = &scope->group;
    keel_os_mutex_lock(&group->drain.gate);
    if (group->last_failure) keel_cold_err_link_cause(group->last_failure, error);
    else group->first_failure = error;
    group->last_failure = error;
    group->has_failure = true;
    bool cancel = fail_fast && !group->failed_fast;
    if (cancel) {
        group->failed_fast = true;
        group->closing = true;
    }
    keel_os_mutex_unlock(&group->drain.gate);
    if (cancel) keel_cancel_trigger(&group->cancel);
}

int keel_vscope_join(keel_vscope_t* scope) {
    task_group_t* group = &scope->group;
    task_group_close(group);
    int64_t deadline = group->cancel.deadline_ns;
    keel_wait_status_t status = sync_wait(&group->drain, group, task_group_drained, NULL, NULL, deadline);
    if (status == KEEL_SYNC_WAIT_TIMED_OUT || status == KEEL_SYNC_WAIT_CANCELED) {
        keel_cancel_trigger(&group->cancel);
        task_group_wait(group);
    } else if (status != KEEL_WAIT_OK) {
        abort();
    }
    if (group->first_error) return group->first_error;
    if (group->has_failure) return 1;
    if (group->canceled_child || keel_cancel_is_canceled(&group->cancel)) return -1;
    return 0;
}

int64_t keel_vthread_scope_join_error(int64_t handle) {
    keel_vscope_t* scope = (keel_vscope_t*)(intptr_t)handle;
    int status = keel_vscope_join(scope);
    task_group_t* group = &scope->group;
    keel_os_mutex_lock(&group->drain.gate);
    keel_cold_err_t first = group->first_failure;
    keel_cold_err_t last = group->last_failure;
    group->first_failure = group->last_failure = 0;
    keel_os_mutex_unlock(&group->drain.gate);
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
    keel_cancel_trigger(&group->cancel);
    task_group_wait(group);
    for (keel_cold_err_t error = group->first_failure; error;) {
        keel_cold_err_t next = keel_cold_err_next_cause(error);
        keel_cold_err_free(error);
        error = next;
    }
    keel_os_mutex_destroy(&group->drain.gate);
    free(scope);
}

static void task_scope_guard_cleanup(void* ctx, keel_cleanup_reason_t reason) {
    keel_task_scope_guard_t* guard = ctx;
    keel_vscope_t* scope = guard->scope;
    if (reason != KEEL_CLEANUP_NORMAL) keel_vscope_cancel(scope);
    guard->result = keel_vscope_join(scope);
    keel_os_mutex_destroy(&scope->group.drain.gate);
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

static keel_vsupervisor_t* vsupervisor_create(keel_ws_sched_t* ws, keel_local_sched_t* local,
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

keel_vsupervisor_t* keel_vsupervisor_create_ws(keel_ws_sched_t* sched, size_t max_detached) {
    return vsupervisor_create(sched, NULL, max_detached);
}

keel_vsupervisor_t* keel_vsupervisor_create_local(keel_local_sched_t* sched, size_t max_detached) {
    return vsupervisor_create(NULL, sched, max_detached);
}

keel_spawn_err_t keel_vsupervisor_adopt(keel_vsupervisor_t* supervisor,
                                       keel_scoped_task_fn fn, void* arg) {
    if (!supervisor) return KEEL_SPAWN_SHUTTING_DOWN;
    return task_group_spawn(&supervisor->group, fn, arg);
}

void keel_vsupervisor_stop(keel_vsupervisor_t* supervisor) {
    task_group_t* group = &supervisor->group;
    task_group_close(group);
    keel_cancel_trigger(&group->cancel);
}

void keel_vsupervisor_drain(keel_vsupervisor_t* supervisor) {
    keel_vsupervisor_stop(supervisor);
    task_group_wait(&supervisor->group);
}

void keel_vsupervisor_destroy(keel_vsupervisor_t* supervisor) {
    if (!supervisor) return;
    keel_vsupervisor_drain(supervisor);
    keel_os_mutex_destroy(&supervisor->group.drain.gate);
    free(supervisor);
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

static bool shared_lock_poisoned(const _Atomic bool* poisoned, const _Atomic bool* trap_on_poison) {
    if (!atomic_load_explicit(poisoned, memory_order_acquire)) return false;
    if (atomic_load_explicit(trap_on_poison, memory_order_relaxed)) {
        keel_trap_with_kind(KEEL_TRAP_KIND_POISONED_LOCK, "acquisition of a poisoned shared lock");
    }
    return true;
}

static bool shared_exclusive_acquire(_Atomic int32_t* state, int32_t held,
                                     const _Atomic bool* poisoned, const _Atomic bool* trap_on_poison) {
    for (;;) {
        if (shared_lock_poisoned(poisoned, trap_on_poison)) return false;
        int32_t expected = 0;
        /* Yield only on real contention. A spurious CAS failure would add
         * a coroutine yield and change deterministic replay. */
        if (atomic_compare_exchange_strong_explicit(state, &expected, held, memory_order_acquire,
                                                    memory_order_relaxed)) {
            if (!atomic_load_explicit(poisoned, memory_order_acquire)) return true;
            atomic_store_explicit(state, 0, memory_order_release);
            (void)shared_lock_poisoned(poisoned, trap_on_poison);
            return false;
        }
        if (keel_task_is_canceled()) return false;
        if (keel_carrier_is_coroutine()) keel_coro_yield();
        else keel_wait_spin_yield();
    }
}

static void shared_exclusive_release(_Atomic int32_t* state, _Atomic bool* poisoned,
                                     _Atomic bool* trap_on_poison, keel_cleanup_reason_t reason) {
    if (reason == KEEL_CLEANUP_TRAP) {
        atomic_store_explicit(trap_on_poison, true, memory_order_relaxed);
        atomic_store_explicit(poisoned, true, memory_order_release);
    }
    keel_rt_exit_shared_write_lock();
    atomic_store_explicit(state, 0, memory_order_release);
}

static void mutex_cleanup(void* ctx, keel_cleanup_reason_t reason) {
    keel_mutex_t* m = ctx;
    shared_exclusive_release(&m->locked, &m->poisoned, &m->trap_on_poison, reason);
}

void keel_mutex_init(keel_mutex_t* m) {
    atomic_init(&m->locked, 0);
    atomic_init(&m->poisoned, false);
    atomic_init(&m->trap_on_poison, false);
    m->cleanup = (keel_cleanup_node_t){0};
}

bool keel_mutex_lock(keel_mutex_t* m) {
    if (!shared_exclusive_acquire(&m->locked, 1, &m->poisoned, &m->trap_on_poison)) return false;
    keel_rt_enter_shared_write_lock();
    keel_cleanup_push(&m->cleanup, KEEL_CLEANUP_KIND_LOCK_POISON, mutex_cleanup, m);
    return true;
}

void keel_mutex_unlock(keel_mutex_t* m) {
    keel_cleanup_remove(&m->cleanup);
    mutex_cleanup(m, keel_trap_unwinding() ? KEEL_CLEANUP_TRAP : KEEL_CLEANUP_NORMAL);
}

void keel_mutex_mark_poisoned(keel_mutex_t* m) {
    atomic_store_explicit(&m->poisoned, true, memory_order_release);
    if (keel_cleanup_try_remove(&m->cleanup)) {
        mutex_cleanup(m, keel_trap_unwinding() ? KEEL_CLEANUP_TRAP : KEEL_CLEANUP_NORMAL);
    }
}

static void rwlock_write_cleanup(void* ctx, keel_cleanup_reason_t reason) {
    keel_rwlock_t* rw = ctx;
    shared_exclusive_release(&rw->state, &rw->poisoned, &rw->trap_on_poison, reason);
}

void keel_rwlock_init(keel_rwlock_t* rw) {
    atomic_init(&rw->state, 0);
    atomic_init(&rw->poisoned, false);
    atomic_init(&rw->trap_on_poison, false);
    rw->cleanup = (keel_cleanup_node_t){0};
}

bool keel_rwlock_read_lock(keel_rwlock_t* rw) {
    for (;;) {
        if (shared_lock_poisoned(&rw->poisoned, &rw->trap_on_poison)) return false;
        int32_t state = atomic_load_explicit(&rw->state, memory_order_relaxed);
        if (state >= 0 && state < INT32_MAX &&
            atomic_compare_exchange_weak_explicit(&rw->state, &state, state + 1,
                                                  memory_order_acquire, memory_order_relaxed)) {
            if (!atomic_load_explicit(&rw->poisoned, memory_order_acquire)) return true;
            keel_rwlock_read_unlock(rw);
            (void)shared_lock_poisoned(&rw->poisoned, &rw->trap_on_poison);
            return false;
        }
        if (keel_task_is_canceled()) return false;
        if (keel_carrier_is_coroutine()) keel_coro_yield();
        else keel_wait_spin_yield();
    }
}

void keel_rwlock_read_unlock(keel_rwlock_t* rw) {
    atomic_fetch_sub_explicit(&rw->state, 1, memory_order_release);
}

bool keel_rwlock_write_lock(keel_rwlock_t* rw) {
    if (!shared_exclusive_acquire(&rw->state, -1, &rw->poisoned, &rw->trap_on_poison)) return false;
    keel_rt_enter_shared_write_lock();
    keel_cleanup_push(&rw->cleanup, KEEL_CLEANUP_KIND_LOCK_POISON, rwlock_write_cleanup, rw);
    return true;
}

void keel_rwlock_write_unlock(keel_rwlock_t* rw) {
    keel_cleanup_remove(&rw->cleanup);
    rwlock_write_cleanup(rw, keel_trap_unwinding() ? KEEL_CLEANUP_TRAP : KEEL_CLEANUP_NORMAL);
}

void keel_rwlock_mark_poisoned(keel_rwlock_t* rw) {
    atomic_store_explicit(&rw->poisoned, true, memory_order_release);
    if (keel_cleanup_try_remove(&rw->cleanup)) {
        rwlock_write_cleanup(rw, keel_trap_unwinding() ? KEEL_CLEANUP_TRAP : KEEL_CLEANUP_NORMAL);
    }
}
