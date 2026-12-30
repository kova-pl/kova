#include "rt_sched_internal.h"

void keel_sim_chaos_checkpoint(unsigned points) {
    ready_task_t* task = kova_sched_current_ready_task();
    if (!task || !task->sim_id) return;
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

keel_local_sched_t* kova_local_create_for_owner(size_t max_tasks) {
    keel_local_sched_t* local = keel_local_sched_create(max_tasks);
    if (local) local->owner_only = true;
    return local;
}

bool keel_sim_chaos_attach(keel_local_sched_t* manager, keel_sim_chaos_t* chaos) {
    if (!manager || !keel_os_thread_is_current(manager->owner) || manager->draining) return false;
    ready_sched_t* sched = &manager->ready;
    keel_os_mutex_lock(&sched->admission.gate);
    bool idle = !sched->admission.stats.active_tasks &&
                !atomic_load_explicit(&sched->in_flight_wakes, memory_order_acquire);
    if (idle && (!chaos || !chaos->leaked_tasks)) {
        sched->chaos = chaos;
    } else {
        idle = false;
    }
    keel_os_mutex_unlock(&sched->admission.gate);
    return idle;
}

static ready_task_t* local_take_normal(ready_sched_t* sched) {
    ready_task_t* task = sched->local_budget_turn ? kova_sched_ready_pop(&sched->injection, true) : NULL;
    sched->local_budget_turn = false;
    if (task) return task;
    keel_sim_chaos_t* chaos = sched->chaos;
    /* A periodic FIFO turn bounds starvation even at 100% jitter. */
    bool jitter = chaos && (chaos->dispatches & 15) != 15 &&
                  keel_sim_chaos_chance(chaos, chaos->yield_jitter_ppm);
    task = kova_sched_ready_pop(&sched->injection, !jitter);
    if (task && jitter) keel_sim_chaos_trace(chaos, KEEL_CHAOS_QUEUE_JITTER, task->sim_id, 0);
    return task;
}

ready_task_t* kova_sched_local_take(ready_sched_t* sched) {
    /* Yielding cleanup can depend on a runnable peer in either normal queue. */
    if (sched->local_cleanup_streak == 8) {
        sched->local_cleanup_streak = 0;
        ready_task_t* task = local_take_normal(sched);
        if (task) return task;
    }
    ready_task_t* task = kova_sched_ready_pop(&sched->cleanup, true);
    if (task) ++sched->local_cleanup_streak;
    else sched->local_cleanup_streak = 0;
    return task ? task : local_take_normal(sched);
}

void kova_local_attach(keel_local_sched_t* manager, void* peer, int32_t (*step)(void*)) {
    manager->ready.local_step = step;
    atomic_store_explicit(&manager->ready.local_peer, peer, memory_order_release);
}

// Single-step mode delivers one deadline or dispatches one ready task.
// It never parks to await a future event or an outstanding wake callback.
static int32_t local_drive(keel_local_sched_t* manager, uint64_t deadline_ns, bool single) {
    bool progressed = false;
    if (!manager || !keel_os_thread_is_current(manager->owner) || manager->draining) return -1;
    ready_sched_t* sched = &manager->ready;
    manager->draining = true;
    keel_heartbeat_attach();
    keel_os_mutex_lock(&sched->admission.gate);
    for (;;) {
        kova_sched_obs_boundary(&manager->obs);
        if (!sched->admission.stats.active_tasks) break;
        uint64_t now = keel_monotonic_now_ns();
        if (deadline_ns && now >= deadline_ns) break;
        ready_task_t* task = kova_sched_local_take(sched);
        if (!task && single) break;
        if (!task) {
            uint64_t next = deadline_ns;
            uint32_t epoch = kova_sched_park_begin(&sched->park);
            task = kova_sched_local_take(sched);
            if (!task) kova_sched_park_locked(sched, epoch, kova_sched_obs_wait_deadline(&manager->obs, next));
            kova_sched_park_end(&sched->park);
        }
        if (task) {
            keel_os_mutex_unlock(&sched->admission.gate);
            kova_sched_dispatch_task(sched, sched->local_obs, task);
            keel_os_mutex_lock(&sched->admission.gate);
            progressed = true;
            if (single) break;
        }
    }
    bool idle = sched->admission.stats.active_tasks == 0;
    keel_os_mutex_unlock(&sched->admission.gate);
    if (!single && idle) idle = kova_sched_wait_wakes(sched, deadline_ns);
    manager->draining = false;
    keel_heartbeat_detach();
    return single ? progressed : idle;
}

bool keel_local_sched_wait_idle(keel_local_sched_t* manager, uint64_t deadline_ns) {
    return local_drive(manager, deadline_ns, false) == 1;
}

int32_t kova_local_sched_step(keel_local_sched_t* manager) {
    return local_drive(manager, 0, true);
}
