#include "rt_sched_sysmon.h"

static KEEL_THREAD_LOCAL ws_worker_t* current_worker;

ws_worker_t* kova_sched_active_worker(void) {
    /* Compensation carriers share a logical worker, never its deque bottom. */
    ready_task_t* task = kova_sched_current_ready_task();
    if (task && !kova_sched_obs_running && !task->sched->local_obs)
        return &task->sched->workers[task->obs_owner->worker_id];
    return current_worker;
}

int64_t keel_vthread_worker_index(void) {
    ws_worker_t* w = kova_sched_active_worker();
    return w ? (int64_t)w->index : -1;
}

int64_t kova_ws_physical_worker_index(keel_ws_sched_t* sched) {
    return (sched && current_worker && current_worker->sched == &sched->ready)
        ? (int64_t)current_worker->index
        : -1;
}

void kova_sched_queue_task(ready_sched_t* sched, ready_task_t* task) {
    ws_worker_t* worker = current_worker;
    if (worker && worker->sched == sched &&
        kova_sched_deque_push(&worker->deque, (uintptr_t)task)) return;
    kova_sched_ready_push(&sched->injection, task, false);
}

/* A spare publishes new pins under the scheduler gate at envelope unbind. */
uintptr_t kova_ws_pin_owner(void) { return (uintptr_t)current_worker; }

/* A spare owns its pinned mailbox but never the logical worker's deque. */
uintptr_t kova_ws_owner(void) {
    return (uintptr_t)(kova_running_spare ? kova_running_spare->physical : current_worker);
}

/* Submissions select a worker with an atomic cursor so they remain safe
 * outside the scheduler gate. Only the worker touches its deque bottom.
 * Full rings fall back to mail. */
void kova_ws_submit(keel_ws_sched_t* pool, keel_sl_task_layout_t* task, bool wake) {
    ready_sched_t* sched = &pool->ready;
    ws_worker_t* owner = (ws_worker_t*)(uintptr_t)task->run.pin;
    unsigned lane = owner ? KEEL_MAIL_PINNED : KEEL_MAIL_STEALABLE;
    ws_worker_t* w = current_worker;
    bool local = w && w->sched == sched;
    if (owner) {
        w = owner;
    } else if (!local) {
        size_t index = atomic_fetch_add_explicit(&sched->inject_cursor, 1,
                                                 memory_order_relaxed) % sched->num_workers;
        if (sched->policy) {
            const keel_sched_submit_view_t view = {
                .worker_count = (uint32_t)sched->num_workers, .default_target = (uint32_t)index,
                .sched_deadline_ns = task->sched_deadline_ns,
                .sched_priority = task->sched_priority, .sched_flags = task->sched_flags,
            };
            uint32_t target = kova_sched_policy_choose_target(sched, &view);
            if (target < sched->num_workers) index = target;
        }
        w = &sched->workers[index];
    }
    if (!owner && sched->edf && kova_sched_edf_enqueue(w, task)) {
        kova_sched_idle_publish(sched, w, false);
        return;
    }
    if (!owner && local) {
        ready_task_t* empty = NULL;
        if ((wake && atomic_compare_exchange_strong_explicit(&w->run_next, &empty, sl_item(task),
                                                              memory_order_release, memory_order_relaxed)) ||
            kova_sched_deque_push(&w->deque, (uintptr_t)sl_item(task))) {
            kova_sched_idle_publish(sched, w, false);
            return;
        }
    }
    kova_sched_mail_push(w, lane, task);
    /* The shared epoch must broadcast pinned work to reach its owner. */
    kova_sched_idle_publish(sched, w, owner != NULL);
}

/* Stackless timer owners publish the next deadline outside the admission
 * gate so workers can skip timer promotion when nothing is due. Zero denotes
 * an empty deadline queue and becomes the UINT64_MAX sentinel. */
