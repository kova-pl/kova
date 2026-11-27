#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_keel_abi.h"

#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>
#if !defined(_WIN32)
#include <sched.h>
#include <unistd.h>
#endif

/* Ready work is intrusive and needs no allocation on wake or yield. A task
 * owns exactly one queue entry from publication until the next dispatch. */
typedef struct ready_sched ready_sched_t;
typedef struct ready_task {
    struct ready_task* prev;
    struct ready_task* next;
    ready_sched_t* sched;
    keel_exec_rec_t* rec;
    uint64_t sim_id;
} ready_task_t;

typedef struct {
    keel_os_mutex_t gate;
    ready_task_t* head;
    ready_task_t* tail;
} ready_queue_t;

typedef struct {
    keel_os_mutex_t gate;
    keel_os_cond_t drained;
    keel_task_stats_t stats;
    _Atomic uint64_t steal_count;
    size_t max_tasks;
    bool closing;
} admission_t;

#if defined(_MSC_VER) && !defined(__clang__)
typedef __declspec(align(64)) struct {
#else
typedef struct {
#endif
    ready_sched_t* sched;
    size_t index;
    keel_os_thread_t thread;
    ready_queue_t deque;
    /* Tier 3: tasks bound to this worker thaw here, never on a thief. */
    ready_queue_t frozen_ready;
    /* Frozen siblings that cannot thaw until the home stack is released by a
     * pinned owner. Never polled directly, so an unavailable stack cannot
     * turn the worker into a spin loop. */
    ready_queue_t waiting;
    /* Lazily acquired fixed-VA execution stack for freeze mode. */
    keel_stack_t* shared_stack;
    /* The task currently holding shared_stack across a nonterminal return.
     * While set, other tasks must not be bound or thawed onto that stack. */
    keel_exec_rec_t* shared_busy;
    /* Tasks frozen against shared_stack. Promotion is refused while nonzero
     * so the stack can never be lost to a sibling that still references it. */
    size_t frozen_count;
    keel_ws_worker_stats_t stats;
    _Atomic uint64_t dispatch_count;
    /* One L1-hot handoff slot. Only the owning worker publishes into it;
     * thieves may claim it with an exchange when the deque is empty. */
    _Atomic(ready_task_t*) run_next;
    uint32_t pops;
    uint32_t run_next_streak;
#if defined(_MSC_VER) && !defined(__clang__)
} ws_worker_t;
#else
} __attribute__((aligned(64))) ws_worker_t;
#endif

struct ready_sched {
    admission_t admission;
    keel_os_cond_t work_changed;
    _Atomic uint64_t work_epoch;
    atomic_int sleeping_workers;
    /* Wakes admit themselves here before publishing. Destroy waits for both
     * active tasks and this tail so no callback can touch freed state. */
    _Atomic size_t in_flight_wakes;
    atomic_size_t deadline_count;
    ready_queue_t injection;
    ready_queue_t local_frozen;
    ready_queue_t local_waiting;
    keel_deadline_queue_t deadlines;
    keel_stack_pool_t stacks;
    keel_sim_chaos_t* chaos;
    keel_stack_t* local_shared_stack;
    keel_exec_rec_t* local_shared_busy;
    size_t local_frozen_count;
    ws_worker_t* workers;
    size_t num_workers;
    size_t started;
    bool startup_failed;
    bool stopped;
    bool freeze_enabled;
};

struct keel_ws_sched { ready_sched_t ready; };
struct keel_local_sched {
    ready_sched_t ready;
    keel_os_thread_id_t owner;
    bool draining;
};
struct keel_os_sched { admission_t admission; };

static KEEL_THREAD_LOCAL ws_worker_t* current_worker;
static KEEL_THREAD_LOCAL keel_exec_rec_t* dispatching_rec;
static KEEL_THREAD_LOCAL keel_os_sched_t* current_os_mgr;
static KEEL_THREAD_LOCAL ready_task_t* chaos_task;

void keel_sim_chaos_checkpoint(unsigned points) {
    ready_task_t* task = chaos_task;
    if (!task || task->rec != keel_task_current_exec()) return;
    keel_sim_chaos_t* chaos = task->sched->chaos;
    uint64_t id = task->sim_id;
    if ((points & KEEL_SIM_CHAOS_YIELD_POINT) &&
        keel_sim_chaos_chance(chaos, chaos->yield_jitter_ppm)) {
        keel_sim_chaos_trace(chaos, KEEL_CHAOS_YIELD, id, 0);
        keel_coro_yield();
    }
    if ((points & KEEL_SIM_CHAOS_LOCK_POINT) &&
        keel_sim_chaos_chance(chaos, chaos->lock_contention_ppm)) {
        keel_sim_chaos_trace(chaos, KEEL_CHAOS_LOCK, id, 0);
        keel_coro_yield();
    }
    if ((points & KEEL_SIM_CHAOS_CANCEL_POINT) && !keel_task_exec_canceled(task->rec) &&
        keel_sim_chaos_chance(chaos, chaos->cancel_ppm)) {
        keel_sim_chaos_trace(chaos, KEEL_CHAOS_CANCEL, id, 0);
        keel_task_cancel_current();
    }
    if (!(points & KEEL_SIM_CHAOS_QUOTA_POINT)) return;
    if (keel_sim_chaos_chance(chaos, chaos->quota_trap_ppm)) {
        keel_sim_chaos_trace(chaos, KEEL_CHAOS_QUOTA, id, 0);
        keel_trap_with_kind(KEEL_TRAP_KIND_QUOTA_EXCEEDED, "simulation quota exceeded");
    }
    if (keel_sim_chaos_chance(chaos, chaos->budget_trap_ppm)) {
        keel_sim_chaos_trace(chaos, KEEL_CHAOS_BUDGET, id, 0);
        keel_trap_with_kind(KEEL_TRAP_KIND_QUOTA_EXCEEDED, "simulation budget exhausted");
    }
}

