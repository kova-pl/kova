/* The portable seed can initialize borrowed tokens, park without a token,
 * and release native records. Live subscriptions require the Kova runtime. */
#include "keel/runtime/rt_conc.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_sync.h"

#include <stdio.h>
#include <stdlib.h>

void keel_cancel_init(keel_cancel_state_t* state, keel_cancel_state_t* parent, int64_t deadline) {
    if (parent && parent->deadline_ns > 0 && (deadline <= 0 || parent->deadline_ns < deadline)) {
        deadline = parent->deadline_ns;
    }
    *state = (keel_cancel_state_t){.deadline_ns = deadline, .parent = parent};
}

struct keel_cancel_owner* keel_cancel_owner_retain(const keel_cancel_state_t* state) {
    if (state && state->owner) abort();
    return NULL;
}

void keel_cancel_owner_release(struct keel_cancel_owner* owner) { if (owner) abort(); }

bool keel_cancel_is_canceled(const keel_cancel_state_t* state) {
    for (; state; state = state->shielded ? NULL : state->parent) {
        if (state->canceled) return true;
    }
    return false;
}

keel_cancel_subscription_t* keel_cancel_subscribe(keel_cancel_state_t* state, keel_cancel_notify_fn notify, void* arg) {
    (void)arg;
    if (state && notify) abort();
    return NULL;
}

void keel_cancel_unsubscribe(keel_cancel_subscription_t* sub) { if (sub) abort(); }

void keel_cancel_trigger(keel_cancel_state_t* state) {
    if (!state) return;
    if (state->waiters.head) abort();
    state->canceled = true;
}

void keel_cancel_notify_task(keel_exec_rec_t* task, keel_cancel_state_t* state) {
    (void)task;
    keel_cancel_trigger(state);
}

keel_cancel_state_t* keel_cancel_current(void) { return keel_task_io_cancel(); }

/* The frozen seed and native archive reference these entry points before
 * the seed can emit the self-hosted sync archive. */
static _Noreturn void seed_sync_unavailable(void) {
    fputs("kova-seed: synchronization requires the self-hosted runtime\n", stderr);
    abort();
}

#define SEED_SYNC_STUB(result, name, ...) result name(__VA_ARGS__) { seed_sync_unavailable(); }
#define WAIT_LIMITS keel_cancel_state_t* cancel, int64_t deadline_ns
#define CHANNEL keel_mpmc_chan_t* ch
#define WAIT_ARM keel_wait_op_t* op, keel_carrier_wait_node_t* node

SEED_SYNC_STUB(keel_vscope_t*, keel_vscope_create_local, keel_local_sched_t* sched, keel_cancel_state_t* parent, int64_t deadline_ns)
SEED_SYNC_STUB(keel_vscope_t*, keel_vscope_create_ws, keel_ws_sched_t* sched, keel_cancel_state_t* parent, int64_t deadline_ns)
SEED_SYNC_STUB(keel_spawn_err_t, keel_vscope_spawn, keel_vscope_t* scope, keel_scoped_task_fn fn, void* arg)
SEED_SYNC_STUB(int, keel_vscope_join, keel_vscope_t* scope)
SEED_SYNC_STUB(void, keel_vscope_destroy, keel_vscope_t* scope)
SEED_SYNC_STUB(void, keel_completion_init, keel_completion_t* c)
SEED_SYNC_STUB(void, keel_completion_complete, keel_completion_t* c)
SEED_SYNC_STUB(keel_wait_status_t, keel_completion_wait, keel_completion_t* c, WAIT_LIMITS)
SEED_SYNC_STUB(void, keel_mpmc_chan_wait_op_cancel_recv, CHANNEL, WAIT_ARM)

/* Older seed objects name the handle ABI even when compiling only. */
SEED_SYNC_STUB(int64_t, keel_vthread_chan_create, int64_t capacity)
SEED_SYNC_STUB(void, keel_vthread_chan_close, int64_t channel)
SEED_SYNC_STUB(void, keel_vthread_chan_destroy, int64_t channel)
SEED_SYNC_STUB(int64_t, keel_vthread_chan_send, int64_t channel, int64_t value)
SEED_SYNC_STUB(int64_t, keel_vthread_chan_recv, int64_t channel, int64_t slot)
SEED_SYNC_STUB(int64_t, keel_vthread_chan_try_recv, int64_t channel, int64_t slot)
SEED_SYNC_STUB(int64_t, keel_sync_export_handle, int64_t handle, int64_t kind)
SEED_SYNC_STUB(int64_t, keel_sync_import_handle, int64_t token, int64_t kind)
SEED_SYNC_STUB(void, keel_sync_chan_destroy, int64_t channel)
SEED_SYNC_STUB(int64_t, keel_sync_chan_send, int64_t channel, int64_t value)
SEED_SYNC_STUB(int64_t, keel_sync_chan_recv, int64_t channel, int64_t slot)
SEED_SYNC_STUB(int64_t, keel_sync_mutex_create, void)
SEED_SYNC_STUB(int64_t, keel_sync_mutex_lock, int64_t handle)
SEED_SYNC_STUB(void, keel_sync_mutex_unlock, int64_t handle)
SEED_SYNC_STUB(void, keel_sync_mutex_destroy, int64_t handle)
SEED_SYNC_STUB(int64_t, keel_sync_sem_create, int64_t permits)
SEED_SYNC_STUB(int64_t, keel_sync_sem_acquire, int64_t handle)
SEED_SYNC_STUB(void, keel_sync_sem_release, int64_t handle)
SEED_SYNC_STUB(void, keel_sync_sem_destroy, int64_t handle)
SEED_SYNC_STUB(int64_t, keel_sync_completion_create, void)
SEED_SYNC_STUB(void, keel_sync_completion_complete, int64_t handle)
SEED_SYNC_STUB(int64_t, keel_sync_completion_wait, int64_t handle)
SEED_SYNC_STUB(void, keel_sync_completion_destroy, int64_t handle)

