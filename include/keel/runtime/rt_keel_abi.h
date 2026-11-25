#pragma once

#include "keel/runtime/rt_coro.h"
#include "keel/runtime/rt_sync.h"

#ifdef __cplusplus
extern "C" {
#endif

/* Opaque i64 handles. Creation returns zero on failure. Pass live handles of
 * the corresponding kind, and serialize destruction with all other calls.
 * Zero selects the default worker count or an unlimited task count. */
int64_t keel_vthread_isolated_create(int64_t workers, int64_t max_tasks);
int64_t keel_vthread_local_create(int64_t max_tasks);
void keel_vthread_destroy(int64_t manager);

/* Spawn returns a KEEL_SPAWN_* status. The dispatch variant links against
 * one top-level Keel function in the application:
 *     fn keel_vthread_entry(entry: i64, arg: i64) void
 * Both compilers emit keel_fn_keel_vthread_entry for that definition. The
 * caller must keep any resources referenced by arg alive until tasks drain. */
int64_t keel_vthread_spawn_dispatch(int64_t manager, int64_t entry, int64_t arg);
int64_t keel_vthread_spawn_native(int64_t manager, keel_coro_fn_t fn, void* arg);

/* Join waits for the manager to drain, returning 1 on success and 0 on
 * timeout or an invalid caller. The deadline is absolute monotonic time in
 * nanoseconds, or zero for an indefinite wait. The local manager's owner
 * drives its tasks by joining. Call join and destroy outside managed work. */
int64_t keel_vthread_join(int64_t manager, int64_t deadline_ns);
int64_t keel_vthread_spawned(int64_t manager);
int64_t keel_vthread_completed(int64_t manager);
int64_t keel_vthread_active(int64_t manager);
/* Reports the current isolated worker index, or -1 outside isolated workers.
 * A virtual thread can observe a different index after a blocking call. */
int64_t keel_vthread_worker_index(void);

int64_t keel_vthread_chan_create(int64_t capacity);
void keel_vthread_chan_close(int64_t channel);
void keel_vthread_chan_destroy(int64_t channel);

/* Send and receive wait indefinitely and return a KEEL_WAIT_* status.
 * Receive updates the caller-owned slot on success. Keep each slot private
 * to one receiver and use a separate slot for each concurrent receive. */
int64_t keel_vthread_chan_send(int64_t channel, int64_t value);
int64_t keel_vthread_chan_recv(int64_t channel, int64_t slot);
/* Nonblocking receive returns 1 if a value was transferred, or 0 otherwise. */
int64_t keel_vthread_chan_try_recv(int64_t channel, int64_t slot);
int64_t keel_vthread_slot_create(void);
int64_t keel_vthread_slot_value(int64_t slot);
void keel_vthread_slot_destroy(int64_t slot);

#ifdef __cplusplus
}
#endif
