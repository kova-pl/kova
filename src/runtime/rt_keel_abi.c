#include "keel/runtime/rt_keel_abi.h"

#include <stdlib.h>

typedef struct {
    bool isolated;
    union {
        keel_ws_sched_t* ws;
        keel_local_sched_t* local;
    } sched;
} vthread_manager_t;

static bool fits_size(int64_t value) {
    return value >= 0 && (uint64_t)value <= SIZE_MAX;
}

int64_t keel_vthread_isolated_create(int64_t workers, int64_t max_tasks) {
    if (!fits_size(workers) || !fits_size(max_tasks)) return 0;
    vthread_manager_t* manager = malloc(sizeof(*manager));
    if (!manager) return 0;
    manager->isolated = true;
    manager->sched.ws = keel_ws_sched_create((size_t)workers, (size_t)max_tasks);
    if (!manager->sched.ws) {
        free(manager);
        return 0;
    }
    return (int64_t)(intptr_t)manager;
}

int64_t keel_vthread_local_create(int64_t max_tasks) {
    if (!fits_size(max_tasks)) return 0;
    vthread_manager_t* manager = malloc(sizeof(*manager));
    if (!manager) return 0;
    manager->isolated = false;
    manager->sched.local = keel_local_sched_create((size_t)max_tasks);
    if (!manager->sched.local) {
        free(manager);
        return 0;
    }
    return (int64_t)(intptr_t)manager;
}

void keel_vthread_destroy(int64_t handle) {
    vthread_manager_t* manager = (vthread_manager_t*)(intptr_t)handle;
    if (!manager) return;
    if (manager->isolated) keel_ws_sched_destroy(manager->sched.ws);
    else keel_local_sched_destroy(manager->sched.local);
    free(manager);
}

int64_t keel_vthread_spawn_native(int64_t handle, keel_coro_fn_t fn, void* arg) {
    vthread_manager_t* manager = (vthread_manager_t*)(intptr_t)handle;
    if (!manager || !fn) return KEEL_SPAWN_SHUTTING_DOWN;
    return manager->isolated ? keel_ws_sched_spawn(manager->sched.ws, fn, arg)
                             : keel_local_sched_spawn(manager->sched.local, fn, arg);
}

int64_t keel_vthread_join(int64_t handle, int64_t deadline_ns) {
    vthread_manager_t* manager = (vthread_manager_t*)(intptr_t)handle;
    if (!manager || deadline_ns < 0) return 0;
    return manager->isolated ? keel_ws_sched_wait_idle(manager->sched.ws, (uint64_t)deadline_ns)
                             : keel_local_sched_wait_idle(manager->sched.local, (uint64_t)deadline_ns);
}

static keel_task_stats_t vthread_stats(int64_t handle) {
    vthread_manager_t* manager = (vthread_manager_t*)(intptr_t)handle;
    if (!manager) return (keel_task_stats_t){0};
    return manager->isolated ? keel_ws_sched_stats(manager->sched.ws)
                             : keel_local_sched_stats(manager->sched.local);
}

int64_t keel_vthread_spawned(int64_t handle) {
    return (int64_t)vthread_stats(handle).spawned_total;
}

int64_t keel_vthread_completed(int64_t handle) {
    return (int64_t)vthread_stats(handle).completed_total;
}

int64_t keel_vthread_active(int64_t handle) {
    return (int64_t)vthread_stats(handle).active_tasks;
}

int64_t keel_vthread_chan_create(int64_t capacity) {
    if (!fits_size(capacity)) return 0;
    return (int64_t)(intptr_t)keel_mpmc_chan_create((size_t)capacity);
}

void keel_vthread_chan_close(int64_t channel) {
    if (channel) keel_mpmc_chan_close((keel_mpmc_chan_t*)(intptr_t)channel);
}

void keel_vthread_chan_destroy(int64_t channel) {
    keel_mpmc_chan_destroy((keel_mpmc_chan_t*)(intptr_t)channel);
}

int64_t keel_vthread_chan_send(int64_t channel, int64_t value) {
    if (!channel) return KEEL_SYNC_WAIT_INIT_FAILED;
    return keel_mpmc_chan_send_wait((keel_mpmc_chan_t*)(intptr_t)channel, value, NULL, 0);
}

int64_t keel_vthread_chan_recv(int64_t channel, int64_t slot) {
    if (!channel || !slot) return KEEL_SYNC_WAIT_INIT_FAILED;
    return keel_mpmc_chan_recv_wait((keel_mpmc_chan_t*)(intptr_t)channel, (int64_t*)(intptr_t)slot, NULL, 0);
}

int64_t keel_vthread_chan_try_recv(int64_t channel, int64_t slot) {
    if (!channel || !slot) return 0;
    return keel_mpmc_chan_try_recv((keel_mpmc_chan_t*)(intptr_t)channel, (int64_t*)(intptr_t)slot);
}

int64_t keel_vthread_slot_create(void) {
    return (int64_t)(intptr_t)calloc(1, sizeof(int64_t));
}

int64_t keel_vthread_slot_value(int64_t slot) {
    return *(int64_t*)(intptr_t)slot;
}

void keel_vthread_slot_destroy(int64_t slot) {
    free((void*)(intptr_t)slot);
}
