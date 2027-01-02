#include "rt_sched_internal.h"
#include "rt_sched_tpc.h"
#include "rt_sched_credit.h"
#include "rt_sched_precise.h"

#include <stdlib.h>
#include <string.h>

#if !defined(_WIN32)
#include <unistd.h>
#endif

static KEEL_THREAD_LOCAL keel_os_sched_t* current_os_mgr;

static keel_cleanup_reserve_t foreign_cleanup_slots = {.lanes = {
    [KEEL_CLEANUP_CANCEL_PROPAGATION] = {.limit = 1},
    [KEEL_CLEANUP_IO_DRAIN] = {.limit = 1},
    [KEEL_CLEANUP_RESOURCE_RELEASE] = {.limit = 1},
}};

bool kova_sched_admission_init(admission_t* admission, size_t max_tasks) {
    admission->slots.lanes[KEEL_ADMISSION_NORMAL].limit = max_tasks ? max_tasks : KEEL_SCHED_DEFAULT_MAX_TASKS;
    for (unsigned i = 1; i < KEEL_ADMISSION_LANES; ++i) admission->slots.lanes[i].limit = 1;
    atomic_init(&admission->steal_count, 0);
    if (!keel_os_mutex_init(&admission->gate)) return false;
    if (keel_os_cond_init(&admission->drained)) return true;
    keel_os_mutex_destroy(&admission->gate);
    return false;
}

void kova_sched_admission_destroy(admission_t* admission) {
    keel_os_cond_destroy(&admission->drained);
    keel_os_mutex_destroy(&admission->gate);
}

keel_spawn_err_t kova_sched_admission_acquire(admission_t* admission, uint8_t lane) {
    if (admission->closing) return KEEL_SPAWN_SHUTTING_DOWN;
    return keel_wait_cleanup_reserve_acquire(&admission->slots, lane) == KEEL_ADMIT_OVERLOADED
        ? KEEL_SPAWN_OVERLOADED : KEEL_SPAWN_OK;
}

void kova_sched_admission_release(admission_t* admission, uint8_t lane) {
    if (!keel_wait_cleanup_reserve_release(&admission->slots, lane))
        keel_rt_fatal_trap("scheduler admission release without a slot");
}

keel_cleanup_reserve_t* kova_sched_cleanup_reserve(void) {
    ready_task_t* task = kova_sched_current_ready_task();
    if (task) return &task->sched->admission.slots;
    if (current_os_mgr) return &current_os_mgr->admission.slots;
    return &foreign_cleanup_slots;
}

void keel_sched_run_cleanup_inline(uint8_t lane, keel_coro_fn_t fn, void* arg) {
    keel_cleanup_reserve_t* slots = kova_sched_cleanup_reserve();

    /* A live task holds its scheduler through the callback. Backend threads
     * have no task owner and use the process ledger. Cleanup must finish even
     * when the scheduler is closing or another callback holds this lane. */
    bool reserved = lane != KEEL_ADMISSION_NORMAL &&
        keel_wait_cleanup_reserve_acquire(slots, lane) == KEEL_ADMIT_CLEANUP_RESERVE;
    kova_sched_cleanup_scope(fn, arg);
    if (reserved && !keel_wait_cleanup_reserve_release(slots, lane))
        keel_rt_fatal_trap("scheduler cleanup release without a slot");
}

void kova_sched_admission_accept(admission_t* admission) {
    ++admission->stats.spawned_total;
    admission->active_mirror = ++admission->stats.active_tasks;
}

void kova_sched_retire_locked(admission_t* admission, uint8_t lane, bool completed) {
    kova_sched_admission_release(admission, lane);
    if (completed) ++admission->stats.completed_total;
    admission->active_mirror = --admission->stats.active_tasks;
    if (admission->stats.active_tasks == 0) keel_os_cond_broadcast(&admission->drained);
}

void kova_sched_admission_complete_locked(admission_t* admission, uint8_t lane) {
    kova_sched_retire_locked(admission, lane, true);
}

bool kova_sched_admission_wait(admission_t* admission, uint64_t deadline_ns) {
    keel_os_mutex_lock(&admission->gate);
    while (admission->stats.active_tasks &&
           keel_os_cond_wait(&admission->drained, &admission->gate, deadline_ns)) {
        /* Completion and timeouts both recheck the drain predicate. */
    }
    bool idle = admission->stats.active_tasks == 0;
    keel_os_mutex_unlock(&admission->gate);
    return idle;
}

void kova_sched_admission_close(admission_t* admission) {
    keel_os_mutex_lock(&admission->gate);
    admission->closing = true;
    keel_os_mutex_unlock(&admission->gate);
}

