#include "rt_sched_sysmon.h"
#include "rt_sched_mail.h"

#include <stdlib.h>
#include <string.h>

uint32_t kova_sched_local_victim(uintptr_t nodes, uint32_t count, uint32_t thief, uint32_t fallback);

extern void kova_ws_submit(keel_ws_sched_t*, keel_sl_task_layout_t*, bool);
extern bool kova_execution_ready_snapshot(uintptr_t, KovaExecutionFactsViewV1*);

/* The V1 views and descriptor have frozen sizes. Scope a copy to synchronous
 * submission so neither a scheduler lock nor a reference to the live meter
 * is needed by the callback. Preserve nested submitter context. */
static KEEL_THREAD_LOCAL const KovaExecutionFactsViewV1* submitting;

const KovaExecutionFactsViewV1* kova_sched_policy_facts(void) {
    return submitting;
}

void kova_execution_submit(keel_ws_sched_t* pool, keel_sl_task_layout_t* task, bool wake) {
    KovaExecutionFactsViewV1 snapshot;
    const KovaExecutionFactsViewV1* previous = submitting;
    submitting = pool->ready.policy && kova_execution_ready_snapshot((uintptr_t)task, &snapshot)
        ? &snapshot : NULL;
    kova_ws_submit(pool, task, wake);
    submitting = previous;
}

typedef uint32_t (*selector_t)(uint32_t count, uint32_t fallback);
typedef struct {
    uint32_t kind;
    size_t count;
    const uint32_t* entries;
    selector_t select;
} routing_t;

static uint32_t route_target(void* context, const keel_sched_submit_view_t* view) {
    const routing_t* route = context;
    if (route->kind == 3) return route->select(view->worker_count, view->default_target);
    if (route->kind == 2) return route->entries[view->default_target % route->count];
    return view->default_target;
}

static uint32_t route_victim(void* context, const keel_sched_steal_view_t* view) {
    const routing_t* route = context;
    if (route->kind != 1) return view->default_victim;
    return kova_sched_local_victim((uintptr_t)route->entries, view->worker_count,
                                   view->thief, view->default_victim);
}

typedef struct {
    keel_sched_policy_t policy;
    routing_t route;
} adapter_t;

/* Only the temporary descriptor borrows Kova memory. The installed policy
 * owns the table in the same allocation as the callbacks. */
uintptr_t kova_sched_adapter(uint32_t kind, uintptr_t entries, size_t count, selector_t select) {
    if (!kind || kind > 3 || (kind == 3 ? !select : (!entries || !count))) return 0;
    adapter_t* adapter = malloc(sizeof(*adapter));
    if (!adapter) return 0;
    adapter->route = (routing_t){kind, count, (const uint32_t*)entries, select};
    adapter->policy = (keel_sched_policy_t){
        .abi_version = KEEL_SCHED_POLICY_ABI_VERSION, .struct_size = sizeof(keel_sched_policy_t),
        .context = &adapter->route, .choose_target = route_target, .choose_victim = route_victim,
    };
    return (uintptr_t)adapter;
}

void kova_sched_adapter_release(uintptr_t adapter) { free((void*)adapter); }

static keel_sched_policy_t* copy_adapter(const keel_sched_policy_t* source, size_t workers) {
    const routing_t* route = source->context;
    if ((route->kind == 1 && route->count != workers) ||
        route->count > (SIZE_MAX - sizeof(adapter_t)) / sizeof(uint32_t)) return NULL;
    size_t bytes = route->count * sizeof(uint32_t);
    adapter_t* copy = malloc(sizeof(*copy) + bytes);
    if (!copy) return NULL;
    copy->policy = *source;
    copy->policy.context = &copy->route;
    copy->route = *route;
    if (bytes) memcpy(copy + 1, route->entries, bytes);
    copy->route.entries = (const uint32_t*)(copy + 1);
    return &copy->policy;
}

enum { NORMAL, HIGH, BACKGROUND, DEADLINE, OUTSIDE, CLEANUP };