void kova_ws_set_next_timer(keel_ws_sched_t* pool, uint64_t deadline_ns) {
    if (!pool) return;
    atomic_store_explicit(&pool->ready.next_timer_ns,
                          deadline_ns ? deadline_ns : UINT64_MAX,
                          memory_order_release);
}

static ready_task_t* take_mail(ws_worker_t* w, unsigned lane) {
    keel_sl_task_layout_t* task = kova_sched_mail_try_pop(w, lane);
    return task ? sl_item(task) : NULL;
}

static ready_task_t* worker_take_run_next(ws_worker_t* worker) {
    if (!atomic_load_explicit(&worker->run_next, memory_order_relaxed)) return NULL;
    return atomic_exchange_explicit(&worker->run_next, NULL, memory_order_acq_rel);
}

/* Leave native peers for available workers without letting a native
 * deque entry hide a continuation. Never publish to a foreign bottom. */
static ready_task_t* take_deque(ws_worker_t* worker, bool steal, bool native) {
    ready_task_t* task = (ready_task_t*)(steal ? kova_sched_deque_steal(&worker->deque)
                                               : kova_sched_deque_pop(&worker->deque));
    if (task && !native && !((uintptr_t)task & SL_TAG)) {
        kova_sched_ready_push(&worker->sched->injection, task, false);
        kova_sched_publish_work_fast(worker->sched, false);
        return NULL;
    }
    return task;
}

static ready_task_t* worker_take(ws_worker_t* worker, bool* stolen, bool native) {
    ready_sched_t* sched = worker->sched;
    ++worker->pops;
    ready_task_t* cleanup = native ? kova_sched_ready_pop(&sched->cleanup, true) : NULL;
    if (cleanup) return cleanup;
    if (sched->edf) {
        keel_sl_task_layout_t* task = kova_sched_edf_try_take(worker);
        if (task) return sl_item(task);
    }
    /* Bypass the direct slot periodically so injected, queued, and
     * expired work cannot be starved by a wake-handoff ping-pong. */
    bool fair = worker->run_next_streak >= 15;
    if (fair) worker->run_next_streak = 0;
    if (!fair) {
        ready_task_t* direct = worker_take_run_next(worker);
        if (direct) {
            ++worker->run_next_streak;
            return direct;
        }
        worker->run_next_streak = 0;
    }
    ready_task_t* task = NULL;
    if ((worker->pops & 1) != 0) task = take_mail(worker, KEEL_MAIL_PINNED);
    if (!task && (fair || (worker->pops & 15) == 0)) {
        task = native ? kova_sched_ready_pop(&sched->injection, true) : NULL;
        if (!task) task = take_mail(worker, KEEL_MAIL_STEALABLE);
    }
    /* Periodically take the oldest item so one self-yielding continuation
     * cannot monopolize the bottom of a single-worker deque. */
    if (!task && (worker->pops & 15) == 0)
        task = take_deque(worker, true, native);
    if (!task) task = take_deque(worker, false, native);
    if (!task) task = take_mail(worker, KEEL_MAIL_PINNED);
    if (!task) task = take_mail(worker, KEEL_MAIL_STEALABLE);
    if (!task) task = native ? kova_sched_ready_pop(&sched->injection, true) : NULL;
    if (task) return task;
    /* The fair turn skipped the direct slot above; drain it before sleep. */
    task = worker_take_run_next(worker);
    if (task) return task;

    size_t victim = worker->index;
    /* Rotate the starting point only. Every peer still gets one probe. */
    if (sched->policy && sched->num_workers > 1) {
        const keel_sched_steal_view_t view = {
            .worker_count = (uint32_t)sched->num_workers, .thief = (uint32_t)worker->index,
            .default_victim = (uint32_t)((victim + 1) % sched->num_workers),
        };
        uint32_t choice = kova_sched_policy_choose_victim(sched, &view);
        if (choice < sched->num_workers && choice != worker->index)
            victim = choice ? choice - 1 : sched->num_workers - 1;
    }
    for (size_t i = 1; i < sched->num_workers; ++i) {
        if (++victim == sched->num_workers) victim = 0;
        if (victim == worker->index) {
            if (++victim == sched->num_workers) victim = 0;
        }
        ws_worker_t* target = &sched->workers[victim];
        task = take_deque(target, true, native);
        if (!task) task = take_mail(target, KEEL_MAIL_STEALABLE);
        if (!task) task = worker_take_run_next(target);
        if (task) {
            if ((uintptr_t)task & SL_TAG) kova_record_sl_steal();
            *stolen = true;
            return task;
        }
    }
    return NULL;
}

