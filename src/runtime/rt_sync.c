#include "keel/runtime/rt_conc.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_keel_abi.h"

#include <stdlib.h>
#include <string.h>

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
                          keel_cancel_notify_fn notify, void* arg) {
    *sub = (keel_cancel_subscription_t){.state = state, .notify = notify, .arg = arg};
    if (!state) return false;
    sync_ensure_init();
    keel_os_mutex_lock(&cancel_gate);
    bool canceled = cancel_is_set_locked(state);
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

void keel_cancel_trigger(keel_cancel_state_t* cs) {
    if (!cs) return;
    sync_ensure_init();
    keel_os_mutex_lock(&cancel_gate);
    if (cs->canceled) {
        keel_os_mutex_unlock(&cancel_gate);
        return;
    }
    cs->canceled = true;
    keel_wait_queue_t legacy_waiters = cs->waiters;
    keel_wait_queue_init(&cs->waiters);
    keel_cancel_subscription_t* pending = NULL;
    for (keel_cancel_subscription_t* sub = subscriptions; sub;) {
        keel_cancel_subscription_t* next = sub->next;
        if (cancel_is_set_locked(sub->state)) {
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
    if (cancel_attach(sub, cs, notify, arg)) return sub;
    free(sub);
    return NULL;
}

void keel_cancel_unsubscribe(keel_cancel_subscription_t* sub) {
    if (!sub) return;
    cancel_detach(sub);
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
    keel_wait_op_t op;
    uint64_t deadline;
    size_t deadline_arm;
} sync_request_t;

typedef struct {
    sync_request_t* request;
    size_t arm;
    keel_cancel_subscription_t subscription;
} sync_cancellation_t;

typedef struct sync_waiter sync_waiter_t;
/* Test readiness and commit under the resource lock and the operation gate.
 * A false return must leave the predicate and caller outputs untouched. */
typedef bool (*sync_apply_fn)(sync_waiter_t*, keel_wait_outcome_t*);
struct sync_waiter {
    keel_carrier_wait_node_t node;
    sync_source_t* source;
    const void* owner;
    sync_apply_fn apply;
    void* data;
};

static void sync_cancel(void* arg) {
    sync_cancellation_t* cancel = arg;
    keel_wait_op_try_complete(&cancel->request->op, KEEL_WAIT_CANCELED, cancel->arm, 0);
}

static void sync_subscribe(sync_cancellation_t* reg, sync_request_t* request,
                           size_t arm, keel_cancel_state_t* cancel) {
    reg->request = request;
    reg->arm = arm;
    cancel_attach(&reg->subscription, cancel, sync_cancel, reg);
}

static void sync_unsubscribe(sync_cancellation_t* reg) {
    if (reg->subscription.state) cancel_detach(&reg->subscription);
}

static void sync_add_deadline(sync_request_t* request, int64_t deadline, size_t arm) {
    if (deadline > 0 && (!request->deadline || (uint64_t)deadline < request->deadline)) {
        request->deadline = (uint64_t)deadline;
        request->deadline_arm = arm;
    }
}

static void sync_expire(sync_request_t* request) {
    if (request->deadline && keel_monotonic_now_ns() >= request->deadline) {
        keel_wait_op_try_complete(&request->op, KEEL_WAIT_TIMED_OUT, request->deadline_arm, 0);
    }
}

static void sync_notify(keel_carrier_waker_t notification) {
    keel_waker_wake(notification);
    keel_waker_release(notification);
}

static void sync_waiter_init(sync_waiter_t* w, sync_request_t* request, size_t arm,
                             sync_source_t* source, const void* owner,
                             sync_apply_fn apply, void* data) {
    *w = (sync_waiter_t){
        .node = {.op = &request->op, .arm_index = arm},
        .source = source, .owner = owner, .apply = apply, .data = data,
    };
}

static keel_carrier_waker_t sync_claim_ready(sync_waiter_t* waiter, bool* retired) {
    keel_wait_op_t* op = waiter->node.op;
    keel_carrier_waker_t notification = {0};
    keel_os_mutex_lock(&op->gate);
    if (op->outcome == KEEL_WAIT_PENDING) {
        sync_request_t* request = (sync_request_t*)op; /* op is the first member */
        keel_wait_outcome_t outcome = KEEL_WAIT_COMPLETED;
        if (request->deadline && keel_monotonic_now_ns() >= request->deadline) {
            notification = keel_wait_op_claim_locked(op, KEEL_WAIT_TIMED_OUT,
                                                      request->deadline_arm, 0);
        } else if (waiter->apply(waiter, &outcome)) {
            notification = keel_wait_op_claim_locked(op, outcome, waiter->node.arm_index, 0);
        }
    }
    *retired = op->outcome != KEEL_WAIT_PENDING;
    keel_os_mutex_unlock(&op->gate);
    return notification;
}

/* Drop the source lock before delivering retained notifications. If a bounded
 * channel transfer changes the opposite predicate, scan again to a fixed
 * point. Each repeat retires at least one intrusive node. */
static void sync_pump_unlock(sync_source_t* source, const void* owner, bool repeat) {
    for (;;) {
        keel_carrier_waker_t notifications[16];
        size_t count = 0;
        bool again;
        do {
            again = false;
            for (keel_carrier_wait_node_t* node = source->queue.head;
                 node && count < sizeof(notifications) / sizeof(notifications[0]);) {
                keel_carrier_wait_node_t* next = node->next;
                sync_waiter_t* waiter = (sync_waiter_t*)node;
                if (waiter->owner == owner) {
                    bool retired;
                    keel_carrier_waker_t notification = sync_claim_ready(waiter, &retired);
                    if (retired) keel_carrier_wait_queue_remove(&source->queue, node);
                    if (notification.target) {
                        notifications[count++] = notification;
                        again = repeat;
                    }
                }
                node = next;
            }
        } while (again && count < sizeof(notifications) / sizeof(notifications[0]));
        keel_os_mutex_unlock(&source->gate);
        for (size_t i = 0; i < count; ++i) sync_notify(notifications[i]);
        if (count < sizeof(notifications) / sizeof(notifications[0])) return;
        keel_os_mutex_lock(&source->gate);
    }
}

static void sync_register(sync_waiter_t* waiter, bool repeat) {
    sync_source_t* source = waiter->source;
    keel_os_mutex_lock(&source->gate);
    keel_carrier_wait_queue_push(&source->queue, &waiter->node);
    sync_pump_unlock(source, waiter->owner, repeat);
}

static void sync_unregister(sync_waiter_t* waiter) {
    sync_source_t* source = waiter->source;
    keel_os_mutex_lock(&source->gate);
    keel_carrier_wait_queue_remove(&source->queue, &waiter->node);
    keel_os_mutex_unlock(&source->gate);
}

static keel_wait_status_t sync_wait(sync_source_t* source, const void* owner,
                                    sync_apply_fn apply, void* data, bool repeat,
                                    keel_cancel_state_t* cancel, int64_t deadline) {
    sync_request_t request = {.deadline_arm = KEEL_WAIT_NO_ARM};
    if (!keel_wait_op_init(&request.op)) return KEEL_SYNC_WAIT_CLOSED;
    sync_add_deadline(&request, deadline, KEEL_WAIT_NO_ARM);
    if (cancel) sync_add_deadline(&request, cancel->deadline_ns, KEEL_WAIT_NO_ARM);
    sync_cancellation_t registration;
    sync_subscribe(&registration, &request, KEEL_WAIT_NO_ARM, cancel);
    sync_expire(&request);
    sync_waiter_t waiter;
    sync_waiter_init(&waiter, &request, KEEL_WAIT_NO_ARM, source, owner, apply, data);
    sync_register(&waiter, repeat);
    keel_wait_outcome_t outcome = keel_wait_op_park(&request.op, request.deadline);
    sync_unregister(&waiter);
    sync_unsubscribe(&registration);
    keel_wait_op_destroy(&request.op);
    return (keel_wait_status_t)outcome;
}

struct keel_mpmc_chan {
    sync_source_t source;
    size_t capacity;
    size_t head;
    size_t tail;
    size_t count;
    bool closed;
    int64_t buffer[];
};

typedef struct {
    bool send;
    int64_t value;
    int64_t* out;
} channel_transfer_t;

static bool channel_try_transfer(keel_mpmc_chan_t* ch, channel_transfer_t* transfer) {
    if (transfer->send) {
        if (ch->closed || ch->count == ch->capacity) return false;
        ch->buffer[ch->tail] = transfer->value;
        ch->tail = (ch->tail + 1) % ch->capacity;
        ++ch->count;
    } else {
        if (!ch->count) return false;
        if (transfer->out) *transfer->out = ch->buffer[ch->head];
        ch->head = (ch->head + 1) % ch->capacity;
        --ch->count;
    }
    return true;
}

static bool channel_apply(sync_waiter_t* waiter, keel_wait_outcome_t* outcome) {
    keel_mpmc_chan_t* ch = (keel_mpmc_chan_t*)waiter->owner;
    if (channel_try_transfer(ch, waiter->data)) return true;
    if (!ch->closed) return false;
    *outcome = KEEL_WAIT_CLOSED;
    return true;
}

keel_mpmc_chan_t* keel_mpmc_chan_create(size_t capacity) {
    if (!capacity || capacity > (SIZE_MAX - sizeof(keel_mpmc_chan_t)) / sizeof(int64_t)) {
        return NULL;
    }
    keel_mpmc_chan_t* ch = calloc(1, sizeof(*ch) + capacity * sizeof(int64_t));
    if (!ch) return NULL;
    if (!source_init(&ch->source)) {
        free(ch);
        return NULL;
    }
    ch->capacity = capacity;
    return ch;
}

void keel_mpmc_chan_close(keel_mpmc_chan_t* ch) {
    keel_os_mutex_lock(&ch->source.gate);
    ch->closed = true;
    sync_pump_unlock(&ch->source, ch, true);
}

void keel_mpmc_chan_destroy(keel_mpmc_chan_t* ch) {
    if (!ch) return;
    keel_os_mutex_destroy(&ch->source.gate);
    free(ch);
}

static bool channel_try(keel_mpmc_chan_t* ch, channel_transfer_t* transfer) {
    keel_os_mutex_lock(&ch->source.gate);
    bool transferred = channel_try_transfer(ch, transfer);
    if (transferred) sync_pump_unlock(&ch->source, ch, true);
    else keel_os_mutex_unlock(&ch->source.gate);
    return transferred;
}

bool keel_mpmc_chan_try_send(keel_mpmc_chan_t* ch, int64_t value) {
    return channel_try(ch, &(channel_transfer_t){.send = true, .value = value});
}

bool keel_mpmc_chan_try_recv(keel_mpmc_chan_t* ch, int64_t* out) {
    return channel_try(ch, &(channel_transfer_t){.out = out});
}

keel_wait_status_t keel_mpmc_chan_send_wait(keel_mpmc_chan_t* ch, int64_t value,
                                          keel_cancel_state_t* cancel, int64_t deadline_ns) {
    channel_transfer_t transfer = {.send = true, .value = value};
    return sync_wait(&ch->source, ch, channel_apply, &transfer, true, cancel, deadline_ns);
}

keel_wait_status_t keel_mpmc_chan_recv_wait(keel_mpmc_chan_t* ch, int64_t* out,
                                          keel_cancel_state_t* cancel, int64_t deadline_ns) {
    channel_transfer_t transfer = {.out = out};
    return sync_wait(&ch->source, ch, channel_apply, &transfer, true, cancel, deadline_ns);
}

static keel_wait_queue_t legacy_take_waiters(keel_wait_queue_t* waiters) {
    keel_wait_queue_t queue = *waiters;
    keel_wait_queue_init(waiters);
    return queue;
}

static void sync_publish_unlock(sync_source_t* source, const void* owner,
                                 keel_wait_queue_t* legacy_waiters) {
    keel_wait_queue_t legacy = legacy_take_waiters(legacy_waiters);
    sync_pump_unlock(source, owner, false);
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
    return sync_wait(source_for(ch), ch, oneshot_apply, out, false, cancel, deadline_ns);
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
    return sync_wait(source_for(ch), ch, watch_apply, &receive, false, cancel, deadline_ns);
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
    keel_wait_status_t status = sync_wait(source_for(ch), ch, broadcast_apply, &receive,
                                         false, cancel, deadline_ns);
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
    return sync_wait(source_for(c), c, completion_apply, NULL, false, cancel, deadline_ns);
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

static void select_init_channel(select_registration_t* reg, sync_request_t* request,
                                const keel_select_arm_t* arm, size_t index) {
    keel_mpmc_chan_t* ch;
    if (arm->kind == KEEL_SELECT_SEND) {
        ch = arm->as.send.channel;
        reg->transfer = (channel_transfer_t){.send = true, .value = arm->as.send.value};
    } else {
        ch = arm->as.recv.channel;
        reg->transfer = (channel_transfer_t){.out = arm->as.recv.out};
    }
    sync_waiter_init(&reg->waiter, request, index, &ch->source, ch, channel_apply, &reg->transfer);
}

/* Native select tests entry readiness in source order before arming live
 * notifications. Channel readiness and mutation share the one operation gate. */
static bool select_claim_initial(sync_request_t* request, const keel_select_arm_t* arms,
                                 size_t count, int64_t origin, keel_cancel_state_t* cancel,
                                 size_t cancel_arm, int64_t cancel_deadline) {
    bool canceled = keel_cancel_is_canceled(cancel);
    bool cancel_expired = cancel_deadline > 0 && cancel_deadline <= origin;
    keel_wait_outcome_t cancel_outcome = canceled ? KEEL_WAIT_CANCELED : KEEL_WAIT_TIMED_OUT;
    if ((canceled || cancel_expired) && cancel_arm == KEEL_WAIT_NO_ARM) {
        return keel_wait_op_try_complete(&request->op, cancel_outcome, cancel_arm, 0);
    }
    for (size_t i = 0; i < count; ++i) {
        const keel_select_arm_t* arm = &arms[i];
        if (i == cancel_arm && (canceled || cancel_expired)) {
            return keel_wait_op_try_complete(&request->op, cancel_outcome, i, 0);
        }
        if (arm->kind == KEEL_SELECT_DEADLINE && arm->as.deadline_ns <= origin) {
            return keel_wait_op_try_complete(&request->op, KEEL_WAIT_TIMED_OUT, i, 0);
        }
        if (arm->kind == KEEL_SELECT_SEND || arm->kind == KEEL_SELECT_RECV) {
            select_registration_t reg;
            select_init_channel(&reg, request, arm, i);
            sync_source_t* source = reg.waiter.source;
            keel_os_mutex_lock(&source->gate);
            bool won;
            keel_carrier_waker_t notification = sync_claim_ready(&reg.waiter, &won);
            if (won) {
                sync_pump_unlock(source, reg.waiter.owner, true);
                sync_notify(notification);
                return true;
            }
            keel_os_mutex_unlock(&source->gate);
        }
    }
    return false;
}

keel_wait_status_t keel_select_wait(const keel_select_arm_t* arms, size_t count,
                                   keel_cancel_state_t* cancel, int64_t deadline_ns,
                                   size_t* winner) {
    if (winner) *winner = KEEL_SELECT_NO_ARM;
    bool ordered = count && arms[0].kind == KEEL_SELECT_ABI_ORDERED;
    int64_t origin = ordered ? arms[0].as.deadline_ns : 0;
    if (ordered) {
        ++arms;
        --count;
    }
    select_registration_t local[8];
    select_registration_t* registrations = local;
    if (count > sizeof(local) / sizeof(local[0])) {
        if (count > SIZE_MAX / sizeof(*registrations)) return KEEL_SYNC_WAIT_CLOSED;
        registrations = malloc(count * sizeof(*registrations));
        if (!registrations) return KEEL_SYNC_WAIT_CLOSED;
    }
    memset(registrations, 0, count * sizeof(*registrations));

    sync_request_t request = {.deadline_arm = KEEL_WAIT_NO_ARM};
    if (!keel_wait_op_init(&request.op)) {
        if (registrations != local) free(registrations);
        return KEEL_SYNC_WAIT_CLOSED;
    }
    sync_cancellation_t whole_select = {0};
    keel_wait_outcome_t outcome;
    if (ordered) {
        size_t cancel_arm = KEEL_WAIT_NO_ARM;
        for (size_t i = 0; i < count; ++i) {
            if (arms[i].kind == KEEL_SELECT_CANCEL) {
                cancel_arm = i;
                break;
            }
        }
        int64_t cancel_deadline = cancel ? cancel->deadline_ns : 0;
        if (select_claim_initial(&request, arms, count, origin, cancel, cancel_arm, cancel_deadline)) {
            goto finish;
        }
        for (size_t i = 0; i < count; ++i) {
            if (arms[i].kind == KEEL_SELECT_DEADLINE) {
                sync_add_deadline(&request, arms[i].as.deadline_ns, i);
            } else if (i == cancel_arm) {
                sync_add_deadline(&request, cancel_deadline, i);
            }
        }
        sync_add_deadline(&request, deadline_ns, KEEL_WAIT_NO_ARM);
        if (cancel_arm == KEEL_WAIT_NO_ARM) sync_add_deadline(&request, cancel_deadline, cancel_arm);
        sync_subscribe(&whole_select, &request, cancel_arm, cancel);
    } else {
        sync_add_deadline(&request, deadline_ns, KEEL_WAIT_NO_ARM);
        if (cancel) sync_add_deadline(&request, cancel->deadline_ns, KEEL_WAIT_NO_ARM);
        sync_subscribe(&whole_select, &request, KEEL_WAIT_NO_ARM, cancel);
        for (size_t i = 0; i < count; ++i) {
            if (arms[i].kind == KEEL_SELECT_DEADLINE) {
                sync_add_deadline(&request, arms[i].as.deadline_ns, i);
            } else if (arms[i].kind == KEEL_SELECT_CANCEL && arms[i].as.cancel) {
                sync_add_deadline(&request, arms[i].as.cancel->deadline_ns, i);
                sync_subscribe(&registrations[i].cancellation, &request, i, arms[i].as.cancel);
            }
        }
    }
    sync_expire(&request);

    for (size_t i = 0; i < count; ++i) {
        const keel_select_arm_t* arm = &arms[i];
        select_registration_t* reg = &registrations[i];
        switch (arm->kind) {
        case KEEL_SELECT_SEND:
        case KEEL_SELECT_RECV:
            select_init_channel(reg, &request, arm, i);
            sync_register(&reg->waiter, true);
            break;
        case KEEL_SELECT_COMPLETION:
            sync_waiter_init(&reg->waiter, &request, i, source_for(arm->as.completion),
                             arm->as.completion, completion_apply, NULL);
            sync_register(&reg->waiter, false);
            break;
        case KEEL_SELECT_CANCEL:
        case KEEL_SELECT_DEADLINE:
            break;
        default:
            keel_wait_op_try_complete(&request.op, KEEL_WAIT_CLOSED, i, 0);
            break;
        }
    }

finish:
    outcome = keel_wait_op_park(&request.op, request.deadline);
    for (size_t i = 0; i < count; ++i) {
        if (registrations[i].waiter.source) sync_unregister(&registrations[i].waiter);
        sync_unsubscribe(&registrations[i].cancellation);
    }
    sync_unsubscribe(&whole_select);
    if (winner) {
        *winner = request.op.winning_arm;
        if (outcome == KEEL_WAIT_TIMED_OUT && *winner == KEEL_WAIT_NO_ARM) {
            *winner = request.deadline_arm;
        }
    }
    keel_wait_op_destroy(&request.op);
    if (registrations != local) free(registrations);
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
    return sync_wait(source_for(mutex), mutex, comutex_apply, NULL, false, cancel, deadline_ns);
}

void keel_comutex_unlock(keel_comutex_t* mutex) {
    sync_source_t* source = source_for(mutex);
    keel_os_mutex_lock(&source->gate);
    mutex->locked = false;
    sync_pump_unlock(source, mutex, false);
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
    return sync_wait(source_for(s), s, semaphore_apply, NULL, false, cancel, deadline_ns);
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
    sync_pump_unlock(source, s, false);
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
        const sync_waiter_t* waiter = (const sync_waiter_t*)node;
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
    return rw_take(rw, mode, waiter->source, &waiter->node);
}

static keel_wait_status_t rw_wait(keel_upgradable_rwlock_t* rw, rw_acquire_t mode,
                                  keel_cancel_state_t* cancel, int64_t deadline_ns) {
    sync_source_t* source = source_for(rw);
    keel_wait_status_t status = sync_wait(source, rw, rw_apply, &mode, false, cancel, deadline_ns);
    if (status != KEEL_WAIT_OK && (mode == RW_WRITE || mode == RW_UPGRADE)) {
        /* A canceled exclusive waiter may have been holding back readers. */
        keel_os_mutex_lock(&source->gate);
        sync_pump_unlock(source, rw, false);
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
    sync_pump_unlock(source, rw, false);
}

void keel_upgradable_rwlock_upgradable_unlock(keel_upgradable_rwlock_t* rw) {
    sync_source_t* source = source_for(rw);
    keel_os_mutex_lock(&source->gate);
    rw->has_upgrader = false;
    sync_pump_unlock(source, rw, false);
}

void keel_upgradable_rwlock_write_unlock(keel_upgradable_rwlock_t* rw) {
    sync_source_t* source = source_for(rw);
    keel_os_mutex_lock(&source->gate);
    rw->writing = false;
    sync_pump_unlock(source, rw, false);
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
    keel_wait_status_t status = sync_wait(source, once, once_apply, &leader, false, cancel, deadline_ns);
    if (status != KEEL_WAIT_OK || !leader) return status;
    bool initialized = init && init(arg);
    keel_os_mutex_lock(&source->gate);
    once->state = initialized ? ONCE_DONE : ONCE_IDLE;
    sync_pump_unlock(source, once, false);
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
    keel_wait_status_t status = sync_wait(source, sf, flight_apply, &call, false, cancel, deadline_ns);
    if (status != KEEL_WAIT_OK) return status;
    if (!call.shared) {
        int64_t value = loader ? loader(key, ctx) : 0;
        keel_os_mutex_lock(&source->gate);
        call.entry.value = value;
        call.entry.ready = true;
        if (cache) flight_cache(sf, key, value);
        sync_pump_unlock(source, sf, false);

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
    bool closing;
    bool canceled_child;
    int first_error;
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
    return keel_current_frame()->cancel_state;
}

static void task_group_release(task_group_t* group) {
    sync_source_t* source = &group->drain;
    keel_os_mutex_lock(&source->gate);
    --group->active;
    if (!group->active && group->closing) sync_pump_unlock(source, group, false);
    else keel_os_mutex_unlock(&source->gate);
}

static void group_child_exited(void* arg, keel_switch_stage_t stage) {
    if (stage != KEEL_SWITCH_AFTER_RETURN) abort();
    group_child_t* child = arg;
    task_group_t* group = child->group;
    free(child);
    task_group_release(group);
}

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

    int64_t result = 0;
    int status = child->fn(&group->cancel, child->arg, &result);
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
    if (sync_wait(&group->drain, group, task_group_drained, NULL, false, NULL, 0) != KEEL_WAIT_OK) {
        abort();
    }
}

static keel_vscope_t* vscope_create(keel_ws_sched_t* ws, keel_local_sched_t* local,
                                   keel_cancel_state_t* parent, int64_t deadline_ns) {
    keel_vscope_t* scope = calloc(1, sizeof(*scope));
    if (!scope) return NULL;
    if (!parent) parent = keel_cancel_current();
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

int keel_vscope_join(keel_vscope_t* scope) {
    task_group_t* group = &scope->group;
    task_group_close(group);
    int64_t deadline = group->cancel.deadline_ns;
    keel_wait_status_t status = sync_wait(&group->drain, group, task_group_drained, NULL,
                                          false, NULL, deadline);
    if (status == KEEL_SYNC_WAIT_TIMED_OUT) {
        keel_cancel_trigger(&group->cancel);
        task_group_wait(group);
    } else if (status != KEEL_WAIT_OK) {
        abort();
    }
    if (group->first_error) return group->first_error;
    if (group->canceled_child || keel_cancel_is_canceled(&group->cancel)) return -1;
    return 0;
}

void keel_vscope_destroy(keel_vscope_t* scope) {
    if (!scope) return;
    task_group_t* group = &scope->group;
    task_group_close(group);
    keel_cancel_trigger(&group->cancel);
    task_group_wait(group);
    keel_os_mutex_destroy(&group->drain.gate);
    free(scope);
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
