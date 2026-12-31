#include "rt_sched_internal.h"
#include "rt_sched_credit.h"
#include "rt_sched_mail.h"
#include "rt_sched_sysmon.h"

#include <stdlib.h>
#include <string.h>

static KEEL_THREAD_LOCAL ready_task_t* obs_task;
KEEL_THREAD_LOCAL keel_sched_obs_worker_t* kova_sched_obs_running;

/* Charge before taking locks or publishing borrowed state. The counter
 * travels with the task and is replenished on each actual dispatch. */
void kova_sched_consume_op(void) {
    const kova_run_lease_t* lease = kova_sched_stackless_lease();
    if (lease) {
        /* Latch expiry. Only a continuation boundary may suspend a ready
         * operation, after its result has been written. */
        if (keel_monotonic_now_ns() >= lease->dispatch_limit_ns) {
            keel_task_ctx_t* ctx = keel_sl_current_ctx();
            keel_sl_task_layout_t* sl = ctx ? ctx->sched_task_view : NULL;
            if (sl) sl->run.budget = 0;
        }
        return;
    }
    ready_task_t* task = kova_sched_current_ready_task();
    if (!task) return;
    kova_sched_renew_expired_lease();
    if (--task->ops) return;
    if (!keel_carrier_on_coro_stack() || keel_trap_policy_active()) { task->ops = 1; return; }
    task->ops = 128;
    if (kova_sched_obs_running && task->sched->local_obs) task->sched->local_budget_turn = true;
    keel_coro_yield();
}

void kova_sched_finish_handoff_locked(ready_task_t* task) {
    if (!task->handoff) return;
    *task->handoff = true;
    task->handoff = NULL;
    keel_os_cond_broadcast(&task->sched->admission.drained);
}

static void ready_task_retire(ready_task_t* task, bool completed) {
    ready_sched_t* sched = task->sched;
    keel_os_mutex_lock(&sched->admission.gate);
    kova_sched_finish_handoff_locked(task);
    kova_credit_retire(task, completed);
    *task->active_link = task->active_next;
    if (task->active_next) task->active_next->active_link = task->active_link;
    kova_sched_retire_locked(&sched->admission, task->admission_lane, completed);
    if ((!completed || sched->local_obs) && !sched->admission.stats.active_tasks) kova_sched_publish_work_fast(sched, false);
    if (sched->cached_tasks < READY_TASK_CACHE_CAPACITY) {
        task->next = sched->free_tasks;
        sched->free_tasks = task;
        ++sched->cached_tasks;
        task = NULL;
    }
    keel_os_mutex_unlock(&sched->admission.gate);
    free(task);
}

void keel_sched_abort_spawn(void* reservation) {
    ready_task_t* task = reservation;
    keel_exec_dispose(task->rec);
    ready_task_retire(task, false);
}

/* The dispatch frame and its committed admission ticket outlive every
 * synchronous suspension, including a helper running on a different stack. */
static KEEL_THREAD_LOCAL kova_run_lease_t* active_lease;

/* A nested helper settles one segment and resumes on fresh credit. Keep
 * the outer dispatch deadline and charge only its own execution segments. */
typedef struct {
    uint64_t deadline, quantum, service;
} stackless_run_t;
static KEEL_THREAD_LOCAL stackless_run_t* active_run;

const kova_run_lease_t* kova_sched_stackless_lease(void) {
    return active_run ? active_lease : NULL;
}

typedef struct {
    kova_run_lease_t* frame;
    kova_resource_group_t* group;
    stackless_run_t* run;
} suspended_lease_t;

static suspended_lease_t suspend_lease(void) {
    kova_run_lease_t* lease = active_lease;
    if (!lease) return (suspended_lease_t){0};
    suspended_lease_t saved = {lease, lease->group, active_run};
    active_run = NULL;
    active_lease = NULL;
    uint64_t cpu = kova_credit_thread_cpu_ns();
    uint64_t wall = keel_monotonic_now_ns();
    if (saved.run)
        saved.run->service += cpu != UINT64_MAX && cpu > lease->start_cpu_ns
            ? cpu - lease->start_cpu_ns : wall - lease->start_wall_ns;
    kova_fair_settle(NULL, lease, wall, cpu);
    return saved;
}

static void wait_unleased(void) {
    uint32_t idle = 0;
    kova_sched_blocking_enter();
    kova_sched_os_wait(&idle, 0, keel_monotonic_now_ns() + KOVA_CPU_BASE_NS);
    kova_sched_blocking_leave();
}