int64_t keel_vthread_slot_create(void) { return (int64_t)(intptr_t)calloc(1, sizeof(int64_t)); }
int64_t keel_vthread_slot_value(int64_t slot) { return *(int64_t*)(intptr_t)slot; }
void keel_vthread_slot_destroy(int64_t slot) { free((void*)(intptr_t)slot); }

#if defined(_WIN32)
/* COFF resolves all references in an extracted archive member before
 * discarding unused sections. These references never run in the seed. */
SEED_SYNC_STUB(void, keel_cancel_source_init, keel_cancel_source_t* src)
SEED_SYNC_STUB(void, keel_cancel_source_cancel, keel_cancel_source_t* src)
SEED_SYNC_STUB(keel_cancel_state_t*, keel_cancel_source_token, keel_cancel_source_t* src)
SEED_SYNC_STUB(void, keel_vscope_cancel, keel_vscope_t* scope)
SEED_SYNC_STUB(keel_mpmc_chan_t*, keel_mpmc_chan_create, size_t capacity)
SEED_SYNC_STUB(keel_mpmc_chan_t*, keel_mpmc_chan_create_with_permits, size_t capacity)
SEED_SYNC_STUB(void, keel_mpmc_chan_close, CHANNEL)
SEED_SYNC_STUB(void, keel_mpmc_chan_destroy, CHANNEL)
SEED_SYNC_STUB(keel_wait_status_t, keel_mpmc_chan_reserve_wait, CHANNEL, WAIT_LIMITS)
SEED_SYNC_STUB(void, keel_mpmc_chan_finish_permit, CHANNEL, bool send, int64_t value)
SEED_SYNC_STUB(bool, keel_mpmc_chan_try_recv, CHANNEL, int64_t* out)
SEED_SYNC_STUB(bool, keel_mpmc_chan_try_recv_status, CHANNEL, int64_t* out, keel_wait_status_t* status)
SEED_SYNC_STUB(bool, keel_mpmc_chan_try_send_status, CHANNEL, int64_t value, keel_wait_status_t* status)
SEED_SYNC_STUB(keel_wait_status_t, keel_mpmc_chan_recv_wait, CHANNEL, int64_t* out, WAIT_LIMITS)
SEED_SYNC_STUB(keel_wait_status_t, keel_mpmc_chan_send_wait, CHANNEL, int64_t value, WAIT_LIMITS)
SEED_SYNC_STUB(bool, keel_mpmc_chan_wait_op_arm_recv, CHANNEL, WAIT_ARM, int64_t* out, keel_wait_status_t* status)
SEED_SYNC_STUB(bool, keel_mpmc_chan_wait_op_arm_send, CHANNEL, int64_t value, WAIT_ARM, keel_wait_status_t* status)
SEED_SYNC_STUB(keel_wait_status_t, keel_select_wait, const keel_select_arm_t* arms, size_t count, WAIT_LIMITS, size_t* winner)
SEED_SYNC_STUB(void, keel_comutex_init, keel_comutex_t* mutex)
SEED_SYNC_STUB(bool, keel_comutex_try_lock, keel_comutex_t* mutex)
SEED_SYNC_STUB(keel_wait_status_t, keel_comutex_lock, keel_comutex_t* mutex, WAIT_LIMITS)
SEED_SYNC_STUB(void, keel_comutex_unlock, keel_comutex_t* mutex)
SEED_SYNC_STUB(void, keel_semaphore_init, keel_semaphore_t* s, int64_t permits)
SEED_SYNC_STUB(keel_wait_status_t, keel_semaphore_acquire_wait, keel_semaphore_t* s, WAIT_LIMITS)
SEED_SYNC_STUB(void, keel_semaphore_release, keel_semaphore_t* s)
#endif