void keel_ws_sched_begin_drain(keel_ws_sched_t* ws) { if (ws) kova_sched_admission_close(&ws->ready.admission); }
void keel_local_sched_begin_drain(keel_local_sched_t* s) { if (s) kova_sched_admission_close(&s->ready.admission); }

/* Once closed, a wake must already hold a live task. Both counts at zero
 * therefore define a terminal state without a second flag racing the waker. */
static keel_quiescence_t why_not_quiescent(ready_sched_t* s, uint64_t* ids, size_t cap) {
    keel_os_mutex_lock(&s->admission.gate);
    keel_quiescence_t q = {.active_tasks = s->admission.stats.active_tasks,
        .in_flight_wakes = atomic_load_explicit(&s->in_flight_wakes, memory_order_acquire)};
    if (s->admission.closing)
        q.state = q.active_tasks || q.in_flight_wakes ? KEEL_SCHED_DRAINING : KEEL_SCHED_QUIESCENT;
    for (ready_task_t* t = s->active; t && ids && cap; t = t->active_next, --cap) *ids++ = t->task_id;
    keel_os_mutex_unlock(&s->admission.gate);
    return q;
}

keel_quiescence_t keel_ws_sched_why_not_quiescent(keel_ws_sched_t* ws, uint64_t* ids, size_t cap) {
    return why_not_quiescent(&ws->ready, ids, cap);
}
keel_quiescence_t keel_local_sched_why_not_quiescent(keel_local_sched_t* s, uint64_t* ids, size_t cap) {
    return why_not_quiescent(&s->ready, ids, cap);
}

static keel_task_stats_t admission_stats(admission_t* admission) {
    keel_os_mutex_lock(&admission->gate);
    keel_task_stats_t result = admission->stats;
    result.steal_count = atomic_load_explicit(&admission->steal_count, memory_order_relaxed);
    keel_os_mutex_unlock(&admission->gate);
    return result;
}

static bool ready_queue_init(ready_queue_t* queue) {
    atomic_init(&queue->has_tasks, false);
    atomic_init(&queue->len, 0u);
    queue->incarnation = obs_next_incarnation();
    return keel_lightlock_init(&queue->gate);
}

// Called once after the destination accepts the admission, before the
// release that makes the delivery ticket visible to a consumer.
void kova_sched_observe_admission(ready_task_t* task, uint64_t queue, uint64_t depth) {
    if (kova_obs_active()) {
        obs_identity_v3_t child = obs_task_identity(task->task_id, NULL);
        const keel_task_envelope_64b_t* parent = keel_obs_task_envelope_current();
        if (parent) {
            child.trace_id_hi = parent->trace_id_hi;
            child.trace_id_lo = parent->trace_id_lo;
            child.parent_span_id = parent->span_id;
        }
        task->delivery = obs_enqueue(child, queue, depth, task->admission_lane,
                                     task->admission_start, 0, 0);
    }
    task->admission_start = 0;
}

void kova_sched_ready_push(ready_queue_t* queue, ready_task_t* task, bool at_head) {
    keel_lightlock_lock(&queue->gate);
    bool was_empty = !queue->head;
    task->prev = at_head ? NULL : queue->tail;
    task->next = at_head ? queue->head : NULL;
    if (task->prev) task->prev->next = task;
    else queue->head = task;
    if (task->next) task->next->prev = task;
    else queue->tail = task;
    size_t prev_len = atomic_load_explicit(&queue->len, memory_order_relaxed);
    atomic_store_explicit(&queue->len, prev_len + 1u, memory_order_relaxed);
    if (task->admission_start) kova_sched_observe_admission(task, queue->incarnation, prev_len + 1);
    if (was_empty) atomic_store_explicit(&queue->has_tasks, true, memory_order_release);
    keel_lightlock_unlock(&queue->gate);
}