int64_t keel_vthread_worker_index(void) {
    return current_worker ? (int64_t)current_worker->index : -1;
}

static bool admission_init(admission_t* admission, size_t max_tasks) {
    admission->max_tasks = max_tasks;
    atomic_init(&admission->steal_count, 0);
    if (!keel_os_mutex_init(&admission->gate)) return false;
    if (keel_os_cond_init(&admission->drained)) return true;
    keel_os_mutex_destroy(&admission->gate);
    return false;
}

static void admission_destroy(admission_t* admission) {
    keel_os_cond_destroy(&admission->drained);
    keel_os_mutex_destroy(&admission->gate);
}

static keel_spawn_err_t admission_status(const admission_t* admission) {
    if (admission->closing) return KEEL_SPAWN_SHUTTING_DOWN;
    if (admission->max_tasks && admission->stats.active_tasks >= admission->max_tasks) {
        return KEEL_SPAWN_OVERLOADED;
    }
    return KEEL_SPAWN_OK;
}

static void admission_accept(admission_t* admission) {
    ++admission->stats.spawned_total;
    ++admission->stats.active_tasks;
}

static void admission_complete(admission_t* admission) {
    keel_os_mutex_lock(&admission->gate);
    ++admission->stats.completed_total;
    if (--admission->stats.active_tasks == 0) keel_os_cond_broadcast(&admission->drained);
    keel_os_mutex_unlock(&admission->gate);
}

static bool admission_wait(admission_t* admission, uint64_t deadline_ns) {
    keel_os_mutex_lock(&admission->gate);
    while (admission->stats.active_tasks &&
           keel_os_cond_wait(&admission->drained, &admission->gate, deadline_ns)) {
        /* Completion and timeouts both recheck the drain predicate. */
    }
    bool idle = admission->stats.active_tasks == 0;
    keel_os_mutex_unlock(&admission->gate);
    return idle;
}

static void admission_close(admission_t* admission) {
    keel_os_mutex_lock(&admission->gate);
    admission->closing = true;
    keel_os_mutex_unlock(&admission->gate);
}

static keel_task_stats_t admission_stats(admission_t* admission) {
    keel_os_mutex_lock(&admission->gate);
    keel_task_stats_t result = admission->stats;
    result.steal_count = atomic_load_explicit(&admission->steal_count, memory_order_relaxed);
    keel_os_mutex_unlock(&admission->gate);
    return result;
}

static void ready_push(ready_queue_t* queue, ready_task_t* task, bool at_head) {
    keel_os_mutex_lock(&queue->gate);
    if (at_head) {
        task->prev = NULL;
        task->next = queue->head;
        if (queue->head) queue->head->prev = task;
        else queue->tail = task;
        queue->head = task;
    } else {
        task->prev = queue->tail;
        task->next = NULL;
        if (queue->tail) queue->tail->next = task;
        else queue->head = task;
        queue->tail = task;
    }
    keel_os_mutex_unlock(&queue->gate);
}

static ready_task_t* ready_pop(ready_queue_t* queue, bool at_head) {
    keel_os_mutex_lock(&queue->gate);
    ready_task_t* task = at_head ? queue->head : queue->tail;
    if (task) {
        if (task->prev) task->prev->next = task->next;
        else queue->head = task->next;
        if (task->next) task->next->prev = task->prev;
        else queue->tail = task->prev;
        task->prev = task->next = NULL;
    }
    keel_os_mutex_unlock(&queue->gate);
    return task;
}

static bool ready_sched_init(ready_sched_t* sched, size_t max_tasks) {
    if (!admission_init(&sched->admission, max_tasks)) return false;
    if (!keel_os_cond_init(&sched->work_changed)) goto fail_admission;
    if (!keel_os_mutex_init(&sched->injection.gate)) goto fail_work;
    if (!keel_os_mutex_init(&sched->local_frozen.gate)) goto fail_injection;
    if (!keel_os_mutex_init(&sched->local_waiting.gate)) goto fail_local_frozen;
    atomic_init(&sched->work_epoch, 0);
    atomic_init(&sched->sleeping_workers, 0);
    atomic_init(&sched->in_flight_wakes, 0);
    atomic_init(&sched->deadline_count, 0);
    size_t watermark = 8;
    const char* env_watermark = getenv("KEEL_STACK_RECLAIM_WATERMARK");
    if (env_watermark && *env_watermark) {
        char* end = NULL;
        unsigned long parsed = strtoul(env_watermark, &end, 10);
        if (end && end != env_watermark) watermark = (size_t)parsed;
    }
    if (!keel_stack_pool_init(&sched->stacks, 64, watermark)) goto fail_local_waiting;
#if KEEL_CORO_FREEZE_SUPPORTED
    const char* env_freeze = getenv("KEEL_CORO_FREEZE");
    sched->freeze_enabled = !sched->stacks.slab && env_freeze && *env_freeze &&
                            strcmp(env_freeze, "0") != 0;
#endif
    return true;

fail_local_waiting:
    keel_os_mutex_destroy(&sched->local_waiting.gate);
fail_local_frozen:
    keel_os_mutex_destroy(&sched->local_frozen.gate);
fail_injection:
    keel_os_mutex_destroy(&sched->injection.gate);
fail_work:
    keel_os_cond_destroy(&sched->work_changed);
fail_admission:
    admission_destroy(&sched->admission);
    return false;
}

