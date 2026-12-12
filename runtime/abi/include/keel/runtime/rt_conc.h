#pragma once

#include "keel/runtime/rt_alloc.h"
#include "keel/runtime/rt_coro.h"
#include "keel/runtime/rt_sync.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

// Hierarchical cancellation state with legacy ABI storage.
#define KEEL_CANCEL_MAX_CHILDREN 16

struct keel_cancel_state {
    bool canceled;
    bool shielded;
    int64_t deadline_ns;
    struct keel_cancel_state* parent;
    struct keel_cancel_state* children[KEEL_CANCEL_MAX_CHILDREN];
    struct keel_cancel_owner* owner;
    keel_wait_queue_t waiters;
};

void keel_cancel_init(keel_cancel_state_t* cs, keel_cancel_state_t* parent, int64_t deadline_ns);
void keel_cancel_init_shielded(keel_cancel_state_t* cs, int64_t own_deadline_ns);
void keel_cancel_trigger(keel_cancel_state_t* cs);
bool keel_cancel_is_canceled(const keel_cancel_state_t* cs);

/* A parent must outlive its descendants. A subscription may be notified by
 * any thread, including inline during subscribe if cancellation already won.
 * Returns NULL after inline notification or for a NULL state. Otherwise the
 * caller must unsubscribe before reclaiming the state or callback argument.
 * Callbacks must return promptly and must not park or unsubscribe.
 * An unshielded subscription created by a task also observes its sticky bit
 * and retains its execution until unsubscribe, which drains any in-flight callback. */
typedef struct keel_cancel_subscription keel_cancel_subscription_t;
typedef void (*keel_cancel_notify_fn)(void* arg);
keel_cancel_subscription_t* keel_cancel_subscribe(keel_cancel_state_t* cs,
                                                  keel_cancel_notify_fn notify, void* arg);
void keel_cancel_unsubscribe(keel_cancel_subscription_t* subscription);

// Explicit CancelSource (token attaches to lexical tree; children cannot cancel parent)
typedef struct {
    keel_cancel_state_t state;
} keel_cancel_source_t;

void keel_cancel_source_init(keel_cancel_source_t* src);
void keel_cancel_source_cancel(keel_cancel_source_t* src);
keel_cancel_state_t* keel_cancel_source_token(keel_cancel_source_t* src);

// Structured concurrency `task.scope` with immediate Fail-Fast cancellation broadcast
#define KEEL_SCOPE_MAX_TASKS 32

typedef int (*keel_scoped_task_fn)(keel_cancel_state_t* cancel, void* arg, int64_t* result_out);

typedef struct {
    keel_scoped_task_fn fn;
    void* arg;
    keel_cancel_state_t cancel;
    int status;  // 0 = ok, >0 = business error, -1 = canceled
    int64_t result;
    bool finished;
} keel_scoped_task_t;

typedef struct {
    keel_cancel_state_t root_cancel;
    keel_scoped_task_t tasks[KEEL_SCOPE_MAX_TASKS];
    size_t task_count;
    int first_error;
    size_t error_count;
    bool fail_fast_triggered;
} keel_task_scope_group_t;

/* Deadlines are absolute monotonic times. Zero leaves admission untimed
 * unless the parent has a deadline. */
void keel_task_scope_group_init(keel_task_scope_group_t* grp, keel_cancel_state_t* parent, int64_t deadline_ns);
int keel_task_scope_spawn(keel_task_scope_group_t* grp, keel_scoped_task_fn fn, void* arg);
int keel_task_scope_join_all(keel_task_scope_group_t* grp);
// task.race: runs branches; first winner cancels all siblings and returns winner index
int keel_task_scope_race(keel_task_scope_group_t* grp, size_t* winner_idx, int64_t* winner_val);

typedef struct keel_vscope keel_vscope_t;
/* The scheduler and parent token outlive the scope. A NULL parent inherits
 * the current task's token. The local scheduler must be running while
 * joining active children. A task on that same scheduler can join.
 * An expired deadline closes admission. If the deadline expires during a
 * join, the scope cancels its children and waits for all of them to exit. */
