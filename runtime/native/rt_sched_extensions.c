#include "rt_sched_internal.h"

/* Use strong definitions even in static archives. CMake drops a default
 * group when its provider is present, independently of archive order. */
#ifndef KOVA_SCHED_MAIL
bool kova_sched_mail_init(ws_worker_t* worker) {
    atomic_init(&worker->has_mail[0], false);
    atomic_init(&worker->has_mail[1], false);
    return keel_lightlock_init(&worker->inbox_gate);
}

void kova_sched_mail_destroy(ws_worker_t* worker) {
    keel_lightlock_destroy(&worker->inbox_gate);
}

void kova_sched_mail_push(ws_worker_t* w, unsigned lane, keel_sl_task_layout_t* task) {
    keel_lightlock_lock(&w->inbox_gate);
    task->run.next_ready = 0;
    if (w->tail[lane]) w->tail[lane]->run.next_ready = (uintptr_t)task;
    else w->head[lane] = task;
    w->tail[lane] = task;
    atomic_store_explicit(&w->has_mail[lane], true, memory_order_release);
    keel_lightlock_unlock(&w->inbox_gate);
}

keel_sl_task_layout_t* kova_sched_mail_try_pop(ws_worker_t* w, unsigned lane) {
    if (!atomic_load_explicit(&w->has_mail[lane], memory_order_acquire)) return NULL;
    keel_lightlock_lock(&w->inbox_gate);
    keel_sl_task_layout_t* task = w->head[lane];
    if (task) {
        w->head[lane] = (void*)(uintptr_t)task->run.next_ready;
        if (!w->head[lane]) {
            w->tail[lane] = NULL;
            atomic_store_explicit(&w->has_mail[lane], false, memory_order_release);
        }
        task->run.next_ready = 0;
    }
    keel_lightlock_unlock(&w->inbox_gate);
    return task;
}
#endif

#ifndef KOVA_SCHED_IDLE
bool kova_sched_idle_init(ws_worker_t* worker) { (void)worker; return true; }
void kova_sched_idle_destroy(ws_worker_t* worker) { (void)worker; }

uint32_t kova_sched_idle_prepare(ws_worker_t* worker) {
    return kova_sched_park_begin(&worker->sched->park);
}

void kova_sched_idle_publish(ready_sched_t* sched, ws_worker_t* target, bool broadcast) {
    (void)target;
    atomic_fetch_add_explicit(&sched->wakeup_gen, 1u, memory_order_release);
    kova_sched_park_publish(&sched->park, broadcast ? SIZE_MAX : 1);
}

void kova_sched_idle_wait(ws_worker_t* worker, uint32_t epoch, uint64_t deadline_ns) {
    kova_sched_park_wait(&worker->sched->park, epoch, deadline_ns);
}

void kova_sched_idle_cancel(ws_worker_t* worker) {
    kova_sched_park_end(&worker->sched->park);
}

bool kova_sched_idle_cancel_for_loop(ws_worker_t* worker) {
    kova_sched_idle_cancel(worker);
    return false;
}

bool kova_sched_idle_try_search(ws_worker_t* worker) { (void)worker; return true; }
void kova_sched_idle_stop_searching(ws_worker_t* worker) { (void)worker; }
void kova_sched_idle_leave_search_for_work(ws_worker_t* worker) { (void)worker; }
bool kova_sched_idle_take_was_last_searcher(ws_worker_t* worker) { (void)worker; return false; }
uint64_t kova_sched_idle_state_load(const ready_sched_t* sched) { (void)sched; return 0u; }
uint64_t kova_sched_idle_linear_scans(const ready_sched_t* sched) { (void)sched; return 0u; }
bool kova_sched_idle_hier_is_sleeping(const ready_sched_t* sched, size_t index) {
    (void)sched;
    (void)index;
    return false;
}
#endif

#ifndef KOVA_SCHED_TPC
keel_sched_tpc_t* kova_sched_shard_create(keel_local_sched_t* owner, uint32_t shard) {
    (void)owner;
    (void)shard;
    return NULL;
}

bool kova_sched_shard_submit(keel_sched_tpc_t* shard, keel_coro_fn_t entry, void* arg) {
    (void)shard;
    (void)entry;
    (void)arg;
    return false;
}

int32_t kova_sched_shard_drive(keel_sched_tpc_t* shard, uint64_t deadline_ns) {
    (void)shard;
    (void)deadline_ns;
    return 0;
}

void kova_sched_shard_close(keel_sched_tpc_t* shard) { (void)shard; }
#endif

#ifndef KOVA_SCHED_POLICY
bool kova_sched_policy_init(ready_sched_t* sched, const keel_sched_options_t* options) {
    (void)sched;
    return !options || (!options->policy && !options->flags);
}

void kova_sched_policy_destroy(ready_sched_t* sched) { (void)sched; }

uint32_t kova_sched_policy_choose_target(ready_sched_t* sched, const keel_sched_submit_view_t* view) {
    (void)sched;
    return view->default_target;
}

uint32_t kova_sched_policy_choose_victim(ready_sched_t* sched, const keel_sched_steal_view_t* view) {
    (void)sched;
    return view->default_victim;
}

uint32_t kova_sched_policy_batch(ready_sched_t* sched, const keel_sched_batch_view_t* view) {
    (void)sched;
    return view->default_limit;
}

bool kova_sched_edf_enqueue(ws_worker_t* worker, keel_sl_task_layout_t* task) {
    (void)worker;
    (void)task;
    return false;
}

keel_sl_task_layout_t* kova_sched_edf_try_take(ws_worker_t* worker) {
    (void)worker;
    return NULL;
}

keel_sl_task_layout_t* kova_sched_edf_try_steal(ws_worker_t* victim) {
    (void)victim;
    return NULL;
}

bool kova_sched_edf_remove(ws_worker_t* worker, keel_sl_task_layout_t* task) {
    (void)worker;
    (void)task;
    return false;
}
#endif

#ifndef KOVA_SCHED_SYSMON
bool kova_sched_sysmon_register(ready_sched_t* sched, uint32_t limit) {
    (void)sched;
    return limit == 0;
}

void kova_sched_sysmon_progress(ws_worker_t* worker, bool running) {
    (void)worker;
    (void)running;
}

void kova_sched_sysmon_stop(ready_sched_t* sched) { (void)sched; }
#endif