/* Destroy may race a waker that published the last task but has not yet
 * returned. Spin only across that tiny tail, after active_tasks is already
 * zero, so the retry cannot observe a task that could publish more work. */
static bool ready_sched_wait_wakes(ready_sched_t* sched, uint64_t deadline_ns) {
    while (atomic_load_explicit(&sched->in_flight_wakes, memory_order_acquire) != 0) {
        if (deadline_ns && keel_monotonic_now_ns() >= deadline_ns) return false;
#if defined(_WIN32)
        SwitchToThread();
#else
        sched_yield();
#endif
    }
    return true;
}

static void ready_sched_destroy(ready_sched_t* sched) {
    (void)ready_sched_wait_wakes(sched, 0);
    if (sched->local_shared_stack) {
        keel_stack_release(&sched->stacks, sched->local_shared_stack);
        sched->local_shared_stack = NULL;
    }
    keel_stack_pool_destroy(&sched->stacks);
    keel_os_mutex_destroy(&sched->local_waiting.gate);
    keel_os_mutex_destroy(&sched->local_frozen.gate);
    keel_os_mutex_destroy(&sched->injection.gate);
    keel_os_cond_destroy(&sched->work_changed);
    admission_destroy(&sched->admission);
}

/* Called with the idle gate held. Workers never hold a deque lock while
 * acquiring that gate. */
static void publish_work_locked(ready_sched_t* sched) {
    atomic_fetch_add_explicit(&sched->work_epoch, 1, memory_order_seq_cst);
    if (atomic_load_explicit(&sched->sleeping_workers, memory_order_seq_cst) > 0) {
        keel_os_cond_signal(&sched->work_changed);
    }
}

/* Wake publication for a caller that does not hold the admission gate. The
 * epoch bump is the Dekker side of the sleep handshake; the sleeper rechecks
 * it after publishing sleeping_workers. Only the rare sleeping case needs the
 * gate, and the recheck there closes the signal window. */
static void publish_work_fast(ready_sched_t* sched, bool broadcast) {
    atomic_fetch_add_explicit(&sched->work_epoch, 1, memory_order_seq_cst);
    if (atomic_load_explicit(&sched->sleeping_workers, memory_order_seq_cst) == 0) return;
    keel_os_mutex_lock(&sched->admission.gate);
    if (atomic_load_explicit(&sched->sleeping_workers, memory_order_seq_cst) > 0) {
        if (broadcast) keel_os_cond_broadcast(&sched->work_changed);
        else keel_os_cond_signal(&sched->work_changed);
    }
    keel_os_mutex_unlock(&sched->admission.gate);
}

static void queue_task(ready_sched_t* sched, ready_task_t* task, bool resumed) {
    ws_worker_t* worker = current_worker;
    if (worker && worker->sched == sched) {
        /* New local work is LIFO. Resumed work goes on the steal side so
         * yielding gives other local tasks a chance, even with one worker. */
        ready_push(&worker->deque, task, resumed);
    } else {
        ready_push(&sched->injection, task, false);
    }
}

static void publish_task_locked(ready_sched_t* sched, ready_task_t* task, bool resumed) {
    queue_task(sched, task, resumed);
    publish_work_locked(sched);
}

static void ready_task_woken(void* owner, keel_exec_rec_t* rec) {
    ready_task_t* task = owner;
    ready_sched_t* sched = task->sched;
    /* The task cannot run until this callback publishes it, so active_tasks
     * is still nonzero. Registering before publication lets destroy reject
     * active==0 while the callback still has a pointer to sched. */
    atomic_fetch_add_explicit(&sched->in_flight_wakes, 1, memory_order_acq_rel);
    if (task->sim_id) keel_sim_chaos_trace(sched->chaos, KEEL_CHAOS_READY, task->sim_id, 0);
    void* home = keel_exec_home(rec);
    if (home) {
        /* A frozen or promoted task is bound to its home fixed-VA stack, so
         * only that worker (or the local owner) may dispatch it. */
        bool worker_home = keel_exec_home_is_worker(rec);
        if (worker_home) ready_push(&((ws_worker_t*)home)->frozen_ready, task, true);
        else ready_push(&sched->local_frozen, task, true);
        /* A worker-homed task is only visible to one specific sleeper, so a
         * single wakeup could land on the wrong worker and strand it. */
        publish_work_fast(sched, worker_home);
    } else {
        ws_worker_t* worker = current_worker;
        /* Re-publishing the task that just yielded must remain on the steal
         * side, or it can never migrate. A task waking a different carrier
         * gets the direct handoff. */
        if (worker && worker->sched == sched && dispatching_rec != rec) {
            ready_task_t* prev = atomic_exchange_explicit(&worker->run_next, task,
                                                          memory_order_acq_rel);
            if (prev) ready_push(&worker->deque, prev, true);
        } else {
            queue_task(sched, task, true);
        }
        publish_work_fast(sched, false);
    }
    atomic_fetch_sub_explicit(&sched->in_flight_wakes, 1, memory_order_release);
}