static void worker_count_dispatch(ws_worker_t* worker, bool stolen) {
    atomic_fetch_add_explicit(&worker->dispatch_count, 1, memory_order_relaxed);
    if (stolen) atomic_fetch_add_explicit(&worker->sched->admission.steal_count, 1,
                                          memory_order_relaxed);
}

/* admission.gate pins the attached scheduler through timer promotion. */
static uint64_t tick_stackless_locked(ready_sched_t* sched) {
    return sched->stackless ? sched->tick(sched->stackless, keel_monotonic_now_ns()) : 0;
}

static ready_task_t* worker_wait_for_work(ws_worker_t* worker) {
    ready_sched_t* sched = worker->sched;
    bool stolen = false;
    for (;;) {
        bool timer_due = false;
        if ((worker->pops & 15) == 0) {
            uint64_t next_timer = atomic_load_explicit(&sched->next_timer_ns,
                                                        memory_order_acquire);
            if (next_timer != UINT64_MAX) timer_due = next_timer <= keel_monotonic_now_ns();
        }
        if (!timer_due) {
            ready_task_t* fast = worker_take(worker, &stolen, true);
            if (fast) {
                worker_count_dispatch(worker, stolen);
                return fast;
            }
        }
        kova_sched_obs_boundary(&worker->obs);
        keel_os_mutex_lock(&sched->admission.gate);
        if (sched->stopped) {
            keel_os_mutex_unlock(&sched->admission.gate);
            return NULL;
        }
        /* Register before checking both timer and queue publications. */
        uint32_t epoch = kova_sched_idle_prepare(worker);
        uint64_t deadline = tick_stackless_locked(sched);
        keel_os_mutex_unlock(&sched->admission.gate);
        ready_task_t* task = worker_take(worker, &stolen, true);
        if (!task) {
            atomic_fetch_add_explicit(&worker->idle_wait_count, 1, memory_order_relaxed);
            atomic_store_explicit(&worker->sleeping, true, memory_order_relaxed);
            kova_sched_idle_wait(worker, epoch, kova_sched_obs_wait_deadline(&worker->obs, deadline));
            atomic_store_explicit(&worker->sleeping, false, memory_order_relaxed);
        }
        kova_sched_idle_cancel(worker);
        if (task) {
            worker_count_dispatch(worker, stolen);
            return task;
        }
    }
}

void kova_sched_worker_main(void* arg) {
    ws_worker_t* worker = arg;
    ready_sched_t* sched = worker->sched;
    keel_os_mutex_lock(&sched->admission.gate);
    ++sched->started;
    kova_sched_publish_work_fast(sched, true);
    keel_os_mutex_unlock(&sched->admission.gate);

    keel_heartbeat_attach();
    current_worker = worker;
    for (;;) {
        kova_sched_obs_boundary(&worker->obs);
        ready_task_t* task = worker_wait_for_work(worker);
        if (!task) break;
        /* Count occupied worker stacks, never queued jobs or reservations. */
        bool native = !((uintptr_t)task & SL_TAG);
        if (native) atomic_fetch_add_explicit(&sched->native_workers, 1, memory_order_relaxed);
        if (sched->sysmon) kova_sched_sysmon_progress(worker, true);
        kova_sched_dispatch_task(sched, &worker->obs, task);
        if (sched->sysmon) kova_sched_sysmon_progress(worker, false);
        if (native) atomic_fetch_sub_explicit(&sched->native_workers, 1, memory_order_relaxed);
    }
    current_worker = NULL;
    keel_heartbeat_detach();
}

