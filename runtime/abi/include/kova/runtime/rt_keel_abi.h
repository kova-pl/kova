#pragma once

#include "kova/runtime/rt_coro.h"
#include "kova/runtime/rt_stackless.h"
#include "kova/runtime/rt_sync.h"

#ifdef __cplusplus
extern "C" {
#endif

/* Task-local snapshots use addresses of Keel String values in ABI words.
 * The runtime owns its copy until the binding and all inheriting tasks exit. */
int64_t keel_task_local_create(void);
int64_t keel_task_local_push(int64_t id, int64_t value_address);
int64_t keel_task_local_push_owned_buffer(int64_t id, int64_t value_address, int64_t buffer);
void keel_task_local_pop(int64_t binding);
bool keel_task_local_get(int64_t id, int64_t out_address);
uint64_t keel_task_deadline_ns(void);
bool keel_task_is_cancelled(void);

/* Non-inherited breaker admissions keyed by a task-local identity. Taking
 * the admission consumes it and returns zero when there is no watermark. */
uint64_t keel_task_causal_admit(int64_t breaker_id);
uint64_t keel_task_causal_take_admission(int64_t breaker_id);

/* Opaque i64 handles. Creation returns zero on failure. Pass live handles of
 * the corresponding kind, and serialize destruction with all other calls.
 * Zero selects the default worker count or an unlimited task count. */
int64_t keel_vthread_isolated_create(int64_t workers, int64_t max_tasks);
int64_t keel_vthread_local_create(int64_t max_tasks);
/* Stop new admissions, without invalidating outstanding permits. The
 * owner must still resolve its permits before joining or destroying.
 * Manager IDs support concurrent close, admission and retirement. They
 * cannot be cast to scheduler pointers. Scope, permit and other raw handles
 * still require their original lifetimes and exclusive destruction.
 * A self-join returns zero. Self-destroy is ignored and must be retried by
 * an external owner. Local drains require the creating thread. */
void keel_vthread_close(int64_t manager);
/* Report a positive application error during cleanup. Only the first
 * report wins, including during retirement. False means the caller must
 * handle the failure itself. Checked destruction returns that code, zero
 * for success or -1 for a stale handle or invalid caller. The legacy void
 * destructor aborts on an unobserved cleanup failure. */
bool keel_vthread_report_cleanup_failure(int64_t manager, int64_t code);
int64_t keel_vthread_destroy_checked(int64_t manager);
void keel_vthread_destroy(int64_t manager);
/* Internal non-suspending one-shot retirement check for LimitMgr.destroy():
 * returns true once on the calling OS thread only when that thread just
 * completed retiring and unlinking the handle from the registry. */
bool keel_vthread_is_retired(int64_t manager);
/* Internal non-suspending liveness query for wrappers retaining manager state.
 * It remains true while the manager is retiring and becomes false after the
 * runtime unlinks the handle. */
bool keel_vthread_is_registered(int64_t manager);
/* CPU callbacks use a separate bounded OS pool, borrow the caller's arena,
 * and complete before return. */
typedef int64_t (*keel_cpu_entry_fn_t)(int64_t arg);
int64_t keel_vthread_offload_cpu(int64_t manager, keel_cpu_entry_fn_t entry, int64_t arg);

/* Spawn returns a KEEL_SPAWN_* status. The dispatch variant links against
 * one top-level Keel function in the application:
 *     fn keel_vthread_entry(entry: i64, arg: i64) void
 * Both compilers emit kova_fn_keel_vthread_entry for that definition. The
 * caller must keep any resources referenced by arg alive until tasks drain. */
int64_t keel_vthread_spawn_dispatch(int64_t manager, int64_t entry, int64_t arg);
void keel_vthread_call_entry(int64_t entry, int64_t arg);
int64_t keel_vthread_spawn_native(int64_t manager, keel_coro_fn_t fn, void* arg);
typedef void (*keel_spawn_permit_callback_t)(int64_t permit);
/* Returns a permit handle or a negated KEEL_SPAWN_* failure. */
int64_t keel_vthread_spawn_prepare(int64_t manager, int64_t size, int64_t alignment);
/* Call done(context) once after a committed run or cancellation drop. The
 * caller retains context and must unwind its own rejection/abort paths. */
int64_t keel_vthread_spawn_prepare_notified(int64_t manager, int64_t size, int64_t alignment,
                                           keel_spawn_permit_callback_t done, int64_t context);
/* A scope reservation also keeps the scope active until abort or child exit.
 * Commit after cancellation runs the drop callback on the target worker.
 * Resolve all permits before joining or destroying their owner. */
int64_t keel_vthread_scope_spawn_prepare(int64_t scope, int64_t size, int64_t alignment);
/* Explicit reservations may span user calls. Join returns -3 until these
 * are resolved. The prepare variant above is for immediate lowering only. */
int64_t keel_vthread_scope_try_reserve(int64_t scope, int64_t size, int64_t alignment);
int64_t keel_vthread_spawn_permit_storage(int64_t permit);
void keel_vthread_spawn_permit_commit(int64_t permit, keel_spawn_permit_callback_t run,
                                      keel_spawn_permit_callback_t drop);
void keel_vthread_spawn_permit_abort(int64_t permit);
/* Tier 4 spawn: drives an LLVM switched-resume coroutine on the
 * manager's stackless scheduler. Returns a KEEL_SPAWN_* status. */
int64_t keel_vthread_spawn_stackless(int64_t manager, keel_sl_entry_fn_t entry, void* arg);

/* Pump never parks to await work. Return the number of deadline deliveries
 * and task dispatches (at most limit), or -1 for an invalid budget, nonlocal
 * manager, foreign thread or recursive drive. Tasks yield cooperatively. */
int64_t keel_vthread_pump(int64_t manager, int64_t limit);
/* Join waits for the manager to drain, returning 1 on success and 0 on
 * timeout or an invalid caller. The deadline is absolute monotonic time in
 * nanoseconds, or zero for an indefinite wait. The local manager's owner
 * drives its tasks by joining. Call join and destroy outside managed work. */
int64_t keel_vthread_join(int64_t manager, int64_t deadline_ns);
/* Close admission, then observe both scheduling lanes and CPU jobs.
 * 0 or a positive cleanup failure code is a stable terminal result.
 * -1 invalid owner/deadline, -2 timeout, -3 caller canceled. Retry the
 * last two on the same manager. No result transfers or releases a scope's
 * loans. A local dispatch step cannot be preempted by the deadline. */
int64_t keel_vthread_join_cleanup(int64_t manager, int64_t deadline_ns);
int64_t keel_vthread_spawned(int64_t manager);
int64_t keel_vthread_completed(int64_t manager);
int64_t keel_vthread_active(int64_t manager);
/* Reports the current isolated worker index, or -1 outside isolated workers.
 * A virtual thread can observe a different index after a blocking call. */
int64_t keel_vthread_worker_index(void);
int64_t keel_sl_stats_spawned(void);
int64_t keel_sl_stats_suspends(void);
int64_t keel_sl_stats_frame_bytes_peak(void);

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

/* Scoped dispatch uses the same application entry point as manager dispatch.
 * The scope borrows its manager. For a local manager, drive pending children
 * with the manager's owner or join from a task running on that manager. */
int64_t keel_vthread_scope_create(int64_t manager, int64_t deadline_ns);
int64_t keel_vthread_scope_spawn_dispatch(int64_t scope, int64_t entry, int64_t arg);
void keel_vthread_scope_cancel(int64_t scope);
int64_t keel_vthread_scope_join(int64_t scope);
/* Close admission and sample full drain without waiting or dispatching. */
bool keel_vthread_scope_poll(int64_t scope);
void keel_vthread_scope_record_error(int64_t scope, int64_t error, bool fail_fast);
int64_t keel_vthread_scope_join_error(int64_t scope);
void keel_vthread_scope_destroy(int64_t scope);

/* Scoped children can cancel or time out these waits. Slots follow the same
 * ownership rules as the vthread channel ABI above. */
int64_t keel_sync_chan_create_with_permits(int64_t capacity);
int64_t keel_sync_chan_reserve(int64_t channel, int64_t deadline_ns, int64_t size,
                               int64_t alignment, int64_t out);
int64_t keel_sync_permit_storage(int64_t handle);
void keel_sync_permit_send(int64_t handle);
void keel_sync_permit_abort(int64_t handle);
int64_t keel_sync_chan_send(int64_t channel, int64_t value);
int64_t keel_sync_chan_recv(int64_t channel, int64_t slot);
void keel_sync_chan_destroy(int64_t channel);

/* Configure each arm on caller-owned scratch before waiting. Serialize use
 * of a select handle and keep its borrowed channels alive through the wait.
 * Tick delays are relative nanoseconds, with nonpositive delays ready at
 * entry. Wait returns a zero-based winning arm, or -1 without a winner. */
int64_t keel_abi_select_create(int64_t arm_count);
void keel_abi_select_set_recv(int64_t sel, int64_t index, int64_t channel_handle);
void keel_abi_select_set_send(int64_t sel, int64_t index, int64_t channel_handle, int64_t value);
void keel_abi_select_set_tick(int64_t sel, int64_t index, int64_t delay_ns);
void keel_abi_select_set_canceled(int64_t sel, int64_t index);
int64_t keel_abi_select_wait(int64_t sel);
/* cursor points to a zero-initialized atomic uint64_t owned by the select site. */
int64_t keel_abi_select_wait_fair(int64_t sel, void* cursor);
int64_t keel_abi_select_status(int64_t sel); /* KEEL_SYNC_WAIT_* */
int64_t keel_abi_select_value(int64_t sel);  /* valid for a successful recv */
void keel_abi_select_destroy(int64_t sel);
/* Flat, platform-independent arm layout for the stack-inline select fast
 * path. Using three i64 fields avoids C union/enum padding differences across
 * macOS, Linux, and Windows. `kind` uses the keel_select_kind_t values, while
 * `arg0`/`arg1` carry a channel handle and (for send) the packed payload, or
 * a relative tick delay for a deadline arm. */
typedef struct {
    int64_t kind;
    int64_t arg0;
    int64_t arg1;
} keel_abi_select_arm_t;
/* Stack-buffer fast path for future compiler lowering: at most 16 arms,
 * caller-owned scratch, relative tick delays. Returns the winning zero-based
 * arm or -1, writing a successful receive to value_out. */
int64_t keel_abi_select_wait_inline(keel_select_arm_t* arms, int64_t arm_count,
                                    int64_t* value_out);
/* Stack-buffer fast path with the flat arm layout above. Returns the winning
 * zero-based arm or -1, writing a successful receive to value_out and the
 * exact keel_select_wait status to status_out. */
int64_t keel_abi_select_wait_inline_ex(keel_abi_select_arm_t* arms, int64_t arm_count,
                                       int64_t* value_out, int64_t* status_out);

/* Runtime-internal marker. Its deadline field carries the entry clock sample
 * and subsequent arms retain their zero-based source ordinals. */
#define KEEL_SELECT_ABI_ORDERED ((keel_select_kind_t)(KEEL_SELECT_DEADLINE + 1))

int64_t keel_sync_mutex_create(void);
int64_t keel_sync_mutex_lock(int64_t mutex);
void keel_sync_mutex_unlock(int64_t mutex);
void keel_sync_mutex_destroy(int64_t mutex);

int64_t keel_sync_sem_create(int64_t permits);
int64_t keel_sync_sem_acquire(int64_t semaphore);
void keel_sync_sem_release(int64_t semaphore);
void keel_sync_sem_destroy(int64_t semaphore);

int64_t keel_sync_completion_create(void);
void keel_sync_completion_complete(int64_t completion);
int64_t keel_sync_completion_wait(int64_t completion);
void keel_sync_completion_destroy(int64_t completion);

enum {
    KEEL_SYNC_SHARE_CHANNEL = 1,
    KEEL_SYNC_SHARE_MUTEX,
    KEEL_SYNC_SHARE_SEMAPHORE,
    KEEL_SYNC_SHARE_COMPLETION,
};
/* Share a borrowed, kind-checked token through a scalar dispatch argument.
 * A token stays valid until destruction. The owner must let borrowers finish
 * before destroying the resource. A failed lookup returns zero. */
int64_t keel_sync_export_handle(int64_t handle, int64_t kind);
int64_t keel_sync_import_handle(int64_t token, int64_t kind);

int64_t keel_io_reactor_create(void);
/* A deadline that cuts the sleep short returns KEEL_IO_WOULD_BLOCK. */
int64_t keel_io_reactor_sleep_ns(int64_t reactor, int64_t ns);
void keel_io_reactor_destroy(int64_t reactor);
int64_t keel_io_offload_create(int64_t workers, int64_t capacity);
void keel_io_offload_destroy(int64_t pool);

int64_t keel_fs_os_open(const char* root);
int64_t keel_fs_os_mkdir_all(int64_t fs, const char* path);
const char* keel_fs_os_temp_dir(int64_t fs);
/* Snapshot is owned by the caller until snapshot_drop. A checked replacement
 * advances it to the new inode. Negative status requires guarded rollback. */
uintptr_t keel_fs_os_snapshot(int64_t fs, const char* path);
void keel_fs_os_snapshot_drop(uintptr_t snapshot);
int64_t keel_fs_os_snapshot_field(uintptr_t snapshot, int32_t field);
int32_t keel_fs_os_kind_status(int64_t fs, const char* path);
int32_t keel_fs_os_create_atomic(int64_t fs, const char* path, const char* content, uintptr_t* snapshot_out);
int32_t keel_fs_os_remove_checked(int64_t fs, const char* path, uintptr_t snapshot, const char* expected);
int32_t keel_fs_os_remove_checked_report(int64_t fs, const char* path, uintptr_t snapshot,
                                         const char* expected, char* quarantine_out, size_t quarantine_cap);
int32_t keel_fs_os_publish_staged(int64_t fs, const char* stage_path, const char* target_path,
                                  uintptr_t stage_snap, uintptr_t target_snap,
                                  const char* expected_before, const char* expected_after);
int32_t keel_fs_os_sync_parent_durable(int64_t fs, const char* path);
int32_t keel_fs_os_replace_checked(int64_t fs, const char* path, uintptr_t snapshot,
                                   const char* expected, const char* replacement);
int64_t keel_fs_os_write_atomic(int64_t fs, const char* path, const char* content);
int64_t keel_fs_os_write_bytes_atomic(int64_t fs, const char* path, int64_t bytes_handle);
int64_t keel_fs_os_write_bytes_atomic_nofsync(int64_t fs, const char* path, int64_t bytes_handle);
int64_t keel_fs_cache_crc32(int64_t bytes_handle);
int64_t keel_fs_os_cache_publish(int64_t fs, const char* path, const char* digest, int64_t bytes_handle);
int64_t keel_fs_os_cache_sync_parent(int64_t fs, const char* path);
/* Returns 1 for copy-on-write clone, 0 for a byte copy, and -1 on failure. */
int64_t keel_fs_os_materialize(int64_t from, const char* source, int64_t to, const char* path,
                               int64_t limit, int64_t mode);
/* Nonblocking shared/exclusive lock. Release with keel_rt_host_unlock_file. */
int64_t keel_fs_os_cache_lock(int64_t fs, const char* path, int64_t exclusive);
void keel_fs_os_cache_touch(int64_t fs, const char* path, int64_t debounce_seconds);
int64_t keel_fs_os_cache_available(int64_t fs);
const char* keel_fs_os_read_string(int64_t fs, const char* path, int64_t max_bytes);
int64_t keel_fs_os_exists(int64_t fs, const char* path);
int64_t keel_fs_os_is_dir(int64_t fs, const char* path);
int64_t keel_fs_os_is_file(int64_t fs, const char* path);
/* Rename within the capability root. Returns a KEEL_IO_* status. */
int64_t keel_fs_os_rename(int64_t fs, const char* from, const char* to);
/* Sorted direct entry names, newline separated, in the active arena when one
 * is scoped; otherwise the caller owns the returned bytes. */
const char* keel_fs_os_read_dir(int64_t fs, const char* path);
int64_t keel_fs_os_remove(int64_t fs, const char* path);
void keel_fs_os_destroy(int64_t fs);
/* Read immediately after open/read/temp_dir without an intervening suspension.
 * Empty files return "" with KEEL_IO_OK. Strings outlive the Fs handle. */
int64_t keel_fs_os_last_err(void);

/* Native streaming handles. Failures are negative status codes. Open and
 * readdir return owned handles. Transfer offsets -1 and -2 select the
 * sequential cursor and append, respectively. Metadata returns byte size
 * for regular files and -1 for directories. Directory names borrow storage
 * from the snapshot and are empty on invalid UTF-8. */
int64_t keel_fs_stream_open(int64_t fs, const char* path, int64_t path_len, int64_t mode);
int64_t keel_fs_stream_read(int64_t file, int64_t offset, int64_t len, int64_t bytes);
int64_t keel_fs_stream_write(int64_t file, int64_t offset, int64_t bytes);
int64_t keel_fs_stream_sync(int64_t file, bool data_only);
int64_t keel_fs_stream_metadata(int64_t file);
int64_t keel_fs_stream_readdir(int64_t file, int64_t limit);
int64_t keel_fs_stream_dir_count(int64_t snapshot);
const char* keel_fs_stream_dir_name(int64_t snapshot, int64_t index);
int64_t keel_fs_stream_dir_kind(int64_t snapshot, int64_t index);
void keel_fs_stream_dir_destroy(int64_t snapshot);
int64_t keel_fs_stream_close(int64_t file);
/* Synchronous cleanup only. These may block the calling OS thread. */
int64_t keel_fs_stream_write_cleanup(int64_t file, int64_t bytes);
void keel_fs_stream_drop(int64_t file);

int64_t keel_os_args_count(void);
const char* keel_os_arg(int64_t index);
const char* keel_os_cwd(void);
int64_t keel_os_pid(void);
void keel_os_exit(int64_t code);
/* POSIX CLOCK_REALTIME / Windows FILETIME converted to Unix epoch ns. */
int64_t keel_wall_now_ns(void);
/* Runtime-internal environment override used by the self-hosted CLI
 * to forward --coro-mode to the embedded backend. */
void keel_rt_set_env(const char* name, const char* value);

#ifdef __cplusplus
}
#endif