ready_task_t* kova_sched_ready_pop(ready_queue_t* queue, bool at_head) {
    /* Native help probes cleanup even on an empty yield. Only a callback
     * helping its own scheduler is at a cooperative boundary here. A nested
     * local drain can hold a different scheduler's admission gate. */
    ready_task_t* caller = kova_sched_current_ready_task();
    if (caller && queue == &caller->sched->cleanup) kova_sched_renew_expired_lease();

    /* Empty victims are common when readiness wakes go to the injection
     * queue. Skip locking empty queues, while keeping all link accesses
     * under the gate. A push sets the flag before publishing its work epoch. */
    if (!atomic_load_explicit(&queue->has_tasks, memory_order_acquire)) return NULL;
    keel_lightlock_lock(&queue->gate);
    ready_task_t* task = at_head ? queue->head : queue->tail;
    /* The cleanup queue also holds deferred callbacks. Skip them in place
     * until settlement or refill, including on compensation carriers. */
    ready_sched_t* deferred = NULL;
    while (task && task->admission_lane && task->group &&
           !kova_credit_cleanup_ready(task->group)) {
        deferred = task->sched;
        task = at_head ? task->next : task->prev;
    }
    if (task) {
        if (task->prev) task->prev->next = task->next;
        else queue->head = task->next;
        if (task->next) task->next->prev = task->prev;
        else queue->tail = task->prev;
        task->prev = task->next = NULL;
        size_t prev_len = atomic_load_explicit(&queue->len, memory_order_relaxed);
        atomic_store_explicit(&queue->len, prev_len ? prev_len - 1u : 0u, memory_order_relaxed);
        if (!queue->head) atomic_store_explicit(&queue->has_tasks, false, memory_order_relaxed);
    }
    keel_lightlock_unlock(&queue->gate);
    if (!task && deferred && deferred->workers) {
        /* Refill is clock-driven. Cancel an indefinite sleep on the final
         * worker probe, without waking the rest of the pool. Spares have
         * their own timed wait. */
        ws_worker_t* worker = kova_sched_active_worker();
        if (worker && worker->sched == deferred &&
            (deferred->num_workers > KOVA_IDLE_HIER_MAX_WORKERS ||
             kova_sched_idle_hier_is_sleeping(deferred, worker->index))) {
            kova_sched_idle_publish(deferred, worker, true);
            uint32_t idle = 0;
            kova_sched_os_wait(&idle, 0, keel_monotonic_now_ns() + KOVA_CPU_CLEANUP_NS);
        }
    }
    return task;
}

size_t kova_sched_ready_pop_batch(ready_queue_t* queue, ready_task_t** out,
                                  size_t max_items, size_t num_workers) {
    if (!max_items || !atomic_load_explicit(&queue->has_tasks, memory_order_acquire)) return 0u;
    keel_lightlock_lock(&queue->gate);
    size_t avail = atomic_load_explicit(&queue->len, memory_order_relaxed);
    if (!queue->head || !avail) {
        keel_lightlock_unlock(&queue->gate);
        return 0u;
    }
    /* Amortized external batch drain: min(max_items, max(1, global_len / W)). */
    size_t want = num_workers ? (avail / num_workers) : avail;
    if (want < 1u) want = 1u;
    if (want > max_items) want = max_items;
    size_t count = 0u;
    while (count < want && queue->head) {
        ready_task_t* task = queue->head;
        queue->head = task->next;
        if (queue->head) queue->head->prev = NULL;
        else queue->tail = NULL;
        task->prev = task->next = NULL;
        out[count++] = task;
    }
    size_t rem = avail > count ? avail - count : 0u;
    atomic_store_explicit(&queue->len, rem, memory_order_relaxed);
    if (!queue->head) atomic_store_explicit(&queue->has_tasks, false, memory_order_relaxed);
    keel_lightlock_unlock(&queue->gate);
    return count;
}

static bool ready_sched_init(ready_sched_t* sched, size_t max_tasks, size_t workers) {
    if (!kova_sched_admission_init(&sched->admission, max_tasks)) return false;
    /* Divide the dedicated floor across cancellation, I/O and release.
     * These limits are immutable once the scheduler becomes visible. */
    uint64_t slots = workers > 16 ? 2 * (uint64_t)workers : 32;
    for (unsigned i = 1; i < KEEL_ADMISSION_LANES; ++i)
        sched->admission.slots.lanes[i].limit = (slots + i - 1) / (KEEL_ADMISSION_LANES - 1);
    ready_queue_t* queues[] = {&sched->injection, &sched->cleanup};
    size_t initialized = 0;
    for (; initialized < sizeof(queues) / sizeof(*queues); ++initialized)
        if (!ready_queue_init(queues[initialized])) goto fail;
    atomic_init(&sched->local_peer, NULL);
    atomic_init(&sched->native_workers, 0);
    atomic_init(&sched->park.epoch, 0);
    atomic_init(&sched->park.sleepers, 0);
    atomic_init(&sched->in_flight_wakes, 0);
    atomic_init(&sched->next_timer_ns, UINT64_MAX);
    atomic_init(&sched->poll, NULL);
    atomic_init(&sched->sl_attached, false);
    atomic_init(&sched->sl_timer_epoch, 0u);
    atomic_init(&sched->sl_timer_synced_epoch, 0u);
    atomic_init(&sched->sl_timer_next_ns, 0u);
    atomic_init(&sched->idle_state, 0u);
    atomic_init(&sched->idle_hier_summary, 0u);
    for (size_t w = 0; w < KOVA_IDLE_HIER_WORDS; ++w) {
        atomic_init(&sched->idle_hier_words[w], 0u);
    }
    atomic_init(&sched->wakeup_gen, 0u);
    atomic_init(&sched->idle_linear_scans, 0u);
    atomic_init(&sched->stopped, false);
    if (!keel_lightlock_init(&sched->idle_sleep_gate)) goto fail;
    atomic_init(&sched->obs_query_epoch, 0);
    atomic_init(&sched->obs_request_tag, 0);
    /* Failed entropy disables resource edges for this scheduler. */
    sched->obs_wait_key_ready = keel_crypto_random_bytes((uint8_t*)sched->obs_wait_key,
                                                         sizeof(sched->obs_wait_key)) == 0;
    return true;

fail:
    while (initialized) keel_lightlock_destroy(&queues[--initialized]->gate);
    kova_sched_admission_destroy(&sched->admission);
    return false;
}

