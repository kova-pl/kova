#include "carrier_heartbeat.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_keel_abi.h"
#include "keel/runtime/rt_perf_counters.h"
#include "rt_causal_internal.h"
#include "rt_sched_park.h"
#include "rt_sched_sync_internal.h"
#include "rt_stackless_internal.h"
#include "rt_task_local_internal.h"
#include "task_envelope.h"

#include <stdlib.h>
#include <string.h>

typedef struct {
    void* task;
    _Atomic size_t claimed;
} sl_wait_target_t;

/* Kova owns the record and queues. Keep C-owned storage in the same
 * allocation so that the scheduler needs no additional task allocations. */
typedef struct {
    keel_os_mutex_t gate;
    kova_sched_park_t park;
    keel_deadline_queue_t timers;
    keel_os_thread_t workers[];
} sl_sched_platform_t;

typedef struct {
    keel_os_mutex_t* gate;
    kova_sched_park_t* park;
    keel_deadline_queue_t* timers;
    keel_os_thread_t* workers;
} sl_sched_view_t;

typedef struct {
    keel_task_envelope_64b_t envelope;
    keel_task_causal_slot_t causal;
    keel_task_local_t* task_local;
    struct keel_cancel_owner* inherited_cancel;
    struct keel_cancel_state* saved_cancel;
    keel_cancel_shield_state_t saved_shield;
    uint32_t draining_frames;
    uint32_t cleanup_depth;
    bool cancelled_exit;
    keel_async_slab_t slab;
    keel_wait_op_t wait;
    keel_carrier_wait_node_t node;
    sl_wait_target_t wake_target;
} sl_task_platform_t;

typedef struct {
    keel_timer_node_t timer;
    sl_task_platform_t* platform;
    keel_async_slab_t* slab;
    keel_task_envelope_64b_t* envelope;
    keel_task_causal_slot_t* causal;
    keel_task_local_t** task_local;
    keel_wait_op_t* wait;
    keel_carrier_wait_node_t* node;
} sl_task_view_t;

_Static_assert(sizeof(sl_sched_view_t) == 32, "Kova stackless scheduler view");
_Static_assert(sizeof(sl_task_view_t) == 88 && offsetof(sl_task_view_t, platform) == 32,
               "Kova stackless task view");

typedef struct {
    sl_task_view_t* task;
    int64_t status;
} sl_tls_t;

void* kova_sl_tls(void) {
    static KEEL_THREAD_LOCAL sl_tls_t slot;
    return &slot;
}

// Only the running step owns the task. A parked task carries its own
// cleanup state. Neither a carrier TLS slot nor a parent task owns it.
static sl_task_platform_t* current_platform(void) {
    sl_task_view_t* view = ((sl_tls_t*)kova_sl_tls())->task;
    if (!view) keel_rt_fatal_trap("managed coroutine outside a task");
    return view->platform;
}

void keel_sl_cleanup_claim(void) {
    sl_task_platform_t* task = current_platform();
    if (task->draining_frames == UINT32_MAX) keel_rt_fatal_trap("too many live cleanup frames");
    ++task->draining_frames;
}

void keel_sl_cleanup_finish(void) {
    sl_task_platform_t* task = current_platform();
    if (!task->draining_frames) keel_rt_fatal_trap("cleanup frame already finished");
    --task->draining_frames;
}

void kova_sl_check_pending_destroy(void) {
    sl_task_view_t* view = ((sl_tls_t*)kova_sl_tls())->task;
    if (view && view->platform->draining_frames)
        keel_rt_fatal_trap("pending cleanup requires cooperative drain");
}

static void mask_cleanup(sl_task_platform_t* task) {
    task->saved_shield = keel_task_shield_state();
    keel_current_frame()->cancel_state = NULL;
    (void)keel_cancel_shield_enter(UINT64_MAX);
}