typedef struct {
    keel_sl_task_layout_t* task;
    uint64_t deadline, sequence;
} edf_entry_t;
_Static_assert(sizeof(edf_entry_t) == 24, "rt.sched.edf.Entry");

typedef struct {
    keel_sl_task_layout_t *head, *tail;
} fifo_t;

struct keel_sched_edf {
    keel_lightlock_t gate;
    _Atomic size_t total;
    edf_entry_t* heap;
    size_t count, capacity, reserved_count, overflow_count, limit;
    uint64_t sequence, storage_version;
    fifo_t queue[3], cleanup, overflow;
    uint32_t urgent, elevated, age, local;
    bool served_outside;
};

void kova_sched_edf_repair(uintptr_t, size_t, size_t);
uint32_t kova_sched_priority_lane(bool, bool, bool, bool, bool, uint32_t, uint32_t, uint32_t, uint32_t);

static void edf_free(keel_sched_edf_t* queues, size_t count) {
    if (!queues) return;
    for (size_t i = 0; i < count; ++i) {
        keel_lightlock_destroy(&queues[i].gate);
        free(queues[i].heap);
    }
    free(queues);
}

static bool edf_init(ready_sched_t* sched) {
    keel_sched_edf_t* queues = calloc(sched->num_workers, sizeof(*queues));
    if (!queues) return false;
    for (size_t i = 0; i < sched->num_workers; ++i) {
        size_t capacity = sched->admission.slots.lanes[KEEL_ADMISSION_NORMAL].limit / sched->num_workers;
        if (capacity < 128) capacity = 128;
        if (capacity > 4096) capacity = 4096;
        size_t limit = sched->admission.slots.lanes[KEEL_ADMISSION_NORMAL].limit;
        queues[i].limit = limit ? limit : SIZE_MAX;
        if (capacity > queues[i].limit) capacity = queues[i].limit;
        queues[i].capacity = capacity;
        queues[i].heap = malloc(capacity * sizeof(edf_entry_t));
        if (!queues[i].heap || !keel_lightlock_init(&queues[i].gate)) {
            free(queues[i].heap);
            edf_free(queues, i);
            return false;
        }
    }
    sched->edf = queues;
    return true;
}

/* Emergency publications can outlive the heap entries that displaced
 * them. Count them until consumed, including during concurrent growth. */
static size_t occupied(const keel_sched_edf_t* q) {
    return q->count + q->reserved_count + q->overflow_count;
}

/* Return with the gate held on success, so a concurrent publisher
 * cannot consume the reserved slot before insertion. */
static bool reserve_locked(keel_sched_edf_t* q) {
    for (;;) {
        keel_lightlock_lock(&q->gate);
        if (occupied(q) < q->capacity) return true;
        bool full = occupied(q) >= q->limit;
        size_t capacity = q->capacity;
        uint64_t version = q->storage_version;
        keel_lightlock_unlock(&q->gate);
        if (full || capacity > SIZE_MAX / 2 / sizeof(edf_entry_t)) return false;
        size_t next = 2 * capacity < q->limit ? 2 * capacity : q->limit;
        edf_entry_t* candidate = malloc(next * sizeof(*candidate));
        if (!candidate) return false;
        keel_lightlock_lock(&q->gate);
        if (version == q->storage_version && occupied(q) >= capacity) {
            memcpy(candidate, q->heap, q->count * sizeof(*candidate));
            edf_entry_t* old = q->heap;
            q->heap = candidate;
            q->capacity = next;
            ++q->storage_version;
            candidate = old;
        }
        keel_lightlock_unlock(&q->gate);
        free(candidate);
    }
}

/* The two reserved bytes travel with the task across steals. Zero means
 * no outstanding admission. Neither the timer nor mail links are borrowed. */
static keel_sched_edf_t* reservation(ready_sched_t* sched, keel_sl_task_layout_t* task) {
    uint16_t owner;
    memcpy(&owner, task->sched_reserved, sizeof(owner));
    return owner && owner <= sched->num_workers ? &sched->edf[owner-1] : NULL;
}