/* Destroy may race a waker that published the last task but has not yet
 * returned. Spin only across that tiny tail, after active_tasks is already
 * zero, so the retry cannot observe a task that could publish more work. */
bool kova_sched_wait_wakes(ready_sched_t* sched, uint64_t deadline_ns) {
    while (atomic_load_explicit(&sched->in_flight_wakes, memory_order_acquire) != 0) {
        if (deadline_ns && keel_monotonic_now_ns() >= deadline_ns) return false;
        keel_wait_spin_yield();
    }
    return true;
}

static void ready_sched_destroy(ready_sched_t* sched) {
    (void)kova_sched_wait_wakes(sched, 0);
    while (sched->free_tasks) {
        ready_task_t* task = sched->free_tasks;
        sched->free_tasks = task->next;
        free(task);
    }
    keel_lightlock_destroy(&sched->cleanup.gate);
    keel_lightlock_destroy(&sched->injection.gate);
    keel_lightlock_destroy(&sched->idle_sleep_gate);
    kova_sched_admission_destroy(&sched->admission);
}

void kova_sched_park_locked(ready_sched_t* sched, uint32_t epoch, uint64_t deadline_ns) {
    if (sched->local_obs && atomic_load_explicit(&sched->cleanup.has_tasks, memory_order_acquire)) {
        uint64_t retry = keel_monotonic_now_ns() + KOVA_CPU_BASE_NS;
        if (!deadline_ns || retry < deadline_ns) deadline_ns = retry;
    }
    keel_os_mutex_unlock(&sched->admission.gate);
    kova_sched_park_wait(&sched->park, epoch, deadline_ns);
    keel_os_mutex_lock(&sched->admission.gate);
}

void kova_sched_publish_work_fast(ready_sched_t* sched, bool broadcast) {
    kova_sched_idle_publish(sched, NULL, broadcast);
}

static keel_spawn_err_t ready_sched_prepare_locked(ready_sched_t* sched, keel_coro_fn_t fn, void* arg,
                                                   uint8_t lane, kova_resource_group_t* group,
                                                   ready_task_t** out) {
    admission_t* admission = &sched->admission;
    keel_spawn_err_t status = kova_sched_admission_acquire(admission, lane);
    if (status != KEEL_SPAWN_OK) return status;

    ready_task_t* task = sched->free_tasks;
    if (task) {
        sched->free_tasks = task->next;
        --sched->cached_tasks;
        *task = (ready_task_t){0};
    } else {
        task = calloc(1, sizeof(*task));
    }
    if (task) task->rec = keel_exec_create(fn, arg);
    if (!task || !task->rec) {
        free(task);
        kova_sched_admission_release(admission, lane);
        return KEEL_SPAWN_OVERLOADED;
    }
    task->sched = sched;
    task->admission_lane = lane;
    task->task_id = keel_exec_owner_id(task->rec);
    if (group) task->admission_ticket = malloc(sizeof(*task->admission_ticket));
    if (group && (!task->admission_ticket || !kova_credit_admit(task, group))) {
        free(task->admission_ticket);
        keel_exec_dispose(task->rec);
        free(task);
        kova_sched_admission_release(admission, lane);
        return KEEL_SPAWN_OVERLOADED;
    }
    task->active_link = &sched->active;
    task->active_next = sched->active;
    if (sched->active) sched->active->active_link = &task->active_next;
    sched->active = task;
    admission->active_mirror = ++admission->stats.active_tasks;
    *out = task;
    return KEEL_SPAWN_OK;
}