void keel_sl_cleanup_enter(void) {
    sl_task_platform_t* task = current_platform();
    if (!task->draining_frames || task->cleanup_depth == UINT32_MAX)
        keel_rt_fatal_trap("invalid deferred cleanup entry");
    if (!task->cleanup_depth++) {
        // Latch before shielding, for the whole LIFO sequence. A cancellation
        // while parked in cleanup cannot change this scope's exit reason.
        task->cancelled_exit = keel_task_is_cancelled();
        mask_cleanup(task);
    }
}

bool keel_sl_cleanup_cancelled(void) {
    sl_task_platform_t* task = current_platform();
    return task->cleanup_depth ? task->cancelled_exit : keel_task_is_cancelled();
}

void keel_sl_cleanup_leave(void) {
    sl_task_platform_t* task = current_platform();
    if (!task->cleanup_depth) keel_rt_fatal_trap("unbalanced deferred cleanup");
    if (!--task->cleanup_depth) {
        keel_task_restore_shield(task->saved_shield);
        keel_current_frame()->cancel_state = (struct keel_cancel_state*)task->inherited_cancel;
    }
}

void* kova_sl_stat_storage(void) {
    static _Atomic int64_t counters[5];
    return counters;
}

void* kova_sl_sched_alloc(size_t bytes, size_t workers) {
    const size_t offset = (bytes + _Alignof(sl_sched_platform_t) - 1) &
                          ~(size_t)(_Alignof(sl_sched_platform_t) - 1);
    if (workers > (SIZE_MAX - offset - sizeof(sl_sched_platform_t)) / sizeof(keel_os_thread_t))
        return NULL;
    sl_sched_view_t* view = calloc(1, offset + sizeof(sl_sched_platform_t) +
                                     workers * sizeof(keel_os_thread_t));
    if (!view) return NULL;
    sl_sched_platform_t* platform = (void*)((char*)view + offset);
    if (!keel_os_mutex_init(&platform->gate)) {
        free(view);
        return NULL;
    }
    atomic_init(&platform->park.epoch, 0);
    atomic_init(&platform->park.sleepers, 0);
    *view = (sl_sched_view_t){&platform->gate, &platform->park, &platform->timers, platform->workers};
    return view;
}

bool kova_sl_worker_start(keel_os_thread_t* workers, size_t index, keel_os_thread_fn_t fn, void* arg) {
    return keel_os_thread_start(&workers[index], fn, arg);
}

void kova_sl_worker_join(keel_os_thread_t* workers, size_t index) {
    keel_os_thread_join(workers[index]);
}

void* kova_sl_task_alloc(size_t bytes) {
    const size_t offset = (bytes + KEEL_TASK_ENVELOPE_BYTES - 1) & ~(size_t)(KEEL_TASK_ENVELOPE_BYTES - 1);
    const size_t allocation = offset + sizeof(sl_task_platform_t);
    sl_task_view_t* view = keel_task_aligned_alloc(allocation);
    if (!view) return NULL;
    memset(view, 0, allocation);
    sl_task_platform_t* platform = (void*)((char*)view + offset);
    platform->envelope = keel_task_envelope_inherit(keel_obs_task_envelope_current());
    platform->task_local = keel_task_local_retain(*keel_task_local_current());
    // Only heap-owned lineage may outlive the spawning frame.
    platform->inherited_cancel = keel_cancel_owner_retain(keel_task_ambient_cancel());
    platform->wake_target.task = view;
    atomic_init(&platform->wake_target.claimed, 0);
    keel_async_slab_init(&platform->slab, KEEL_ASYNC_FRAME_LIMIT);
    view->platform = platform;
    view->slab = &platform->slab;
    view->envelope = &platform->envelope;
    view->causal = &platform->causal;
    view->task_local = &platform->task_local;
    view->wait = &platform->wait;
    view->node = &platform->node;
    return view;
}

void kova_sl_task_free(sl_task_view_t* view) {
    if (view->platform->draining_frames || view->platform->cleanup_depth)
        keel_rt_fatal_trap("task retired with active deferred cleanup");
    keel_task_envelope_release(view->envelope);
    keel_task_local_release(*view->task_local);
    keel_cancel_owner_release(view->platform->inherited_cancel);
    keel_task_causal_clear_admissions(view->causal);
    keel_task_aligned_free(view);
}