bool kova_sched_edf_admit(ws_worker_t* w, keel_sl_task_layout_t* task) {
    if (reservation(w->sched, task)) return true;
    if (w->index >= UINT16_MAX) return false;
    keel_sched_edf_t* q = &w->sched->edf[w->index];
    if (!reserve_locked(q)) return false;
    ++q->reserved_count;
    uint16_t owner = (uint16_t)(w->index + 1);
    memcpy(task->sched_reserved, &owner, sizeof(owner));
    keel_lightlock_unlock(&q->gate);
    return true;
}

static void consume_locked(keel_sched_edf_t* q, keel_sl_task_layout_t* task) {
    if (!q->reserved_count) keel_rt_fatal_trap("missing EDF reservation");
    --q->reserved_count;
    memset(task->sched_reserved, 0, sizeof(task->sched_reserved));
}

bool kova_sched_edf_cancel(ready_sched_t* sched, keel_sl_task_layout_t* task) {
    keel_sched_edf_t* q = reservation(sched, task);
    if (!q) return false;
    keel_lightlock_lock(&q->gate);
    consume_locked(q, task);
    keel_lightlock_unlock(&q->gate);
    return true;
}

void kova_sched_edf_retire(keel_sl_task_layout_t* task) {
    if (!task->sched_reserved[0] && !task->sched_reserved[1]) return;
    keel_sl_sched_layout_t* sched = (keel_sl_sched_layout_t*)(uintptr_t)task->sched;
    keel_ws_sched_t* pool = (keel_ws_sched_t*)(uintptr_t)sched->pool;
    kova_sched_edf_cancel(&pool->ready, task);
}

static void heap_remove(keel_sched_edf_t* q, size_t index) {
    if (index != --q->count) {
        q->heap[index] = q->heap[q->count];
        kova_sched_edf_repair((uintptr_t)q->heap, q->count, index);
    }
}

static void unlink_task(fifo_t* queue, keel_sl_task_layout_t* prev, keel_sl_task_layout_t* task) {
    if (prev) prev->run.next_ready = task->run.next_ready;
    else queue->head = (void*)(uintptr_t)task->run.next_ready;
    if (queue->tail == task) queue->tail = prev;
    task->run.next_ready = 0;
}

static fifo_t* fifo(keel_sched_edf_t* q, unsigned lane) {
    return lane == CLEANUP ? &q->cleanup : &q->queue[lane];
}

/* An already published continuation cannot be rejected. Its intrusive
 * link guarantees one emergency slot even on OOM. Keep all new entries
 * here until the list drains, so equal heap deadlines always win ties. */
static void overflow_insert(fifo_t* list, keel_sl_task_layout_t* task) {
    keel_sl_task_layout_t *prev = NULL, *next = list->head;
    while (next && next->sched_deadline_ns <= task->sched_deadline_ns) {
        prev = next;
        next = (void*)(uintptr_t)next->run.next_ready;
    }
    task->run.next_ready = (uintptr_t)next;
    if (prev) prev->run.next_ready = (uintptr_t)task;
    else list->head = task;
    if (!next) list->tail = task;
}

static keel_sl_task_layout_t* deadline_pop(keel_sched_edf_t* q) {
    keel_sl_task_layout_t* first = q->overflow.head;
    if (first && (!q->count || first->sched_deadline_ns < q->heap[0].deadline)) {
        unlink_task(&q->overflow, NULL, first);
        --q->overflow_count;
        return first;
    }
    first = q->heap[0].task;
    heap_remove(q, 0);
    return first;
}