static void ready_sched_commit_locked(ready_task_t* task) {
    ready_sched_t* sched = task->sched;
    keel_sched_obs_worker_t* obs = sched->local_obs;
    if (!obs) obs = &sched->workers[sched->admission.stats.spawned_total % sched->num_workers].obs;
    if (task->group) atomic_store_explicit(&task->admission_ticket->state, KOVA_TICKET_COMMITTED,
                                           memory_order_release);
    kova_sched_obs_register(obs, task);
    if (task->group) kova_credit_publish(task);
    ++sched->admission.stats.spawned_total;
    if (sched->chaos) {
        task->sim_id = sched->admission.stats.spawned_total;
        ++sched->chaos->leaked_tasks;
        keel_sim_chaos_trace(sched->chaos, KEEL_CHAOS_SPAWN, task->sim_id, 0);
    }
    if (task->admission_lane) kova_sched_ready_push(&sched->cleanup, task, false);
    else kova_sched_queue_task(sched, task);
    kova_sched_publish_work_fast(sched, false);
    // Direct and prepared spawns both publish here. A TPC owner waits
    // in its reactor, so notify the leased endpoint after queue publication.
    if (sched->local_obs) {
        void* peer = atomic_load_explicit(&sched->local_peer, memory_order_acquire);
        if (peer) kova_sl_local_submitted(peer);
    }
}

static keel_spawn_err_t ready_sched_spawn_impl(kova_resource_group_t* group,
                                              keel_ws_sched_t* ws, keel_local_sched_t* local,
                                              keel_coro_fn_t fn, void* arg, uint8_t lane,
                                              void** reservation, bool charge_op) {
    if (!ws && !local) return KEEL_SPAWN_SHUTTING_DOWN;
    if (!lane && charge_op) kova_sched_consume_op();
    ready_sched_t* sched = ws ? &ws->ready : &local->ready;
    if (!group) {
        ready_task_t* parent = kova_sched_current_ready_task();
        if (parent && parent->sched == sched) group = parent->group;
    }
    uint64_t start = kova_obs_active() ? keel_monotonic_now_ns() : 0;
    keel_os_mutex_lock(&sched->admission.gate);
    ready_task_t* task;
    keel_spawn_err_t status = ready_sched_prepare_locked(sched, fn, arg, lane, group, &task);
    if (status == KEEL_SPAWN_OVERLOADED && !lane) ++sched->admission.overload_rejections;
    if (status == KEEL_SPAWN_OK) {
        task->admission_start = start;
        /* Only raw local C peers can use a compensation carrier. Managed
         * callbacks, including direct native spawns, may be non-Send. */
        task->owner_only = local && (local->owner_only || reservation || lane || sched->chaos);
        if (reservation) *reservation = task;
        else ready_sched_commit_locked(task);
    }
    keel_os_mutex_unlock(&sched->admission.gate);
    return status;
}

keel_spawn_err_t kova_sched_prepare_group(keel_ws_sched_t* ws, keel_local_sched_t* local,
    kova_resource_group_t* group, uint8_t lane, keel_coro_fn_t fn, void* arg, void** reservation) {
    if (!group || !reservation || lane >= KEEL_ADMISSION_LANES || (ws != NULL) == (local != NULL))
        return KEEL_SPAWN_OVERLOADED;
    return ready_sched_spawn_impl(group, ws, local, fn, arg, lane, reservation, true);
}

static keel_spawn_err_t ready_sched_spawn(keel_ws_sched_t* ws, keel_local_sched_t* local,
                                          keel_coro_fn_t fn, void* arg, uint8_t lane,
                                          void** reservation) {
    return ready_sched_spawn_impl(NULL, ws, local, fn, arg, lane, reservation, true);
}

/* The manager destroys its stackless scheduler before this ledger's owner. */
keel_cleanup_reserve_t* kova_sched_admission_slots(void* scheduler, bool isolated) {
    ready_sched_t* ready = isolated ? &((keel_ws_sched_t*)scheduler)->ready
                                    : &((keel_local_sched_t*)scheduler)->ready;
    return &ready->admission.slots;
}

keel_spawn_err_t keel_sched_prepare_spawn(keel_ws_sched_t* ws, keel_local_sched_t* local,
                                          keel_coro_fn_t fn, void* arg, void** reservation) {
    return ready_sched_spawn_impl(NULL, ws, local, fn, arg, KEEL_ADMISSION_NORMAL, reservation, true);
}

/* Called by manager.kova AFTER charging kova_sched_consume_op() outside any
 * manager refcount or admission lease, preventing cooperative-yield deadlock. */