static void ready_deadline_add(void* owner, keel_wake_target_t* target, uint64_t deadline_ns) {
    ready_sched_t* sched = ((ready_task_t*)owner)->sched;
    keel_os_mutex_lock(&sched->admission.gate);
    uint64_t previous = keel_deadline_next(&sched->deadlines);
    keel_deadline_insert(&sched->deadlines, target, deadline_ns);
    atomic_fetch_add_explicit(&sched->deadline_count, 1, memory_order_relaxed);
    if (!previous || deadline_ns < previous) publish_work_locked(sched);
    keel_os_mutex_unlock(&sched->admission.gate);
}

static void ready_deadline_remove(void* owner, keel_wake_target_t* target) {
    ready_sched_t* sched = ((ready_task_t*)owner)->sched;
    keel_os_mutex_lock(&sched->admission.gate);
    if (keel_deadline_remove(&sched->deadlines, target)) {
        atomic_fetch_sub_explicit(&sched->deadline_count, 1, memory_order_relaxed);
    }
    keel_os_mutex_unlock(&sched->admission.gate);
}

static keel_wake_target_t* ready_deadline_pop_locked(ready_sched_t* sched, uint64_t now_ns) {
    keel_wake_target_t* target = keel_deadline_pop(&sched->deadlines, now_ns);
    if (target) atomic_fetch_sub_explicit(&sched->deadline_count, 1, memory_order_relaxed);
    return target;
}

static const keel_exec_scheduler_ops_t ready_ops = {
    ready_task_woken, ready_deadline_add, ready_deadline_remove,
};

static keel_spawn_err_t ready_sched_spawn(ready_sched_t* sched, keel_coro_fn_t fn, void* arg) {
    admission_t* admission = &sched->admission;
    keel_os_mutex_lock(&admission->gate);
    keel_spawn_err_t status = admission_status(admission);
    if (status == KEEL_SPAWN_OK) {
        ready_task_t* task = calloc(1, sizeof(*task));
        if (task) {
            task->rec = sched->freeze_enabled
                ? keel_exec_create_deferred(fn, arg, &sched->stacks)
                : keel_exec_create(fn, arg, &sched->stacks);
        }
        if (task && task->rec) {
            task->sched = sched;
            keel_exec_attach(task->rec, task, &ready_ops);
            admission_accept(admission);
            if (sched->chaos) {
                task->sim_id = admission->stats.spawned_total;
                ++sched->chaos->leaked_tasks;
                keel_sim_chaos_trace(sched->chaos, KEEL_CHAOS_SPAWN, task->sim_id, 0);
            }
            publish_task_locked(sched, task, false);
        } else {
            free(task);
            status = KEEL_SPAWN_OVERLOADED;
        }
    }
    keel_os_mutex_unlock(&admission->gate);
    return status;
}

static void dispatch_task(ready_sched_t* sched, ws_worker_t* worker, ready_task_t* task,
                          keel_machine_ctx_t* machine) {
    keel_exec_rec_t* rec = task->rec;
    keel_stack_t** shared = worker ? &worker->shared_stack : &sched->local_shared_stack;
    ready_queue_t* frozen_ready = worker ? &worker->frozen_ready : &sched->local_frozen;
    ready_queue_t* waiting = worker ? &worker->waiting : &sched->local_waiting;
    keel_exec_rec_t** busy = worker ? &worker->shared_busy : &sched->local_shared_busy;
    size_t* frozen_count = worker ? &worker->frozen_count : &sched->local_frozen_count;
    /* Eligibility is captured at spawn. Toggling the scheduler flag only
     * changes future spawns, so an in-flight deferred task never reaches the
     * dispatcher without a stack. */
    const bool freezable = keel_exec_freezable(rec);
    if (freezable) {
        if (!keel_exec_home(rec)) {
            if (*busy) {
                ready_push(waiting, task, false);
                return;
            }
            if (!*shared) *shared = keel_stack_acquire(&sched->stacks);
            if (!*shared) {
                ready_push(frozen_ready, task, false);
                return;
            }
            keel_exec_bind_shared(rec, *shared, worker ? (void*)worker : (void*)sched,
                                  worker != NULL);
        } else if (keel_exec_is_frozen(rec)) {
            if (*busy) {
                /* The home stack is leased to a task that returned pinned or
                 * unpromotable. Keep this slice parked until that lease ends
                 * instead of spinning on an impossible thaw. */
                ready_push(waiting, task, false);
                return;
            }
            if (!*shared) *shared = keel_stack_acquire(&sched->stacks);
            if (!*shared) {
                ready_push(frozen_ready, task, false);
                return;
            }
            if (!keel_exec_thaw(rec, *shared)) {
                /* Defensive: a stack mismatch means the home stack was lost.
                 * Park the slice rather than burning the worker on retries. */
                ready_push(waiting, task, false);
                return;
            }
            if (*frozen_count) --*frozen_count;
        } else if (keel_exec_on_shared_stack(rec)) {
            if (*busy && *busy != rec) {
                ready_push(waiting, task, false);
                return;
            }
        }
        if (keel_exec_on_shared_stack(rec)) *busy = rec;
    }
    const bool was_on_shared = freezable && keel_exec_on_shared_stack(rec);
    keel_exec_rec_t* previous_dispatch = dispatching_rec;
    ready_task_t* previous_chaos_task = chaos_task;
    keel_sim_chaos_t* chaos = sched->chaos;
    chaos_task = chaos ? task : NULL;
    dispatching_rec = rec;
    if (chaos) {
        ++chaos->dispatches;
        keel_sim_chaos_trace(chaos, KEEL_CHAOS_DISPATCH, task->sim_id, keel_task_exec_canceled(rec));
    }
    bool finished = keel_exec_dispatch(rec, machine);
    dispatching_rec = previous_dispatch;
    chaos_task = previous_chaos_task;
    if (chaos) {
        keel_sim_chaos_trace(chaos, finished ? KEEL_CHAOS_COMPLETE : KEEL_CHAOS_SUSPEND,
                             task->sim_id, 0);
        if (finished) {
            --chaos->leaked_tasks;
            if (*keel_carrier_cleanup_slot(rec)) {
                keel_sim_chaos_observe(chaos, KEEL_SIM_CHAOS_CLEANUP_MISMATCH, task->sim_id, 0);
            }
        }
    }
    if (finished) {
        if (was_on_shared) *busy = NULL;
        keel_exec_dispose(rec);
        free(task);
        admission_complete(&sched->admission);
        if (was_on_shared) {
            while ((task = ready_pop(waiting, true))) ready_task_woken(task, task->rec);
        }
        return;
    }
    if (!freezable) return;

    if (was_on_shared && keel_exec_is_frozen(rec)) ++*frozen_count;

    if (!keel_exec_on_shared_stack(rec)) {
        /* Frozen or promoted: the home stack is no longer occupied. */
        if (was_on_shared) {
            *busy = NULL;
            while ((task = ready_pop(waiting, true))) ready_task_woken(task, task->rec);
        }
        return;
    }

    if (*frozen_count == 0) {
        /* Pinned mid-flight, or the inline freeze copy failed. The task keeps
         * its fixed-VA stack and the home acquires a fresh one. Safe only when
         * no frozen sibling still references the old stack. */
        keel_exec_promote(rec);
        *busy = NULL;
        if (*shared) {
            keel_stack_t* replacement = keel_stack_acquire(&sched->stacks);
            if (replacement) {
                *shared = replacement;
                keel_stack_pool_note_pin_promotion(&sched->stacks);
            } else {
                *shared = NULL;
            }
        }
        while ((task = ready_pop(waiting, true))) ready_task_woken(task, task->rec);
    } else {
        /* Frozen siblings still point at this stack. Keep it bound to the home
         * and let the worker run only its owner until the lease is released. */
        *busy = rec;
    }
}