bool kova_sched_edf_enqueue(ws_worker_t* worker, keel_sl_task_layout_t* task) {
    if (!worker->sched->edf) return false;
    if (task->run.pin) {
        kova_sched_edf_cancel(worker->sched, task);
        return false;
    }
    keel_sched_edf_t* q = &worker->sched->edf[worker->index];

    bool destroying = atomic_load_explicit(&task->run.destroying, memory_order_acquire) != 0u;
    if (task->sched_deadline_ns && !destroying) {
        keel_sched_edf_t* home = reservation(worker->sched, task);
        /* Migration acquires destination capacity before releasing home.
         * If growth fails the original slot is still guaranteed and stealable. */
        bool reserved = home != q && reserve_locked(q);
        if (!reserved) {
            if (home) q = home;
            keel_lightlock_lock(&q->gate);
        }
        if (home == q) {
            consume_locked(q, task);
            reserved = true;
        } else if (home) {
            /* Don't nest queue gates or touch the task after publication. */
            ++q->reserved_count;
            keel_lightlock_unlock(&q->gate);
            kova_sched_edf_cancel(worker->sched, task);
            keel_lightlock_lock(&q->gate);
            --q->reserved_count;
        }
        if (!reserved || q->overflow.head) {
            overflow_insert(&q->overflow, task);
            ++q->overflow_count;
        } else {
            q->heap[q->count++] = (edf_entry_t){task, task->sched_deadline_ns, q->sequence++};
            kova_sched_edf_repair((uintptr_t)q->heap, q->count, q->count - 1);
        }
    } else {
        kova_sched_edf_cancel(worker->sched, task);
        keel_lightlock_lock(&q->gate);
        unsigned lane = destroying ? CLEANUP :
                        task->sched_priority <= BACKGROUND ? task->sched_priority : NORMAL;
        fifo_t* queue = fifo(q, lane);
        task->run.next_ready = 0;
        if (queue->tail) queue->tail->run.next_ready = (uintptr_t)task;
        else queue->head = task;
        queue->tail = task;
    }
    atomic_fetch_add_explicit(&q->total, 1, memory_order_release);
    keel_lightlock_unlock(&q->gate);
    return true;
}

keel_sl_task_layout_t* kova_sched_edf_try_take(ws_worker_t* worker) {
    ready_sched_t* sched = worker->sched;
    if (!sched->edf) return NULL;
    keel_sched_edf_t* q = &sched->edf[worker->index];
    if (atomic_load_explicit(&q->total, memory_order_acquire) == 0) return NULL;
    keel_lightlock_lock(&q->gate);
    if (atomic_load_explicit(&q->total, memory_order_relaxed) == 0) {
        keel_lightlock_unlock(&q->gate);
        return NULL;
    }
    bool outside = atomic_load(&worker->has_mail[KEEL_MAIL_PINNED]) ||
                   atomic_load(&worker->has_mail[KEEL_MAIL_STEALABLE]) ||
                   atomic_load(&sched->injection.has_tasks) || atomic_load(&worker->run_next) ||
                   kova_sched_deque_depth((uintptr_t)&worker->deque);
    /* Alternate ordinary turns across the two queue families. Otherwise a
     * permanent native backlog could consume every gap in a deadline burst. */
    if (q->served_outside && (q->queue[NORMAL].head || q->queue[HIGH].head)) outside = false;
    unsigned lane = q->cleanup.head ? CLEANUP : kova_sched_priority_lane(
        q->queue[NORMAL].head != NULL, q->queue[HIGH].head != NULL, q->queue[BACKGROUND].head != NULL,
        q->count != 0 || q->overflow.head, outside, q->urgent, q->elevated, q->age, q->local);
    keel_sl_task_layout_t* task = NULL;
    if (lane == DEADLINE) {
        task = deadline_pop(q);
    } else if (lane != OUTSIDE) {
        fifo_t* queue = fifo(q, lane);
        task = queue->head;
        unlink_task(queue, NULL, task);
    }
    if (task) atomic_fetch_sub_explicit(&q->total, 1, memory_order_release);
    if (lane == NORMAL || lane == HIGH || lane == OUTSIDE) q->served_outside = lane == OUTSIDE;
    q->urgent = lane == DEADLINE ? q->urgent + 1 : 0;
    q->local = lane == OUTSIDE ? 0 : q->local + 1;
    if (lane == HIGH) ++q->elevated;
    if (lane == NORMAL) q->elevated = 0;
    q->age = lane == BACKGROUND || !q->queue[BACKGROUND].head ? 0 : q->age + 1;
    /* A thief may race our ordinary turn. Invalidate a pending park if
     * this worker must come back for another service turn. */
    bool retry = !task && (q->count || q->overflow.head || q->queue[NORMAL].head || q->queue[HIGH].head ||
                           q->queue[BACKGROUND].head);
    keel_lightlock_unlock(&q->gate);
    if (retry) kova_sched_idle_publish(sched, worker, true);
    return task;
}