keel_spawn_err_t kova_sched_prepare_spawn_no_charge(keel_ws_sched_t* ws, keel_local_sched_t* local,
                                                    keel_coro_fn_t fn, void* arg, void** reservation) {
    return ready_sched_spawn_impl(NULL, ws, local, fn, arg, KEEL_ADMISSION_NORMAL, reservation, false);
}

void keel_sched_commit_spawn(void* reservation) {
    ready_task_t* task = reservation;
    ready_sched_t* sched = task->sched;
    keel_os_mutex_lock(&sched->admission.gate);
    ready_sched_commit_locked(task);
    keel_os_mutex_unlock(&sched->admission.gate);
}

void kova_ws_attach(keel_ws_sched_t* pool, void* sl, void (*poll)(void*),
                    uint64_t (*tick)(void*, uint64_t)) {
    ready_sched_t* sched = &pool->ready;
    /* Lifetime barrier for timer polling. Detach follows the last active
     * poll. Queue publication never acquires the admission gate. */
    keel_os_mutex_lock(&sched->admission.gate);
    sched->stackless = sl;
    atomic_store_explicit(&sched->poll, poll, memory_order_release);
    sched->tick = tick;
    atomic_store_explicit(&sched->sl_attached, sl != NULL, memory_order_release);
    atomic_store_explicit(&sched->sl_timer_next_ns, 0u, memory_order_release);
    atomic_fetch_add_explicit(&sched->sl_timer_epoch, 1u, memory_order_release);
    keel_os_mutex_unlock(&sched->admission.gate);
}

void kova_ws_detach(keel_ws_sched_t* pool) {
    kova_ws_attach(pool, NULL, NULL, NULL);
}

void kova_ws_timer_changed(keel_ws_sched_t* pool) {
    atomic_fetch_add_explicit(&pool->ready.sl_timer_epoch, 1u, memory_order_release);
    kova_sched_publish_work_fast(&pool->ready, false);
}

static void workers_stop(ready_sched_t* sched, size_t started) {
    keel_os_mutex_lock(&sched->admission.gate);
    atomic_store_explicit(&sched->stopped, true, memory_order_release);
    kova_sched_publish_work_fast(sched, true);
    keel_os_mutex_unlock(&sched->admission.gate);
    for (size_t i = 0; i < started; ++i) keel_os_thread_join(sched->workers[i].thread);
}

static size_t default_workers(void) {
#if defined(_WIN32)
    SYSTEM_INFO info;
    GetSystemInfo(&info);
    long count = (long)info.dwNumberOfProcessors;
#else
    long count = sysconf(_SC_NPROCESSORS_ONLN);
#endif
    if (count < 2) return 2;
    return count <= 32 ? (size_t)count : 32;
}

static bool worker_init(ws_worker_t* worker, ready_sched_t* sched, size_t index, size_t max_tasks) {
    worker->sched = sched;
    worker->index = index;
    worker->pinned_head = 0;
    worker->pinned_count = 0;
    worker->poll_epoch = 0;
    worker->global_poll_interval = KOVA_GLOBAL_POLL_INIT;
    worker->global_poll_countdown = KOVA_GLOBAL_POLL_INIT;
    worker->ewma_dispatch_ns = 0u;
    worker->poll_window_start_ns = 0u;
    worker->poll_window_dispatches = 0u;
    atomic_init(&worker->dispatch_count, 0);
    atomic_init(&worker->idle_wait_count, 0);
    atomic_init(&worker->steal_batch_calls, 0);
    atomic_init(&worker->steal_batch_items, 0);
    atomic_init(&worker->steal_batch_max, 0);
    atomic_init(&worker->mail_drain_calls, 0);
    atomic_init(&worker->mail_drain_items, 0);
    atomic_init(&worker->mail_drain_max, 0);
    atomic_init(&worker->sleeping, false);
    atomic_init(&worker->run_next, NULL);
    size_t capacity = 32;
    while (capacity < 4096 && (!max_tasks || capacity < max_tasks)) capacity *= 2;
    worker->deque.slots = calloc(capacity, sizeof(*worker->deque.slots));
    if (!worker->deque.slots) return false;
    worker->deque.mask = capacity - 1;
    worker->deque_incarnation = obs_next_incarnation();
    worker->timer_wheel = keel_task_aligned_alloc(sizeof(*worker->timer_wheel));
    if (!worker->timer_wheel) goto fail_tw;
    memset(worker->timer_wheel, 0, sizeof(*worker->timer_wheel));
    if (!kova_timer_wheel_init(worker->timer_wheel, keel_monotonic_now_ns()))
        goto fail_tw;
    if (!kova_sched_mail_init(worker)) goto fail_tw;
    if (!kova_precise_init(worker, 0)) goto fail_mail;
    if (!kova_sched_idle_init(worker)) goto fail_precise;
    if (kova_sched_obs_init(&worker->obs, sched, (uint32_t)index)) {
        kova_credit_worker_init(worker);
        return true;
    }

    kova_sched_idle_destroy(worker);
fail_precise:
    kova_precise_destroy(worker);
fail_mail:
    kova_sched_mail_destroy(worker);
fail_tw:
    if (worker->timer_wheel) {
        kova_timer_wheel_destroy(worker->timer_wheel);
        keel_task_aligned_free(worker->timer_wheel);
        worker->timer_wheel = NULL;
    }
    free(worker->deque.slots);
    return false;
}

