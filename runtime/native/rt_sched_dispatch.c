#include "rt_sched_internal.h"
#include "rt_sched_credit.h"

#include <stdlib.h>
#include <string.h>

static KEEL_THREAD_LOCAL ready_task_t* obs_task;
KEEL_THREAD_LOCAL keel_sched_obs_worker_t* kova_sched_obs_running;

ready_task_t* kova_sched_current_ready_task(void) {
    ready_task_t* task = obs_task;
    return task && keel_task_current_exec() == task->rec ? task : NULL;
}

/* Charge before taking locks or publishing borrowed state. The counter
 * travels with the task and is replenished on each actual dispatch. */
void kova_sched_consume_op(void) {
    ready_task_t* task = kova_sched_current_ready_task();
    if (!task || --task->ops) return;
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
    bool finished = keel_exec_dispatch(rec);
    if (lease) {
        uint64_t cpu = kova_credit_thread_cpu_ns();
        kova_fair_settle(NULL, lease, keel_monotonic_now_ns(), cpu);
    }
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

/* A synchronous helper runs on the caller's thread clock. Exclude its
 * whole dispatch, including unmanaged and stackless peers, from the caller. */
static KEEL_THREAD_LOCAL kova_run_lease_t* active_lease;

static bool dispatch_claim(ready_sched_t* sched, keel_sched_obs_worker_t* running,
                           ready_task_t* task, bool compensation) {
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
        kova_sched_ready_push(cleanup ? &sched->cleanup : &sched->injection, task, false);
        kova_sched_publish_work_fast(sched, false);
        keel_os_mutex_unlock(&sched->admission.gate);
        if (!compensation) keel_wait_spin_yield();
        return false;
    }
    kova_credit_taken(task);
    if (compensation) lease.flags |= KOVA_CREDIT_COMPENSATION;
    active_lease = &lease;
    dispatch_native(sched, running, task, &lease);
    active_lease = NULL;
    return true;
}

bool kova_sched_dispatch_spare(ws_worker_t* physical, ready_task_t* task) {
    return dispatch_claim(physical->sched, NULL, task, true);
}

void kova_sched_dispatch_task(ready_sched_t* sched, keel_sched_obs_worker_t* running, ready_task_t* task) {
    kova_run_lease_t* parent = active_lease;
    if (!parent) {
        dispatch_claim(sched, running, task, false);
        return;
    }
    uint64_t wall = keel_monotonic_now_ns(), cpu = kova_credit_thread_cpu_ns();
    active_lease = NULL;
    dispatch_claim(sched, running, task, false);
    active_lease = parent;
    uint64_t end = kova_credit_thread_cpu_ns();
    parent->start_wall_ns += keel_monotonic_now_ns() - wall;
    if (parent->start_cpu_ns <= cpu && cpu <= end && end != UINT64_MAX)
        parent->start_cpu_ns += end - cpu;
    else
        parent->start_cpu_ns = UINT64_MAX;
}

/* R-Spin (KOV-1315-ext): Work-stealing carrier single-writer 128B heartbeat counter update. */
void keel_sched_carrier_hb128_step(keel_carrier_heartbeat_128b_t* slot, uint32_t site_id) {
    if (!slot) return;
    atomic_store_explicit(&slot->last_site_id, site_id, memory_order_relaxed);
    uint64_t t = atomic_load_explicit(&slot->tasks_polled_total, memory_order_relaxed);
    atomic_store_explicit(&slot->tasks_polled_total, t + 1u, memory_order_relaxed);
}
