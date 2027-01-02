#include "rt_sched_tpc.h"
#include "rt_run_budget.h"
#include <stdlib.h>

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

extern void* kova_sl_sched_reg_acquire(uintptr_t handle, void** view);
extern void kova_sl_sched_reg_release(void* slot);
extern uint64_t kova_timer_next_absolute(keel_deadline_queue_t*);
extern int32_t kova_sl_local_step(void*);
extern kova_run_budget_t* kova_run_enter(kova_run_budget_t*, void*, kova_run_lease_t*, KovaExecutionMeter*);
extern uint64_t kova_run_leave(kova_run_budget_t*, kova_run_budget_t*);

uint64_t kova_local_next_deadline(keel_local_sched_t* local) {
    if (!local) return UINT64_MAX;
    ready_sched_t* sched = &local->ready;
    if (atomic_load(&sched->injection.has_tasks) || atomic_load(&sched->cleanup.has_tasks)) return 0;
    uint64_t next = keel_local_sched_next_deadline_ns(local);
    return next ? next : UINT64_MAX;
}

static void* local_view(void* handle, keel_sl_sched_layout_t** out) {
    void* view = NULL;
    void* slot = kova_sl_sched_reg_acquire((uintptr_t)handle, &view);
    if (!slot) return NULL;
    *out = view;
    if ((*out)->local) return slot;
    kova_sl_sched_reg_release(slot);
    return NULL;
}

uint64_t kova_sl_local_next_deadline(void* handle) {
    keel_sl_sched_layout_t* s;
    void* slot = local_view(handle, &s);
    if (!slot) return UINT64_MAX;
    keel_os_mutex_t* gate = (void*)(uintptr_t)s->gate;
    keel_os_mutex_lock(gate);
    uint64_t next = s->ready_head ? 0 : kova_timer_next_absolute((void*)(uintptr_t)s->timers);
    keel_os_mutex_unlock(gate);
    kova_sl_sched_reg_release(slot);
    return next;
}

// The FIFO has one consumer. Producers may append during the step but
// cannot displace its head. A due timer may consume the step instead.
int32_t kova_sl_local_step_until(void* handle, uint64_t end, bool cleanup_only) {
    if (!handle) return 0;
    if (end == UINT64_MAX && !cleanup_only) return kova_sl_local_step(handle);
    keel_sl_sched_layout_t* s;
    void* slot = local_view(handle, &s);
    if (!slot) return -1;
    keel_os_mutex_t* gate = (void*)(uintptr_t)s->gate;
    keel_os_mutex_lock(gate);
    keel_sl_task_layout_t* task = (void*)(uintptr_t)s->ready_head;
    uint64_t next = kova_timer_next_absolute((void*)(uintptr_t)s->timers);
    bool cleanup = task && atomic_load(&task->run.destroying);
    keel_os_mutex_unlock(gate);
    uint64_t now = keel_monotonic_now_ns();
    int32_t result = 0;
    if (now < end && (next <= now || (task && (!cleanup_only || cleanup)))) {
        if (task) {
            kova_run_lease_t slice = {.reserved_cpu_ns = UINT64_MAX, .dispatch_limit_ns = end - now};
            kova_run_budget_t budget;
            kova_run_budget_t* previous = kova_run_enter(&budget, task, &slice, NULL);
            budget.wall_end_ns = end;
            if (keel_monotonic_now_ns() < end) result = kova_sl_local_step(handle);
            kova_run_leave(&budget, previous);
        } else result = kova_sl_local_step(handle);
    }
    kova_sl_sched_reg_release(slot);
    return result;
}

// The stackless gate serializes every detach (including channel wakes)
// and timer change. Its radix queue remains stable for the registry lease.
// Forward only a notification. The owner rechecks ready state under the
// same gate after registering its reactor wait.
typedef struct local_endpoint {
    void *handle, *lease, *timers, *owner;
    void (*wake)(void*);
    atomic_uint refs;
    struct local_endpoint* next;
} local_endpoint_t;

static keel_lightlock_t bindings_gate = KEEL_LIGHTLOCK_INIT;
static local_endpoint_t* bindings;
static atomic_uint binding_count;

bool kova_sl_local_bind_wake(void* handle, void (*wake)(void*), void* owner) {
    if (!handle || !wake) return false;
    keel_sl_sched_layout_t* s;
    void* lease = local_view(handle, &s);
    if (!lease) return false;
    local_endpoint_t* ep = calloc(1, sizeof(*ep));
    if (!ep) {
        kova_sl_sched_reg_release(lease);
        return false;
    }
    ep->handle = handle;
    ep->lease = lease;
    ep->timers = (void*)(uintptr_t)s->timers;
    ep->owner = owner;
    ep->wake = wake;
    atomic_init(&ep->refs, 0);
    keel_lightlock_lock(&bindings_gate);
    for (local_endpoint_t* p = bindings; p; p = p->next) {
        if (p->handle != handle) continue;
        keel_lightlock_unlock(&bindings_gate);
        kova_sl_sched_reg_release(lease);
        free(ep);
        return false;
    }
    ep->next = bindings;
    bindings = ep;
    atomic_fetch_add(&binding_count, 1);
    keel_lightlock_unlock(&bindings_gate);
    return true;
}

static void forward_change(void* key, bool timer) {
    if (!atomic_load(&binding_count)) return;
    keel_lightlock_lock(&bindings_gate);
    local_endpoint_t* ep = bindings;
    while (ep && (timer ? ep->timers : ep->handle) != key) ep = ep->next;
    if (ep) atomic_fetch_add(&ep->refs, 1);
    keel_lightlock_unlock(&bindings_gate);
    if (!ep) return;
    ep->wake(ep->owner);
    atomic_fetch_sub(&ep->refs, 1);
}

void kova_sl_local_timer_changed(void* timers) { forward_change(timers, true); }
void kova_sl_local_submitted(void* handle) { forward_change(handle, false); }

void kova_sl_local_unbind_wake(void* handle) {
    keel_lightlock_lock(&bindings_gate);
    local_endpoint_t** link = &bindings;
    while (*link && (*link)->handle != handle) link = &(*link)->next;
    local_endpoint_t* ep = *link;
    if (ep) {
        *link = ep->next;
        atomic_fetch_sub(&binding_count, 1);
    }
    keel_lightlock_unlock(&bindings_gate);
    if (!ep) return;
    while (atomic_load(&ep->refs)) keel_wait_spin_yield();
    kova_sl_sched_reg_release(ep->lease);
    free(ep);
}