keel_vscope_t* keel_vscope_create_ws(keel_ws_sched_t* sched, keel_cancel_state_t* parent,
                                    int64_t deadline_ns);
keel_vscope_t* keel_vscope_create_local(keel_local_sched_t* sched, keel_cancel_state_t* parent,
                                       int64_t deadline_ns);
keel_spawn_err_t keel_vscope_spawn(keel_vscope_t* scope, keel_scoped_task_fn fn, void* arg);
keel_cancel_state_t* keel_cancel_current(void);
void keel_vscope_cancel(keel_vscope_t* scope);
/* Join closes admission and waits for all admitted children. Returns the
 * first positive child error, -2 on expiry, -1 on cancellation, or 0. Join and destroy
 * belong to the scope owner and cannot be called from an owned child. */
int keel_vscope_join(keel_vscope_t* scope);
/* Cancels and joins any remaining children. Serialize with other callers. */
void keel_vscope_destroy(keel_vscope_t* scope);

/* Lexical TaskScope. Keep the guard and child arguments live until leave or
 * unwind. A guarded child observes scope cancellation via its sticky bit.
 * Join may suspend and runs before unwinding to the enclosing scope. */
typedef struct {
    keel_cleanup_node_t cleanup;
    keel_vscope_t* scope;
    int result;
    bool pinned;
} keel_task_scope_guard_t;

bool keel_task_scope_guard_enter_ws(keel_task_scope_guard_t* guard, keel_ws_sched_t* sched,
                                    int64_t deadline_ns);
bool keel_task_scope_guard_enter_local(keel_task_scope_guard_t* guard, keel_local_sched_t* sched,
                                       int64_t deadline_ns);
keel_spawn_err_t keel_task_scope_guard_spawn(keel_task_scope_guard_t* guard,
                                             keel_scoped_task_fn fn, void* arg);
int keel_task_scope_guard_leave(keel_task_scope_guard_t* guard, keel_cleanup_reason_t reason);

// Supervisor: detached background task pool with backpressure & graceful shutdown
typedef struct {
    keel_task_mgr_t mgr;
    keel_cancel_state_t shutdown_cancel;
    size_t max_detached;
    size_t spawned_detached;
    bool stopping;
    uint64_t frozen_chunk_alerts;
} keel_supervisor_t;

void keel_supervisor_init(keel_supervisor_t* sup, size_t max_detached);
keel_spawn_err_t keel_supervisor_spawn_detached(keel_supervisor_t* sup, keel_coro_fn_t fn, void* arg);
void keel_supervisor_shutdown_and_drain(keel_supervisor_t* sup, keel_chunk_pool_t* pool, void* stuck_chunk);

typedef struct keel_vsupervisor keel_vsupervisor_t;
/* Adopted work is admitted immediately and gets an independent shutdown
 * token. The scheduler outlives the supervisor. A zero limit is unlimited. */
keel_vsupervisor_t* keel_vsupervisor_create_ws(keel_ws_sched_t* sched, size_t max_detached);
keel_vsupervisor_t* keel_vsupervisor_create_local(keel_local_sched_t* sched, size_t max_detached);
keel_spawn_err_t keel_vsupervisor_adopt(keel_vsupervisor_t* supervisor,
                                       keel_scoped_task_fn fn, void* arg);
/* Stop closes admission and requests cooperative cancellation. Drain also
 * waits for every adopted task to exit. The owner calls drain and destroy
 * outside adopted work, while the scheduler is running. */
void keel_vsupervisor_stop(keel_vsupervisor_t* supervisor);
void keel_vsupervisor_drain(keel_vsupervisor_t* supervisor);
/* Drains any remaining work. Serialize with other callers. */
void keel_vsupervisor_destroy(keel_vsupervisor_t* supervisor);

#ifdef __cplusplus
}
#endif