static void resume_lease(suspended_lease_t saved) {
    kova_run_lease_t* lease = saved.frame;
    if (!lease) return;
    uint32_t flags = lease->flags & KOVA_CREDIT_COMPENSATION;
    kova_cpu_lane_t lane = lease->lane;
    uint64_t quantum = lane == KOVA_CPU_CLEANUP ? KOVA_CPU_CLEANUP_NS : KOVA_CPU_BASE_NS;
    if (saved.run) quantum = saved.run->quantum;
    bool emergency = lease->flags & KOVA_CREDIT_EMERGENCY;
    unsigned attempts = 0;
    while (!(emergency ? kova_credit_emergency(saved.group, keel_monotonic_now_ns(), lease)
                       : kova_credit_reserve(saved.group, lane, quantum, keel_monotonic_now_ns(), lease))) {
        /* The suspended frame owns no slot. Help a peer before retrying.
         * A hit may just requeue another throttled task, so bound those
         * probes too when the only source of new credit is the clock. */
        if (!kova_sched_help_one() || ++attempts == 8) {
            wait_unleased();
            attempts = 0;
        }
    }
    if (saved.run && lease->dispatch_limit_ns > saved.run->deadline)
        lease->dispatch_limit_ns = saved.run->deadline;
    active_run = saved.run;
    lease->flags |= flags;
    lease->start_cpu_ns = kova_credit_thread_cpu_ns();
    active_lease = lease;
}

void kova_sched_renew_expired_lease(void) {
    if (!active_run && active_lease && keel_monotonic_now_ns() >= active_lease->dispatch_limit_ns &&
        keel_carrier_on_coro_stack() && !keel_trap_policy_active())
        resume_lease(suspend_lease());
}

/* Park observers query task identity while holding the record gate. */
ready_task_t* kova_sched_current_ready_task(void) {
    ready_task_t* task = obs_task;
    return task && keel_task_current_exec() == task->rec ? task : NULL;
}

void kova_sched_cleanup_scope(keel_coro_fn_t fn, void* arg) {
    if (!active_lease || (active_lease->flags & KOVA_CREDIT_EMERGENCY)) {
        fn(arg);
        return;
    }
    suspended_lease_t parent = suspend_lease();
    kova_run_lease_t emergency = {
        .lane = KOVA_CPU_CLEANUP,
        .flags = KOVA_CREDIT_EMERGENCY | (parent.frame->flags & KOVA_CREDIT_COMPENSATION)
    };
    resume_lease((suspended_lease_t){&emergency, parent.group, NULL});
    fn(arg);
    suspend_lease();
    resume_lease(parent);
}

/* The carrier invokes this per-record hook outside its gate, before
 * choosing a peer (which may be handed off to an independent thread).
 * On a miss, wait here without a grant and request a phase/deadline
 * recheck. Falling back to the carrier's cond wait would sleep leased. */
void kova_legacy_dispatch(keel_exec_rec_t* rec, bool (*help)(void));

static bool help_parked(void) {
    suspended_lease_t parent = suspend_lease();
    if (!kova_sched_help_one()) wait_unleased();
    resume_lease(parent);
    return true;
}

static void dispatch_native(ready_sched_t* sched, keel_sched_obs_worker_t* running,
                            ready_task_t* task, kova_run_lease_t* lease) {
    keel_exec_rec_t* rec = task->rec;
    keel_sim_chaos_t* chaos = sched->chaos;
    const uint64_t sim_id = task->sim_id;
    task->ops = 128;
    if (chaos) {
        ++chaos->dispatches;
        keel_sim_chaos_trace(chaos, KEEL_CHAOS_DISPATCH, sim_id, keel_task_exec_canceled(rec));
    }
    keel_sched_obs_worker_t* owner = task->obs_owner;
    obs_slot_t* slot = task->obs_slot;
    const uint64_t now = keel_monotonic_now_ns();
    uint32_t sites[KEEL_OBS_ASYNC_SITES];
    keel_lightlock_lock(&owner->gate);
    kova_sched_phase_locked(task, KEEL_OBS_WAIT_RUNNING);
    task->progress.since_mono_ns = now;
    task->progress.worker_id = running ? running->worker_id : owner->worker_id;
    uint32_t site = task->progress.last_site_id;
    memcpy(sites, task->progress.async_sites, sizeof(sites));
    keel_lightlock_unlock(&owner->gate);
    ready_task_t* previous_obs_task = obs_task;
    keel_sched_obs_worker_t* previous_obs_running = kova_sched_obs_running;
    obs_task = task;
    kova_sched_obs_running = running;
    if (running) {
        atomic_store_explicit(&running->last_site_id, site, memory_order_relaxed);
        atomic_store_explicit(&running->running_since_mono_ns, now, memory_order_release);
    }
    keel_heartbeat_snapshot_t previous = keel_heartbeat_enter(now, site, sites);
    keel_sched_carrier_hb128_step(keel_carrier_hb128_current(), site);
    if (lease) {
        lease->start_wall_ns = keel_monotonic_now_ns();
        lease->start_cpu_ns = kova_credit_thread_cpu_ns();
    }
    bool finished = true;
    if (lease) kova_legacy_dispatch(rec, help_parked);
    else finished = keel_exec_dispatch(rec);
    if (lease) suspend_lease();
    keel_heartbeat_leave(previous);
    if (running) atomic_store_explicit(&running->running_since_mono_ns, 0, memory_order_release);
    keel_carrier_warn_stall(now);
    obs_task = previous_obs_task;
    kova_sched_obs_running = previous_obs_running;
    /* A suspended task may already have finished on another worker. */
    if (finished) {
        keel_lightlock_lock(&owner->gate);
        --owner->phases[KEEL_OBS_WAIT_RUNNING];
        if (slot) slot->task = NULL;
        if (slot && slot->generation != UINT32_MAX) {
            slot->next_free = owner->free;
            owner->free = slot;
        }
        keel_lightlock_unlock(&owner->gate);
    }
    if (chaos) {
        keel_sim_chaos_trace(chaos, finished ? KEEL_CHAOS_COMPLETE : KEEL_CHAOS_SUSPEND,
                             sim_id, 0);
        if (finished) {
            --chaos->leaked_tasks;
            if (*keel_carrier_cleanup_slot(rec)) {
                keel_sim_chaos_observe(chaos, KEEL_SIM_CHAOS_CLEANUP_MISMATCH, sim_id, 0);
            }
        }
    }
    if (finished) {
        keel_exec_dispose(rec);
        ready_task_retire(task, true);
    }
}