static void workers_destroy(ready_sched_t* sched, size_t count) {
    if (sched->sysmon) kova_sched_sysmon_stop(sched);
    if (sched->policy || sched->edf) kova_sched_policy_destroy(sched);
    for (size_t i = 0; i < count; ++i) {
        ws_worker_t* worker = &sched->workers[i];
        kova_precise_shutdown(worker);
        if (worker->timer_wheel) {
            kova_timer_wheel_destroy(worker->timer_wheel);
            keel_task_aligned_free(worker->timer_wheel);
            worker->timer_wheel = NULL;
        }
        kova_precise_destroy(worker);
        kova_credit_worker_destroy(worker);
        kova_sched_obs_destroy(&worker->obs);
        kova_sched_idle_destroy(worker);
        kova_sched_mail_destroy(worker);
        free(worker->deque.slots);
    }
    keel_task_aligned_free(sched->workers);
}

keel_ws_sched_t* keel_ws_sched_create(size_t num_workers, size_t max_tasks) {
    return kova_ws_create_with_options(num_workers, max_tasks, NULL);
}

keel_ws_sched_t* kova_ws_create_with_options(size_t num_workers, size_t max_tasks,
                                             const keel_sched_options_t* options) {
    if (options && options->policy &&
        (options->policy->abi_version != KEEL_SCHED_POLICY_ABI_VERSION ||
         options->policy->struct_size < sizeof(keel_sched_policy_t))) return NULL;
    keel_ws_sched_t* manager = calloc(1, sizeof(*manager));
    if (!manager) return NULL;
    ready_sched_t* sched = &manager->ready;
    sched->num_workers = num_workers ? num_workers : default_workers();
    if (!ready_sched_init(sched, max_tasks, sched->num_workers)) {
        free(manager);
        return NULL;
    }
    kova_sl_refresh_stall_env();
    size_t initialized = 0, started = 0;
    const size_t per_worker = sizeof(ws_worker_t) + sizeof(kova_credit_worker_t);
    if (sched->num_workers > UINT32_MAX || sched->num_workers > SIZE_MAX / per_worker) goto fail;
    size_t bytes = sched->num_workers * per_worker;
    sched->workers = keel_task_aligned_alloc(bytes);
    if (!sched->workers) goto fail;
    memset(sched->workers, 0, bytes);
    for (; initialized < sched->num_workers; ++initialized) {
        if (!worker_init(&sched->workers[initialized], sched, initialized, max_tasks)) goto fail;
    }
    if (!kova_sched_policy_init(sched, options)) goto fail;
    if (!kova_sched_sysmon_register(sched, options ? options->compensation_limit : 0)) goto fail;
    for (; started < sched->num_workers; ++started) {
        ws_worker_t* worker = &sched->workers[started];
        if (!keel_os_worker_start(&worker->thread, kova_sched_worker_main, worker)) goto fail;
    }
    keel_os_mutex_lock(&sched->admission.gate);
    while (sched->started != started) {
        uint32_t epoch = kova_sched_park_begin(&sched->park);
        kova_sched_park_locked(sched, epoch, 0);
        kova_sched_park_end(&sched->park);
    }
    bool failed = sched->startup_failed;
    keel_os_mutex_unlock(&sched->admission.gate);
    if (!failed) return manager;

fail:
    if (started) workers_stop(sched, started);
    workers_destroy(sched, initialized);
    ready_sched_destroy(sched);
    free(manager);
    return NULL;
}

keel_spawn_err_t keel_ws_sched_spawn(keel_ws_sched_t* sched, keel_coro_fn_t fn, void* arg) {
    return ready_sched_spawn_impl(NULL, sched, NULL, fn, arg, KEEL_ADMISSION_NORMAL, NULL, true);
}

keel_spawn_err_t kova_ws_sched_spawn_no_charge(keel_ws_sched_t* sched, keel_coro_fn_t fn, void* arg) {
    return ready_sched_spawn_impl(NULL, sched, NULL, fn, arg, KEEL_ADMISSION_NORMAL, NULL, false);
}