keel_sl_task_layout_t* kova_sched_edf_try_steal(ws_worker_t* victim) {
    ready_sched_t* sched = victim->sched;
    if (!sched->edf) return NULL;
    keel_sched_edf_t* q = &sched->edf[victim->index];
    if (atomic_load_explicit(&q->total, memory_order_acquire) == 0) return NULL;
    keel_lightlock_lock(&q->gate);
    if (atomic_load_explicit(&q->total, memory_order_relaxed) == 0) {
        keel_lightlock_unlock(&q->gate);
        return NULL;
    }
    unsigned lane = q->cleanup.head ? CLEANUP : kova_sched_priority_lane(
        q->queue[NORMAL].head != NULL, q->queue[HIGH].head != NULL, q->queue[BACKGROUND].head != NULL,
        q->count != 0 || q->overflow.head, false, q->urgent, q->elevated, q->age, q->local);
    keel_sl_task_layout_t* task = NULL;
    if (lane == DEADLINE) {
        task = deadline_pop(q);
    } else if (lane != OUTSIDE) {
        fifo_t* queue = fifo(q, lane);
        task = queue->head;
        unlink_task(queue, NULL, task);
    }
    if (task) {
        atomic_fetch_sub_explicit(&q->total, 1, memory_order_release);
        q->urgent = lane == DEADLINE ? q->urgent + 1 : 0;
        q->local = q->local + 1;
        if (lane == HIGH) ++q->elevated;
        if (lane == NORMAL) q->elevated = 0;
        q->age = lane == BACKGROUND || !q->queue[BACKGROUND].head ? 0 : q->age + 1;
    }
    keel_lightlock_unlock(&q->gate);
    return task;
}

bool kova_sched_edf_remove(ws_worker_t* worker, keel_sl_task_layout_t* task) {
    if (!worker->sched->edf) return false;
    if (kova_sched_edf_cancel(worker->sched, task)) return true;
    keel_sched_edf_t* q = &worker->sched->edf[worker->index];
    keel_lightlock_lock(&q->gate);
    bool found = false;
    for (size_t i = 0; i < q->count; ++i) {
        if (q->heap[i].task == task) {
            heap_remove(q, i);
            found = true;
            break;
        }
    }
    for (unsigned i = 0; !found && i <= 4; ++i) {
        fifo_t* queue = i == 4 ? &q->overflow : i == 3 ? &q->cleanup : &q->queue[i];
        keel_sl_task_layout_t* prev = NULL;
        for (keel_sl_task_layout_t* p = queue->head; p; p = (void*)(uintptr_t)p->run.next_ready) {
            if (p == task) {
                unlink_task(queue, prev, p);
                if (queue == &q->overflow) --q->overflow_count;
                found = true;
                break;
            }
            prev = p;
        }
    }
    if (found) atomic_fetch_sub_explicit(&q->total, 1, memory_order_release);
    keel_lightlock_unlock(&q->gate);
    return found;
}