static bool dispatch_claim(ready_sched_t* sched, keel_sched_obs_worker_t* running,
                           ready_task_t* task, bool compensation, bool fair) {
    if ((uintptr_t)task & SL_TAG) {
        sched->poll((void*)((uintptr_t)task & ~SL_TAG));
        return true;
    }
    if (task->sched != sched || (compensation && task->owner_only))
        keel_rt_fatal_trap("invalid native dispatch owner");
    if (!task->group) {
        dispatch_native(sched, running, task, NULL);
        return true;
    }

    /* The physical carrier does not own the ticket. A spare and a nested
     * helper must charge exactly the same generation as the submitter. */
    kova_resource_ticket_t* ticket = &task->resource_ticket;
    if (ticket->owner != task->group || ticket->generation != task->group->generation ||
        ticket->resource_id != task->group->id || ticket->serial != task->task_id ||
        atomic_load_explicit(&ticket->state, memory_order_acquire) != KOVA_TICKET_COMMITTED)
        keel_rt_fatal_trap("invalid native dispatch ticket");
    kova_run_lease_t lease;
    bool cleanup = task->admission_lane != KEEL_ADMISSION_NORMAL;
    if (!kova_credit_reserve(task->group, cleanup ? KOVA_CPU_CLEANUP : KOVA_CPU_ORDINARY,
                             cleanup ? KOVA_CPU_CLEANUP_NS : KOVA_CPU_BASE_NS,
                             keel_monotonic_now_ns(), &lease)) {
        /* A native helper may be holding a borrowed handoff pointer. End
         * that borrow before returning the unleased item to shared ingress. */
        keel_os_mutex_lock(&sched->admission.gate);
        kova_sched_finish_handoff_locked(task);
        if (!fair) {
            kova_sched_ready_push(cleanup ? &sched->cleanup : &sched->injection, task, false);
            kova_sched_publish_work_fast(sched, false);
        }
        keel_os_mutex_unlock(&sched->admission.gate);
        if (!compensation && !fair) keel_wait_spin_yield();
        return false;
    }
    kova_credit_taken(task);
    if (compensation) lease.flags |= KOVA_CREDIT_COMPENSATION;
    active_lease = &lease;
    dispatch_native(sched, running, task, &lease);
    return true;
}

bool kova_sched_dispatch_spare(ws_worker_t* physical, ready_task_t* task) {
    return dispatch_claim(physical->sched, NULL, task, true, false);
}

void kova_sched_dispatch_task(ready_sched_t* sched, keel_sched_obs_worker_t* running, ready_task_t* task) {
    suspended_lease_t parent = suspend_lease();
    dispatch_claim(sched, running, task, false, false);
    resume_lease(parent);
}

/* R-Spin (KOV-1315-ext): Work-stealing carrier single-writer 128B heartbeat counter update. */
void keel_sched_carrier_hb128_step(keel_carrier_heartbeat_128b_t* slot, uint32_t site_id) {
    if (!slot) return;
    atomic_store_explicit(&slot->last_site_id, site_id, memory_order_relaxed);
    uint64_t t = atomic_load_explicit(&slot->tasks_polled_total, memory_order_relaxed);
    atomic_store_explicit(&slot->tasks_polled_total, t + 1u, memory_order_relaxed);
}

bool kova_sched_dispatch_fair(ready_sched_t* sched, keel_sched_obs_worker_t* running,
                              ready_task_t* task, kova_run_lease_t* lease, uint64_t* service) {
    suspended_lease_t parent = suspend_lease();
    stackless_run_t run = {0};
    if (lease) {
        run.deadline = lease->dispatch_limit_ns;
        run.quantum = lease->reserved_cpu_ns;
        lease->start_wall_ns = keel_monotonic_now_ns();
        lease->start_cpu_ns = kova_credit_thread_cpu_ns();
        active_run = &run;
        active_lease = lease;
    }
    bool ran = dispatch_claim(sched, running, task, false, true);
    if (lease) {
        suspend_lease();
        *service = run.service;
    }
    resume_lease(parent);
    return ran;
}