bool kova_ws_runs_here(keel_ws_sched_t* sched) {
    ws_worker_t* cw = kova_sched_active_worker();
    return sched && cw && cw->sched == &sched->ready;
}

/* The original admission owns this task until dispatch retires it. The
 * carrier has its own TLS and heartbeat and never drives owner-only queues. */
static void run_native_peer(void* arg) {
    ready_task_t* task = arg;
    keel_heartbeat_attach();
    kova_sched_dispatch_task(task->sched, NULL, task);
    keel_heartbeat_detach();
}

bool kova_os_sched_start(keel_os_thread_fn_t fn, void* arg);

static bool start_native_peer(ready_sched_t* sched, ready_task_t* task) {
    bool handed_off = false;
    task->handoff = &handed_off;
    if (!kova_os_sched_start(run_native_peer, task)) {
        task->handoff = NULL;
        kova_sched_ready_push(task->admission_lane ? &sched->cleanup : &sched->injection, task, true);
        kova_sched_publish_work_fast(sched, false);
        return false;
    }
    /* Give a short callback its turn through return, yield or park. Bound
     * the handoff as foreign blocking calls need not reach a runtime park.
     * Once signalled the task itself may already have been recycled. */
    uint64_t until = keel_monotonic_now_ns() + 1000000;
    keel_os_mutex_lock(&sched->admission.gate);
    while (!handed_off && keel_os_cond_wait(&sched->admission.drained, &sched->admission.gate, until)) {}
    if (!handed_off) task->handoff = NULL;
    keel_os_mutex_unlock(&sched->admission.gate);
    return true;
}

/* Local yields serialize native callbacks. On a work-stealing worker a
 * native peer may park waiting for the yielding callback to resume. */
bool kova_sched_help_one(void) {
    static KEEL_THREAD_LOCAL unsigned depth;
    ready_task_t* caller = kova_sched_current_ready_task();
    if (!caller) return false;
    if (!kova_sched_obs_running) {
        keel_os_mutex_lock(&caller->sched->admission.gate);
        kova_sched_finish_handoff_locked(caller);
        keel_os_mutex_unlock(&caller->sched->admission.gate);
        return false;
    }
    // A synchronous park can keep this worker out of the dispatch loop
    // indefinitely. Service snapshot requests even at the nesting limit.
    kova_sched_obs_boundary(kova_sched_obs_running);
    if (depth >= 16) return false;
    ready_sched_t* sched = caller->sched;
    ws_worker_t* worker = sched->local_obs ? NULL : current_worker;
    if (worker) {
        keel_os_mutex_lock(&sched->admission.gate);
        tick_stackless_locked(sched);
        keel_os_mutex_unlock(&sched->admission.gate);
    }
    bool stolen = false;
    bool saturated = atomic_load_explicit(&sched->native_workers, memory_order_relaxed) == sched->num_workers;
    ready_task_t* task = worker ? worker_take(worker, &stolen, saturated) : kova_sched_local_take(sched);
    if (!task) {
        void* peer = atomic_load_explicit(&sched->local_peer, memory_order_acquire);
        return peer && sched->local_step(peer) > 0;
    }
    if ((worker || caller->park_committed) && !((uintptr_t)task & SL_TAG) && !task->owner_only) {
        if (!start_native_peer(sched, task)) return false;
        if (worker) worker_count_dispatch(worker, stolen);
        return true;
    }
    if (worker) worker_count_dispatch(worker, stolen);
    ++depth;
    kova_sched_dispatch_task(sched, kova_sched_obs_running, task);
    --depth;
    return true;
}