static ready_task_t* worker_take(ws_worker_t* worker, bool* stolen) {
    ready_sched_t* sched = worker->sched;
    ++worker->pops;
    /* Bypass the direct slot periodically so frozen, injected, queued, and
     * expired work cannot be starved by a wake-handoff ping-pong. */
    bool fair = worker->run_next_streak >= 15;
    if (fair) worker->run_next_streak = 0;
    if (!fair) {
        ready_task_t* direct = atomic_exchange_explicit(&worker->run_next, NULL,
                                                        memory_order_acq_rel);
        if (direct) {
            ++worker->run_next_streak;
            return direct;
        }
        worker->run_next_streak = 0;
    }
    /* Thawing own frozen tasks first keeps every home stack hot and avoids a
     * task being stranded behind stealable work. */
    ready_task_t* task = ready_pop(&worker->frozen_ready, true);
    if (!task && (fair || (worker->pops & 31) == 0)) {
        task = ready_pop(&sched->injection, true);
    }
    if (!task) task = ready_pop(&worker->deque, false);
    if (!task) task = ready_pop(&sched->injection, true);
    if (task) return task;
    /* The fair turn skipped the direct slot above; drain it before sleep. */
    task = atomic_exchange_explicit(&worker->run_next, NULL, memory_order_acq_rel);
    if (task) return task;

    size_t victim = worker->index;
    for (size_t i = 1; i < sched->num_workers; ++i) {
        if (++victim == sched->num_workers) victim = 0;
        ws_worker_t* target = &sched->workers[victim];
        task = ready_pop(&target->deque, true);
        if (!task) {
            task = atomic_exchange_explicit(&target->run_next, NULL, memory_order_acq_rel);
        }
        if (task) {
            *stolen = true;
            return task;
        }
    }
    return NULL;
}

static ready_task_t* worker_wait_for_work(ws_worker_t* worker, keel_wake_target_t** expired) {
    ready_sched_t* sched = worker->sched;
    bool stolen = false;
    *expired = NULL;
    if ((worker->pops & 15) == 0 &&
        atomic_load_explicit(&sched->deadline_count, memory_order_relaxed) > 0) {
        keel_os_mutex_lock(&sched->admission.gate);
        *expired = ready_deadline_pop_locked(sched, keel_monotonic_now_ns());
        keel_os_mutex_unlock(&sched->admission.gate);
    }
    ready_task_t* task = worker_take(worker, &stolen);
    if (task) {
        atomic_fetch_add_explicit(&worker->dispatch_count, 1, memory_order_relaxed);
        if (stolen) atomic_fetch_add_explicit(&sched->admission.steal_count, 1,
                                              memory_order_relaxed);
        return task;
    }
    if (*expired) return NULL;
    keel_os_mutex_lock(&sched->admission.gate);
    for (;;) {
        *expired = ready_deadline_pop_locked(sched, keel_monotonic_now_ns());
        if (*expired || task || sched->stopped) break;
        /* Close the gap between the optimistic poll and the sleep commit. */
        task = worker_take(worker, &stolen);
        if (task) break;
        uint64_t epoch = atomic_load_explicit(&sched->work_epoch, memory_order_seq_cst);
        uint64_t deadline = keel_deadline_next(&sched->deadlines);
        worker->stats.sleeping = true;
        atomic_fetch_add_explicit(&sched->sleeping_workers, 1, memory_order_seq_cst);
        /* A publisher that observed zero sleepers publishes without taking
         * the admission gate. Recheck after announcing the sleep so such a
         * task is never lost. */
        task = worker_take(worker, &stolen);
        if (task) {
            atomic_fetch_sub_explicit(&sched->sleeping_workers, 1, memory_order_seq_cst);
            worker->stats.sleeping = false;
            break;
        }
        bool changed = epoch != atomic_load_explicit(&sched->work_epoch, memory_order_seq_cst);
        if (!changed && !sched->stopped) {
            do {
                ++worker->stats.idle_wait_count;
            } while (keel_os_cond_wait(&sched->work_changed, &sched->admission.gate, deadline) &&
                     epoch == atomic_load_explicit(&sched->work_epoch, memory_order_seq_cst));
        }
        atomic_fetch_sub_explicit(&sched->sleeping_workers, 1, memory_order_seq_cst);
        worker->stats.sleeping = false;
        if (!task && changed) continue;
    }
    if (task) {
        atomic_fetch_add_explicit(&worker->dispatch_count, 1, memory_order_relaxed);
        if (stolen) atomic_fetch_add_explicit(&sched->admission.steal_count, 1,
                                              memory_order_relaxed);
    }
    keel_os_mutex_unlock(&sched->admission.gate);
    return task;
}

