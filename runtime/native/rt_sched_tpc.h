#pragma once
#include "rt_sched_internal.h"
#include "kova/runtime/rt_io.h"
#include "rt_tpc_affinity.h"

typedef struct kova_tpc_group kova_tpc_group_t;

/* Startup waits for every carrier. shutdown is idempotent. The external
 * owner joins once and destroys only after all borrowers have returned. */
kova_tpc_group_t* kova_tpc_start(uint32_t count, uint32_t capacity, bool strict);
typedef bool (*kova_tpc_signal_fn)(keel_reactor_t*);
kova_tpc_group_t* kova_tpc_start_with_signal(uint32_t count, uint32_t capacity, bool strict,
                                             kova_tpc_signal_fn signal);
void kova_tpc_shutdown(kova_tpc_group_t* group);
void kova_tpc_admission_failed(void);
uint64_t kova_tpc_admission_failures(kova_tpc_group_t* group);
bool kova_tpc_join(kova_tpc_group_t* group);
void kova_tpc_destroy(kova_tpc_group_t* group);
int64_t kova_tpc_current_id(void);
int32_t kova_tpc_cpu(kova_tpc_group_t* group, uint32_t id);
int32_t kova_tpc_affinity(kova_tpc_group_t* group, uint32_t id);

/* limit_ns is relative, zero is a nonblocking poll. Signal is sticky even
 * before the owner enters the kernel. Only signal may run off-owner. */
keel_reactor_t* kova_reactor_local_create(void);
bool kova_reactor_local_turn(keel_reactor_t* reactor, uint64_t limit_ns);
bool kova_reactor_local_signal(keel_reactor_t* reactor);

int64_t kova_tpc_local_manager(void);
uint32_t kova_tpc_local_capacity(void);
bool kova_tpc_driving(void);
/* Owner-only, while bound. One synchronous wait may span many turns. */
bool kova_tpc_wait_begin(void);
void kova_tpc_wait_end(void);
bool kova_tpc_io_step(void);
/* Owner-only borrow, valid only while bound to this shard. */
keel_reactor_t* kova_tpc_local_reactor(void);
keel_sched_tpc_t* kova_tpc_endpoint(kova_tpc_group_t* group, uint32_t id);

enum { KOVA_TPC_ACCEPTED, KOVA_TPC_FULL, KOVA_TPC_CLOSED, KOVA_TPC_INVALID };
/* Exactly one of run or discard consumes an accepted payload on its owner.
 * On rejection neither runs. A NULL discard makes a message drain-only. */
int32_t kova_tpc_send(kova_tpc_group_t* group, uint32_t id, keel_coro_fn_t run,
                      keel_coro_fn_t discard, void* payload);
void kova_tpc_cancel_pending(kova_tpc_group_t* group);
bool kova_tpc_waiting(keel_sched_tpc_t* shard);
/* Standalone endpoints borrow an idle local scheduler. After owner close,
 * release the closed endpoint once all submitters have stopped using it. */
void kova_tpc_release_endpoint(keel_sched_tpc_t* shard);
kova_tpc_group_t* kova_tpc_current_group(void);

void kova_tpc_watch_link(void* storage, void* shard, keel_os_mutex_t* gate, int64_t fd);
void kova_tpc_watch_unlink(void* storage);
/* Returns a shard with its gate held, or NULL. */
void* kova_tpc_lock_watch_owner(int64_t fd, void* except);

/* Bounded scope on the caller's shard-local manager. Handles encode a slot
 * and generation; zero is invalid and destroyed handles are never reused.
 * The scope is non-owning: it borrows the shard carrier and never starts a
 * reactor or worker thread. deadline_ns is absolute monotonic time, or zero
 * for no deadline. */
typedef uint64_t kova_tpc_scope_t;
typedef int (*kova_tpc_scope_task_fn)(keel_cancel_state_t* cancel, void* arg,
                                      int64_t* result);
/* Explicit rejection when spawn is called off the owning shard. */
enum { KOVA_TPC_SCOPE_WRONG_SHARD = 5 };
kova_tpc_scope_t kova_tpc_scope_create(uint32_t capacity, int64_t deadline_ns);
uint32_t kova_tpc_scope_capacity(kova_tpc_scope_t scope);
int32_t kova_tpc_scope_spawn(kova_tpc_scope_t scope, kova_tpc_scope_task_fn run,
                             void* arg);
bool kova_tpc_scope_close(kova_tpc_scope_t scope);
void kova_tpc_scope_cancel(kova_tpc_scope_t scope);
int32_t kova_tpc_scope_join(kova_tpc_scope_t scope);
int32_t kova_tpc_scope_destroy(kova_tpc_scope_t scope);
uint32_t kova_tpc_scope_active(kova_tpc_scope_t scope);
uint32_t kova_tpc_scope_registrations(kova_tpc_scope_t scope);
uint64_t kova_tpc_scope_admitted(kova_tpc_scope_t scope);
uint64_t kova_tpc_scope_rejected(kova_tpc_scope_t scope);
uint64_t kova_tpc_scope_completed(kova_tpc_scope_t scope);
bool kova_tpc_scope_is_closed(kova_tpc_scope_t scope);

int64_t kova_vthread_pump_until(int64_t manager, int64_t limit, uint64_t deadline_ns);
uint64_t kova_local_next_deadline(keel_local_sched_t* local);
int32_t kova_sl_local_step_until(void* handle, uint64_t deadline_ns, bool cleanup_only);
#ifdef KOVA_RT_TEST_HOOKS
void kova_tpc_set_clock(uint64_t (*clock)(void));
#endif

enum {
    KOVA_TPC_CONTROL, KOVA_TPC_COMPLETION, KOVA_TPC_NORMAL,
    KOVA_TPC_BACKGROUND, KOVA_TPC_LANES
};
void* kova_vthread_local_stackless(int64_t manager);
// Wake callbacks run under the scheduler gate on timer changes. They
// must only signal, never allocate, reenter the scheduler or unbind.
void kova_sl_local_timer_changed(void* timers);
void kova_sl_local_submitted(void* handle);
#ifdef KOVA_RT_TEST_HOOKS
void kova_tpc_on_reserve(void (*hook)(uint32_t));
#endif