bool kova_sched_policy_init(ready_sched_t* sched, const keel_sched_options_t* options) {
    if (sched->started || sched->policy || sched->edf) return false;
    if (!options) return true;
    if (options->flags & ~1u) return false;
    if ((options->flags & 1u) && !edf_init(sched)) return false;
    const keel_sched_policy_t* policy = options->policy;
    if (!policy) return true;
    if (policy->abi_version != KEEL_SCHED_POLICY_ABI_VERSION ||
        policy->struct_size < sizeof(*policy) || policy->flags) return false;
    if (policy->choose_target == route_target) {
        sched->policy = copy_adapter(policy, sched->num_workers);
        return sched->policy != NULL;
    }
    keel_sched_policy_t* copy = malloc(sizeof(*copy));
    if (!copy) return false;
    *copy = *policy;
    sched->policy = copy;
    return true;
}

void kova_sched_policy_destroy(ready_sched_t* sched) {
    const keel_sched_policy_t* policy = sched->policy;
    edf_free(sched->edf, sched->num_workers);
    sched->edf = NULL;
    sched->policy = NULL;
    if (policy && policy->destroy_context) policy->destroy_context(policy->context);
    free((void*)policy);
}

uint32_t kova_sched_policy_choose_target(ready_sched_t* sched, const keel_sched_submit_view_t* view) {
    const keel_sched_policy_t* p = sched->policy;
    if (p && p->choose_target) {
        uint32_t index = p->choose_target(p->context, view);
        if (index < view->worker_count && index < sched->num_workers) return index;
    }
    return view->default_target;
}

uint32_t kova_sched_policy_choose_victim(ready_sched_t* sched, const keel_sched_steal_view_t* view) {
    const keel_sched_policy_t* p = sched->policy;
    if (p && p->choose_victim) {
        uint32_t index = p->choose_victim(p->context, view);
        if (index < view->worker_count && index < sched->num_workers && index != view->thief)
            return index;
    }
    return view->default_victim;
}

uint32_t kova_sched_policy_batch(ready_sched_t* sched, const keel_sched_batch_view_t* view) {
    const keel_sched_policy_t* p = sched->policy;
    uint32_t limit = view->default_limit;
    if (limit > view->available) limit = view->available;
    if (limit && p && p->batch_limit) {
        uint32_t requested = p->batch_limit(p->context, view);
        if (requested && requested < limit) return requested;
    }
    return limit;
}

/* Only the running continuation can change its next publication. */
bool kova_sched_set_priority(uint64_t deadline_ns, uint8_t priority) {
    keel_task_ctx_t* ctx = keel_sl_current_ctx();
    keel_sl_task_layout_t* task = ctx ? ctx->sched_task_view : NULL;
    if (!task || priority > BACKGROUND) return false;
    ws_worker_t* w = kova_sched_active_worker();
    if (w && w->sched->edf) {
        if (!deadline_ns || task->run.pin || kova_sched_sidecar(task))
            kova_sched_edf_cancel(w->sched, task);
        else if (!kova_sched_edf_admit(w, task)) return false;
    }
    task->sched_deadline_ns = deadline_ns;
    task->sched_priority = priority;
    return true;
}

uint64_t kova_sched_current_deadline(void) {
    keel_task_ctx_t* ctx = keel_sl_current_ctx();
    keel_sl_task_layout_t* task = ctx ? ctx->sched_task_view : NULL;
    return task ? task->sched_deadline_ns : 0;
}

uint8_t kova_sched_current_priority(void) {
    keel_task_ctx_t* ctx = keel_sl_current_ctx();
    keel_sl_task_layout_t* task = ctx ? ctx->sched_task_view : NULL;
    return task ? task->sched_priority : NORMAL;
}

bool kova_sched_edf_pending(ws_worker_t* worker) {
    if (!worker->sched->edf) return false;
    keel_sched_edf_t* q = &worker->sched->edf[worker->index];
    keel_lightlock_lock(&q->gate);
    bool pending = q->count || q->overflow.head || q->cleanup.head || q->queue[NORMAL].head ||
                   q->queue[HIGH].head || q->queue[BACKGROUND].head;
    keel_lightlock_unlock(&q->gate);
    return pending;
}