// A local pump can run under a different scope on every resume. Bind only
// during the step (including destruction) and restore before parking.
void kova_sl_bind_cancel(sl_task_view_t* view) {
    keel_context_frame_t* frame = keel_current_frame();
    view->platform->saved_cancel = frame->cancel_state;
    frame->cancel_state = (struct keel_cancel_state*)view->platform->inherited_cancel;
    if (view->platform->cleanup_depth) mask_cleanup(view->platform);
}

void kova_sl_unbind_cancel(sl_task_view_t* view) {
    if (view->platform->cleanup_depth) keel_task_restore_shield(view->platform->saved_shield);
    keel_current_frame()->cancel_state = view->platform->saved_cancel;
    view->platform->saved_cancel = NULL;
}

extern void kova_sl_wait_wake(void* task, int32_t status);

static void sl_wait_retain(keel_wake_target_t* target) {
    sl_wait_target_t* wake = (void*)target;
    atomic_fetch_add_explicit(&wake->claimed, 1, memory_order_relaxed);
}

static void sl_wait_release(keel_wake_target_t* target) {
    sl_wait_target_t* wake = (void*)target;
    atomic_fetch_sub_explicit(&wake->claimed, 1, memory_order_release);
}

static void sl_wait_wake(keel_wake_target_t* target) {
    sl_wait_target_t* wake = (void*)target;
    sl_task_view_t* view = wake->task;
    keel_wait_gate_lock(&view->wait->gate);
    keel_wait_outcome_t outcome = keel_wait_op_outcome(view->wait);
    keel_wait_gate_unlock(&view->wait->gate);
    kova_sl_wait_wake(view, outcome);
}

void kova_sl_wait_reset(sl_task_view_t* view) {
    static const keel_wake_ops_t ops = {sl_wait_retain, sl_wait_release, sl_wait_wake};
    keel_wait_op_reset(view->wait);
    view->wait->waker = (keel_carrier_waker_t){(keel_wake_target_t*)&view->platform->wake_target, &ops};
    *view->node = (keel_carrier_wait_node_t){0};
}

void kova_sl_wait_drain(sl_task_view_t* view) {
    /* The channel waiter is already unregistered. A claimed wake can still
     * hold the task and take the scheduler gate until delivery finishes. */
    while (atomic_load_explicit(&view->platform->wake_target.claimed, memory_order_acquire) != 0)
        keel_wait_spin_yield();
}

_Static_assert(sizeof(keel_heartbeat_snapshot_t) == 40, "Kova heartbeat storage");

void kova_sl_heartbeat_enter(uint64_t now, const keel_async_frame_hdr_t* frame,
                             keel_heartbeat_snapshot_t* previous) {
    uint32_t sites[4] = {0};
    keel_sl_heartbeat_flatten_sites(frame, sites);
    *previous = keel_heartbeat_enter(now, sites[0], sites);
    keel_carrier_hb128_record_task_polled(keel_carrier_hb128_current());
}

void kova_sl_heartbeat_leave(const keel_heartbeat_snapshot_t* previous) {
    keel_heartbeat_leave(*previous);
}

void kova_sl_perf_suspend(void) { keel_perf_count(KEEL_PERF_stackless_suspends, 1); }
void kova_sl_perf_fallback(void) { keel_perf_count(KEEL_PERF_stackless_fallbacks, 1); }

/* Keep the target C structure-return convention at the exported boundary. */
extern void kova_sl_read_stats(keel_sl_sched_t*, keel_sl_stats_t*, bool global);

keel_sl_stats_t keel_sl_sched_stats(keel_sl_sched_t* sched) {
    keel_sl_stats_t stats;
    kova_sl_read_stats(sched, &stats, false);
    return stats;
}

keel_sl_stats_t keel_sl_global_stats(void) {
    keel_sl_stats_t stats;
    kova_sl_read_stats(NULL, &stats, true);
    return stats;
}