void keel_ws_sched_run_cleanup(keel_ws_sched_t* sched, uint8_t lane, keel_coro_fn_t fn, void* arg) {
    if (lane == KEEL_ADMISSION_NORMAL || ready_sched_spawn(sched, NULL, fn, arg, lane, NULL) != KEEL_SPAWN_OK)
        kova_sched_cleanup_scope(fn, arg);
}

bool keel_ws_sched_wait_idle(keel_ws_sched_t* sched, uint64_t deadline_ns) {
    if (!sched || kova_ws_runs_here(sched)) return false;
    return kova_sched_admission_wait(&sched->ready.admission, deadline_ns) &&
           kova_sched_wait_wakes(&sched->ready, deadline_ns);
}

void keel_ws_sched_destroy(keel_ws_sched_t* sched) {
    if (!sched) return;
    keel_ws_sched_begin_drain(sched);
    if (!keel_ws_sched_wait_idle(sched, 0)) abort();
    workers_stop(&sched->ready, sched->ready.num_workers);
    workers_destroy(&sched->ready, sched->ready.num_workers);
    ready_sched_destroy(&sched->ready);
    free(sched);
}

keel_task_stats_t keel_ws_sched_stats(keel_ws_sched_t* sched) {
    return sched ? admission_stats(&sched->ready.admission) : (keel_task_stats_t){0};
}

size_t keel_ws_sched_num_workers(const keel_ws_sched_t* sched) { return sched ? sched->ready.num_workers : 0; }

keel_local_sched_t* keel_local_sched_create(size_t max_tasks) {
    keel_local_sched_t* sched = calloc(1, sizeof(*sched));
    if (!sched) return NULL;
    if (!ready_sched_init(&sched->ready, max_tasks, 1)) goto fail;
    if (!kova_sched_obs_init(&sched->obs, &sched->ready, 0)) {
        ready_sched_destroy(&sched->ready);
        goto fail;
    }
    sched->ready.local_obs = &sched->obs;
    sched->owner = keel_os_thread_id();
    return sched;
fail:
    free(sched);
    return NULL;
}

keel_spawn_err_t keel_local_sched_spawn(keel_local_sched_t* sched, keel_coro_fn_t fn, void* arg) {
    return ready_sched_spawn_impl(NULL, NULL, sched, fn, arg, KEEL_ADMISSION_NORMAL, NULL, true);
}

keel_spawn_err_t kova_local_sched_spawn_no_charge(keel_local_sched_t* sched, keel_coro_fn_t fn, void* arg) {
    return ready_sched_spawn_impl(NULL, NULL, sched, fn, arg, KEEL_ADMISSION_NORMAL, NULL, false);
}

void keel_local_sched_run_cleanup(keel_local_sched_t* sched, uint8_t lane, keel_coro_fn_t fn, void* arg) {
    if (lane == KEEL_ADMISSION_NORMAL || ready_sched_spawn(NULL, sched, fn, arg, lane, NULL) != KEEL_SPAWN_OK)
        kova_sched_cleanup_scope(fn, arg);
}

void keel_local_sched_destroy(keel_local_sched_t* sched) {
    if (!sched) return;
    keel_local_sched_begin_drain(sched);
    if (!keel_local_sched_wait_idle(sched, 0)) abort();
    kova_sched_obs_destroy(&sched->obs);
    ready_sched_destroy(&sched->ready);
    free(sched);
}

keel_task_stats_t keel_local_sched_stats(keel_local_sched_t* sched) {
    return sched ? admission_stats(&sched->ready.admission) : (keel_task_stats_t){0};
}

_Static_assert(offsetof(keel_os_sched_t, admission) == 0 && offsetof(admission_t, gate) == 0,
               "Kova thread scheduler admission gate");

size_t kova_os_sched_bytes(void) { return sizeof(keel_os_sched_t); }
keel_os_sched_t* kova_os_sched_current(void) { return current_os_mgr; }
void kova_os_sched_set_current(keel_os_sched_t* sched) { current_os_mgr = sched; }
void kova_os_sched_call(keel_coro_fn_t fn, void* arg) { fn(arg); }

bool kova_os_sched_start(keel_os_thread_fn_t fn, void* arg) {
    keel_os_thread_t thread;
    if (!keel_os_thread_start(&thread, fn, arg)) return false;
    kova_record_task_thread();
    keel_os_thread_detach(thread);
    return true;
}

keel_task_stats_t keel_os_sched_stats(keel_os_sched_t* sched) {
    return sched ? admission_stats(&sched->admission) : (keel_task_stats_t){0};
}
