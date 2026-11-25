#include "keel/runtime/rt_conc.h"
#include "keel/runtime/rt_internal.h"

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

void keel_oneshot_i64_init(keel_oneshot_i64_t* ch) { memset(ch, 0, sizeof(*ch)); }

bool keel_oneshot_i64_send(keel_oneshot_i64_t* ch, int64_t val) {
    if (ch->sent || ch->closed) return false;
    ch->value = val;
    ch->sent = true;
    keel_wait_queue_wake_all(&ch->waiters);
    return true;
}

bool keel_oneshot_i64_try_recv(keel_oneshot_i64_t* ch, int64_t* out) {
    if (!ch->sent) return false;
    if (out) *out = ch->value;
    ch->closed = true;
    return true;
}

void keel_watch_i64_init(keel_watch_i64_t* ch, int64_t initial) {
    memset(ch, 0, sizeof(*ch));
    ch->value = initial;
    ch->version = 1;
}

void keel_watch_i64_send(keel_watch_i64_t* ch, int64_t val) {
    ch->value = val;
    ch->version++;
    keel_wait_queue_wake_all(&ch->waiters);
}

bool keel_watch_i64_changed(const keel_watch_i64_t* ch, uint64_t* last_seen_ver, int64_t* out) {
    if (!last_seen_ver || ch->version == *last_seen_ver) return false;
    *last_seen_ver = ch->version;
    if (out) *out = ch->value;
    return true;
}

void keel_broadcast_i64_init(keel_broadcast_i64_t* ch) { memset(ch, 0, sizeof(*ch)); }

void keel_broadcast_i64_send(keel_broadcast_i64_t* ch, int64_t val) {
    ch->ring[ch->head_seq % KEEL_BROADCAST_CAP] = val;
    ch->head_seq++;
    keel_wait_queue_wake_all(&ch->waiters);
}

keel_bcast_status_t keel_broadcast_i64_try_recv(const keel_broadcast_i64_t* ch, uint64_t* cursor, int64_t* out, uint64_t* skipped) {
    if (!cursor || *cursor >= ch->head_seq) return KEEL_BCAST_EMPTY;
    uint64_t oldest = ch->head_seq > KEEL_BROADCAST_CAP ? (ch->head_seq - KEEL_BROADCAST_CAP) : 0;
    if (*cursor < oldest) {
        if (skipped) *skipped = oldest - *cursor;
        *cursor = oldest;
        return KEEL_BCAST_LAGGED;
    }
    if (out) *out = ch->ring[*cursor % KEEL_BROADCAST_CAP];
    (*cursor)++;
    return KEEL_BCAST_OK;
}

void keel_completion_init(keel_completion_t* c) { memset(c, 0, sizeof(*c)); }
void keel_completion_complete(keel_completion_t* c) {
    c->completed = true;
    keel_wait_queue_wake_all(&c->waiters);
}
bool keel_completion_is_done(const keel_completion_t* c) { return c && c->completed; }

void keel_semaphore_init(keel_semaphore_t* s, int64_t permits) {
    memset(s, 0, sizeof(*s));
    s->permits = permits;
}
bool keel_semaphore_try_acquire(keel_semaphore_t* s) {
    if (s->permits <= 0) return false;
    s->permits--;
    return true;
}
void keel_semaphore_release(keel_semaphore_t* s) {
    s->permits++;
    keel_wait_queue_wake_one(&s->waiters);
}

void keel_upgradable_rwlock_init(keel_upgradable_rwlock_t* rw) { memset(rw, 0, sizeof(*rw)); }
bool keel_upgradable_rwlock_try_read(keel_upgradable_rwlock_t* rw) {
    if (rw->poisoned || rw->writing) return false;
    rw->readers++;
    return true;
}
void keel_upgradable_rwlock_read_unlock(keel_upgradable_rwlock_t* rw) {
    if (rw->readers > 0) rw->readers--;
}
bool keel_upgradable_rwlock_try_upgradable(keel_upgradable_rwlock_t* rw) {
    if (rw->poisoned || rw->writing || rw->has_upgrader) return false;
    rw->has_upgrader = true;
    return true;
}
bool keel_upgradable_rwlock_upgrade_to_write(keel_upgradable_rwlock_t* rw) {
    if (rw->poisoned || !rw->has_upgrader || rw->readers > 0) return false;
    rw->has_upgrader = false;
    rw->writing = true;
    return true;
}
void keel_upgradable_rwlock_write_unlock(keel_upgradable_rwlock_t* rw) {
    rw->writing = false;
}

void keel_singleflight_init(keel_singleflight_t* sf) { memset(sf, 0, sizeof(*sf)); }
int64_t keel_singleflight_do(keel_singleflight_t* sf, int64_t key, keel_sf_loader_fn loader, void* ctx, bool* shared) {
    for (size_t i = 0; i < sf->count; ++i) {
        if (sf->entries[i].key == key && sf->entries[i].ready) {
            sf->entries[i].calls++;
            if (shared) *shared = true;
            return sf->entries[i].value;
        }
    }
    int64_t val = loader ? loader(key, ctx) : 0;
    if (sf->count < 32) {
        sf->entries[sf->count++] = (keel_singleflight_entry_t){key, val, true, 1};
    }
    if (shared) *shared = false;
    return val;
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

static void sync_init(void) {
    if (!keel_os_mutex_init(&cancel_gate) || !keel_os_cond_init(&cancel_drained)) abort();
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

int keel_task_scope_spawn(keel_task_scope_group_t* grp, keel_scoped_task_fn fn, void* arg) {
    if (!grp || grp->task_count >= KEEL_SCOPE_MAX_TASKS) return -1;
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