static void worker_main(void* arg) {
    ws_worker_t* worker = arg;
    ready_sched_t* sched = worker->sched;
    keel_machine_ctx_t machine = {0};
    bool converted;
    bool prepared = keel_stack_enter_thread(&machine, &converted);
    keel_os_mutex_lock(&sched->admission.gate);
    ++sched->started;
    if (!prepared) sched->startup_failed = true;
    keel_os_cond_broadcast(&sched->work_changed);
    keel_os_mutex_unlock(&sched->admission.gate);
    if (!prepared) return;

    current_worker = worker;
    for (;;) {
        keel_wake_target_t* expired;
        ready_task_t* task = worker_wait_for_work(worker, &expired);
        if (!task && !expired) break;
        if (expired) keel_deadline_deliver(expired);
        if (task) dispatch_task(sched, worker, task, &machine);
    }
    current_worker = NULL;
    keel_stack_leave_thread(converted);
}

static void workers_stop(ready_sched_t* sched, size_t started) {
    keel_os_mutex_lock(&sched->admission.gate);
    sched->stopped = true;
    atomic_fetch_add_explicit(&sched->work_epoch, 1, memory_order_relaxed);
    keel_os_cond_broadcast(&sched->work_changed);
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

keel_ws_sched_t* keel_ws_sched_create(size_t num_workers, size_t max_tasks) {
    keel_ws_sched_t* manager = calloc(1, sizeof(*manager));
    if (!manager) return NULL;
    ready_sched_t* sched = &manager->ready;
    if (!ready_sched_init(sched, max_tasks)) {
        free(manager);
        return NULL;
    }
    sched->num_workers = num_workers ? num_workers : default_workers();
    sched->workers = calloc(sched->num_workers, sizeof(*sched->workers));
    size_t initialized = 0, started = 0;
    if (!sched->workers) goto fail;
    for (; initialized < sched->num_workers; ++initialized) {
        ws_worker_t* worker = &sched->workers[initialized];
        worker->sched = sched;
        worker->index = initialized;
        atomic_init(&worker->run_next, NULL);
        if (!keel_os_mutex_init(&worker->deque.gate)) goto fail;
        if (!keel_os_mutex_init(&worker->frozen_ready.gate)) goto fail;
        if (!keel_os_mutex_init(&worker->waiting.gate)) goto fail;
    }
    for (; started < sched->num_workers; ++started) {
        ws_worker_t* worker = &sched->workers[started];
        if (!keel_os_worker_start(&worker->thread, worker_main, worker)) goto fail;
    }
    keel_os_mutex_lock(&sched->admission.gate);
    while (sched->started != started) {
        keel_os_cond_wait(&sched->work_changed, &sched->admission.gate, 0);
    }
    bool failed = sched->startup_failed;
    keel_os_mutex_unlock(&sched->admission.gate);
    if (!failed) return manager;

fail:
    if (started) workers_stop(sched, started);
    for (size_t i = 0; i < initialized; ++i) {
        keel_os_mutex_destroy(&sched->workers[i].deque.gate);
        keel_os_mutex_destroy(&sched->workers[i].frozen_ready.gate);
        keel_os_mutex_destroy(&sched->workers[i].waiting.gate);
    }
    free(sched->workers);
    ready_sched_destroy(sched);
    free(manager);
    return NULL;
}

keel_spawn_err_t keel_ws_sched_spawn(keel_ws_sched_t* sched, keel_coro_fn_t fn, void* arg) {
    return sched ? ready_sched_spawn(&sched->ready, fn, arg) : KEEL_SPAWN_SHUTTING_DOWN;
}

bool keel_ws_sched_wait_idle(keel_ws_sched_t* sched, uint64_t deadline_ns) {
    if (!sched || (current_worker && current_worker->sched == &sched->ready)) return false;
    return admission_wait(&sched->ready.admission, deadline_ns) &&
           ready_sched_wait_wakes(&sched->ready, deadline_ns);
}

void keel_ws_sched_destroy(keel_ws_sched_t* sched) {
    if (!sched) return;
    admission_close(&sched->ready.admission);
    if (!keel_ws_sched_wait_idle(sched, 0)) abort();
    workers_stop(&sched->ready, sched->ready.num_workers);
    for (size_t i = 0; i < sched->ready.num_workers; ++i) {
        if (sched->ready.workers[i].shared_stack) {
            keel_stack_release(&sched->ready.stacks, sched->ready.workers[i].shared_stack);
            sched->ready.workers[i].shared_stack = NULL;
        }
        keel_os_mutex_destroy(&sched->ready.workers[i].deque.gate);
        keel_os_mutex_destroy(&sched->ready.workers[i].frozen_ready.gate);
        keel_os_mutex_destroy(&sched->ready.workers[i].waiting.gate);
    }
    free(sched->ready.workers);
    ready_sched_destroy(&sched->ready);
    free(sched);
}

keel_task_stats_t keel_ws_sched_stats(keel_ws_sched_t* sched) {
    return sched ? admission_stats(&sched->ready.admission) : (keel_task_stats_t){0};
}

keel_stack_stats_t keel_ws_sched_stack_stats(keel_ws_sched_t* sched) {
    return sched ? keel_stack_pool_stats(&sched->ready.stacks) : (keel_stack_stats_t){0};
}

keel_coro_slab_stats_t keel_ws_sched_slab_stats(keel_ws_sched_t* sched) {
    return keel_stack_pool_slab_stats(sched ? &sched->ready.stacks : NULL);
}

size_t keel_ws_sched_num_workers(const keel_ws_sched_t* sched) {
    return sched ? sched->ready.num_workers : 0;
}

void keel_ws_sched_set_freeze(keel_ws_sched_t* sched, bool enabled) {
    if (!sched) return;
#if KEEL_CORO_FREEZE_SUPPORTED
    sched->ready.freeze_enabled = enabled && !sched->ready.stacks.slab;
#else
    (void)enabled;
    sched->ready.freeze_enabled = false;
#endif
}

size_t keel_ws_sched_reclaim_idle_stacks(keel_ws_sched_t* sched) {
    return sched ? keel_stack_pool_reclaim_all(&sched->ready.stacks) : 0;
}

bool keel_ws_sched_worker_stats(keel_ws_sched_t* sched, size_t index, keel_ws_worker_stats_t* out) {
    if (!sched || !out || index >= sched->ready.num_workers) return false;
    keel_os_mutex_lock(&sched->ready.admission.gate);
    *out = sched->ready.workers[index].stats;
    out->dispatch_count = atomic_load_explicit(&sched->ready.workers[index].dispatch_count,
                                               memory_order_relaxed);
    keel_os_mutex_unlock(&sched->ready.admission.gate);
    return true;
}

keel_local_sched_t* keel_local_sched_create(size_t max_tasks) {
    keel_local_sched_t* sched = calloc(1, sizeof(*sched));
    if (!sched) return NULL;
    if (!ready_sched_init(&sched->ready, max_tasks)) {
        free(sched);
        return NULL;
    }
    sched->owner = keel_os_thread_id();
    return sched;
}

keel_spawn_err_t keel_local_sched_spawn(keel_local_sched_t* sched, keel_coro_fn_t fn, void* arg) {
    return sched ? ready_sched_spawn(&sched->ready, fn, arg) : KEEL_SPAWN_SHUTTING_DOWN;
}

bool keel_sim_chaos_attach(keel_local_sched_t* manager, keel_sim_chaos_t* chaos) {
    if (!manager || !keel_os_thread_is_current(manager->owner) || manager->draining) return false;
    ready_sched_t* sched = &manager->ready;
    keel_os_mutex_lock(&sched->admission.gate);
    bool idle = !sched->admission.stats.active_tasks &&
                !atomic_load_explicit(&sched->in_flight_wakes, memory_order_acquire);
    if (idle && (!chaos || !chaos->leaked_tasks)) {
        sched->chaos = chaos;
        if (chaos) sched->freeze_enabled = false;
    } else {
        idle = false;
    }
    keel_os_mutex_unlock(&sched->admission.gate);
    return idle;
}

static ready_task_t* local_take(ready_sched_t* sched) {
    ready_task_t* task = ready_pop(&sched->local_frozen, true);
    if (task) return task;
    keel_sim_chaos_t* chaos = sched->chaos;
    /* A periodic FIFO turn bounds starvation even at 100% jitter. */
    bool jitter = chaos && (chaos->dispatches & 15) != 15 &&
                  keel_sim_chaos_chance(chaos, chaos->yield_jitter_ppm);
    task = ready_pop(&sched->injection, !jitter);
    if (task && jitter) keel_sim_chaos_trace(chaos, KEEL_CHAOS_QUEUE_JITTER, task->sim_id, 0);
    return task;
}

bool keel_local_sched_wait_idle(keel_local_sched_t* manager, uint64_t deadline_ns) {
    if (!manager || !keel_os_thread_is_current(manager->owner) || manager->draining) return false;
    ready_sched_t* sched = &manager->ready;
    keel_machine_ctx_t machine = {0};
    bool converted;
    if (!keel_stack_enter_thread(&machine, &converted)) return false;
    manager->draining = true;
    keel_os_mutex_lock(&sched->admission.gate);
    while (sched->admission.stats.active_tasks) {
        uint64_t now = keel_monotonic_now_ns();
        if (deadline_ns && now >= deadline_ns) break;
        keel_wake_target_t* expired = ready_deadline_pop_locked(sched, now);
        if (expired) {
            keel_os_mutex_unlock(&sched->admission.gate);
            keel_deadline_deliver(expired);
            keel_os_mutex_lock(&sched->admission.gate);
            continue;
        }
        ready_task_t* task = local_take(sched);
        if (task) {
            keel_os_mutex_unlock(&sched->admission.gate);
            dispatch_task(sched, NULL, task, &machine);
            keel_os_mutex_lock(&sched->admission.gate);
        } else {
            uint64_t next = keel_deadline_next(&sched->deadlines);
            if (deadline_ns && (!next || deadline_ns < next)) next = deadline_ns;
            uint64_t epoch = atomic_load_explicit(&sched->work_epoch, memory_order_seq_cst);
            atomic_fetch_add_explicit(&sched->sleeping_workers, 1, memory_order_seq_cst);
            /* A publisher may have observed zero sleepers and skipped the
             * gate, so recheck after announcing this sleeper. */
            task = local_take(sched);
            if (task) {
                atomic_fetch_sub_explicit(&sched->sleeping_workers, 1, memory_order_seq_cst);
                keel_os_mutex_unlock(&sched->admission.gate);
                dispatch_task(sched, NULL, task, &machine);
                keel_os_mutex_lock(&sched->admission.gate);
                continue;
            }
            bool changed = epoch != atomic_load_explicit(&sched->work_epoch,
                                                         memory_order_seq_cst);
            if (!changed) {
                keel_os_cond_wait(&sched->work_changed, &sched->admission.gate, next);
            }
            atomic_fetch_sub_explicit(&sched->sleeping_workers, 1, memory_order_seq_cst);
            if (changed) continue;
        }
    }
    bool idle = sched->admission.stats.active_tasks == 0;
    keel_os_mutex_unlock(&sched->admission.gate);
    if (idle) idle = ready_sched_wait_wakes(sched, deadline_ns);
    manager->draining = false;
    keel_stack_leave_thread(converted);
    return idle;
}

void keel_local_sched_destroy(keel_local_sched_t* sched) {
    if (!sched) return;
    admission_close(&sched->ready.admission);
    if (!keel_local_sched_wait_idle(sched, 0)) abort();
    ready_sched_destroy(&sched->ready);
    free(sched);
}

keel_task_stats_t keel_local_sched_stats(keel_local_sched_t* sched) {
    return sched ? admission_stats(&sched->ready.admission) : (keel_task_stats_t){0};
}

keel_stack_stats_t keel_local_sched_stack_stats(keel_local_sched_t* sched) {
    return sched ? keel_stack_pool_stats(&sched->ready.stacks) : (keel_stack_stats_t){0};
}

keel_coro_slab_stats_t keel_local_sched_slab_stats(keel_local_sched_t* sched) {
    return keel_stack_pool_slab_stats(sched ? &sched->ready.stacks : NULL);
}

size_t keel_local_sched_reclaim_idle_stacks(keel_local_sched_t* sched) {
    return sched ? keel_stack_pool_reclaim_all(&sched->ready.stacks) : 0;
}

void keel_local_sched_set_freeze(keel_local_sched_t* sched, bool enabled) {
    if (!sched) return;
#if KEEL_CORO_FREEZE_SUPPORTED
    sched->ready.freeze_enabled = enabled && !sched->ready.stacks.slab && !sched->ready.chaos;
#else
    (void)enabled;
    sched->ready.freeze_enabled = false;
#endif
}

typedef struct {
    keel_os_sched_t* sched;
    keel_exec_rec_t* rec;
} os_task_t;

static void os_task_main(void* arg) {
    os_task_t task = *(os_task_t*)arg;
    free(arg);
    current_os_mgr = task.sched;
    keel_exec_run_thread(task.rec);
    keel_exec_dispose(task.rec);
    current_os_mgr = NULL;
    admission_complete(&task.sched->admission);
}

keel_os_sched_t* keel_os_sched_create(size_t max_tasks) {
    keel_os_sched_t* sched = calloc(1, sizeof(*sched));
    if (!sched) return NULL;
    if (admission_init(&sched->admission, max_tasks)) return sched;
    free(sched);
    return NULL;
}

keel_spawn_err_t keel_os_sched_spawn(keel_os_sched_t* sched, keel_coro_fn_t fn, void* arg) {
    if (!sched) return KEEL_SPAWN_SHUTTING_DOWN;
    admission_t* admission = &sched->admission;
    keel_os_mutex_lock(&admission->gate);
    keel_spawn_err_t status = admission_status(admission);
    if (status == KEEL_SPAWN_OK) {
        os_task_t* task = calloc(1, sizeof(*task));
        if (task) {
            task->sched = sched;
            task->rec = keel_exec_create_thread(fn, arg);
        }
        keel_os_thread_t thread;
        if (task && task->rec && keel_os_thread_start(&thread, os_task_main, task)) {
            admission_accept(admission);
            keel_os_thread_detach(thread);
        } else {
            if (task && task->rec) keel_exec_dispose(task->rec);
            free(task);
            status = KEEL_SPAWN_OVERLOADED;
        }
    }
    keel_os_mutex_unlock(&admission->gate);
    return status;
}

bool keel_os_sched_wait_idle(keel_os_sched_t* sched, uint64_t deadline_ns) {
    return sched && current_os_mgr != sched && admission_wait(&sched->admission, deadline_ns);
}

void keel_os_sched_destroy(keel_os_sched_t* sched) {
    if (!sched) return;
    admission_close(&sched->admission);
    if (!keel_os_sched_wait_idle(sched, 0)) abort();
    admission_destroy(&sched->admission);
    free(sched);
}

keel_task_stats_t keel_os_sched_stats(keel_os_sched_t* sched) {
    return sched ? admission_stats(&sched->admission) : (keel_task_stats_t){0};
}
