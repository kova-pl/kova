/* Runtime-core fallbacks used only by seed and bootstrap links that omit
 * libkova_rt_core. The final Stage-1 executable supplies these symbols from
 * the real runtime archive. */
#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>
#include "kova/runtime/rt_coro.h"
#include "kova/runtime/rt_stackless.h"

#if defined(__GNUC__) || defined(__clang__)
#define SEED_WEAK __attribute__((weak))
#else
#define SEED_WEAK
#endif

/* The bootstrap recorder references these hooks before libkova_rt_core
 * exists. The public compiler links without this seed archive. */
#if defined(__GNUC__) || defined(__clang__)
#define SEED_WEAK __attribute__((weak))
#else
#define SEED_WEAK
#endif

SEED_WEAK void kova_obs_install(uintptr_t cell, uint32_t elevated);
void kova_obs_install(uintptr_t cell, uint32_t elevated) {
    (void)cell;
    (void)elevated;
}

SEED_WEAK void kova_obs_manager(uint16_t kind, uint32_t loc, uint64_t arena,
    uint64_t ledger, uint64_t bytes, uint8_t reason);
void kova_obs_manager(uint16_t kind, uint32_t loc, uint64_t arena,
    uint64_t ledger, uint64_t bytes, uint8_t reason) {
    (void)kind;
    (void)loc;
    (void)arena;
    (void)ledger;
    (void)bytes;
    (void)reason;
}

/* The ring uses this address to identify arena retirement events. */
SEED_WEAK void keel_mem_warn_arena_bloat(uintptr_t label, int64_t used, int64_t live);
void keel_mem_warn_arena_bloat(uintptr_t label, int64_t used, int64_t live) {
    (void)label;
    (void)used;
    (void)live;
}

/* Stage-1 can reference scheduler entry points while the runtime core archive
 * is intentionally absent from the seed link.  The seed cannot execute these
 * operations, so fail through the same result convention as other bootstrap
 * scheduler stubs. */
SEED_WEAK int64_t keel_vthread_spawn_dispatch(int64_t manager, int64_t entry, int64_t arg);
int64_t keel_vthread_spawn_dispatch(int64_t manager, int64_t entry, int64_t arg) {
    (void)manager;
    (void)entry;
    (void)arg;
    return -1;
}

SEED_WEAK void keel_vthread_call_entry(int64_t entry, int64_t arg);
void keel_vthread_call_entry(int64_t entry, int64_t arg) {
    (void)entry;
    (void)arg;
}

SEED_WEAK int64_t keel_vthread_active(int64_t manager);
int64_t keel_vthread_active(int64_t manager) {
    (void)manager;
    return 0;
}

SEED_WEAK bool keel_vthread_is_registered(int64_t manager);
bool keel_vthread_is_registered(int64_t manager) {
    (void)manager;
    return false;
}

SEED_WEAK int64_t keel_tcp_listen_addr(const char* host, int64_t port);
int64_t keel_tcp_listen_addr(const char* host, int64_t port) {
    (void)host;
    (void)port;
    return -1;
}

SEED_WEAK int64_t keel_tcp_connect_addr(const char* host, int64_t port);
int64_t keel_tcp_connect_addr(const char* host, int64_t port) {
    (void)host;
    (void)port;
    return -1;
}

SEED_WEAK int64_t keel_net_local_port(int64_t fd);
int64_t keel_net_local_port(int64_t fd) {
    (void)fd;
    return -1;
}

SEED_WEAK void keel_obs_log_stop(void);
void keel_obs_log_stop(void) {}

SEED_WEAK void keel_obs_log_drain(int64_t line, int64_t scratch);
void keel_obs_log_drain(int64_t line, int64_t scratch) {
    (void)line;
    (void)scratch;
}

SEED_WEAK uintptr_t keel_sync_resource_lock(uintptr_t owner);
uintptr_t keel_sync_resource_lock(uintptr_t owner) {
    (void)owner;
    return 0;
}

SEED_WEAK void keel_sync_resource_unlock(uintptr_t source);
void keel_sync_resource_unlock(uintptr_t source) {
    (void)source;
}

/* Windows seed-link fallback for scheduler retirement checks. */
SEED_WEAK bool keel_vthread_is_retired(int64_t manager);
bool keel_vthread_is_retired(int64_t manager) {
    (void)manager;
    return false;
}

/* The Windows Stage-1 link includes the scheduler seed object but omits the
 * runtime-core scheduler implementation. Keep the rest of the virtual-thread
 * handle ABI linkable until the real runtime core is available. */
SEED_WEAK int64_t keel_vthread_local_create(int64_t limit);
int64_t keel_vthread_local_create(int64_t limit) {
    (void)limit;
    return 0;
}

SEED_WEAK int64_t keel_vthread_spawn_prepare(int64_t manager, int64_t size,
    int64_t alignment);
int64_t keel_vthread_spawn_prepare(int64_t manager, int64_t size,
    int64_t alignment) {
    (void)manager;
    (void)size;
    (void)alignment;
    return -1;
}

SEED_WEAK int64_t keel_vthread_scope_spawn_prepare(int64_t scope, int64_t size,
    int64_t alignment);
int64_t keel_vthread_scope_spawn_prepare(int64_t scope, int64_t size,
    int64_t alignment) {
    (void)scope;
    (void)size;
    (void)alignment;
    return -1;
}

SEED_WEAK int64_t keel_vthread_scope_try_reserve(int64_t scope, int64_t size,
    int64_t alignment);
int64_t keel_vthread_scope_try_reserve(int64_t scope, int64_t size,
    int64_t alignment) {
    (void)scope;
    (void)size;
    (void)alignment;
    return -1;
}

SEED_WEAK int64_t keel_vthread_spawn_permit_storage(int64_t permit);
int64_t keel_vthread_spawn_permit_storage(int64_t permit) {
    (void)permit;
    return -1;
}

SEED_WEAK void keel_vthread_spawn_permit_commit(int64_t permit,
    void (*run)(int64_t), void (*drop)(int64_t));
void keel_vthread_spawn_permit_commit(int64_t permit, void (*run)(int64_t),
    void (*drop)(int64_t)) {
    (void)permit;
    (void)run;
    (void)drop;
}

SEED_WEAK void keel_vthread_spawn_permit_abort(int64_t permit);
void keel_vthread_spawn_permit_abort(int64_t permit) {
    (void)permit;
}

SEED_WEAK int64_t keel_vthread_pump(int64_t manager, int64_t limit);
int64_t keel_vthread_pump(int64_t manager, int64_t limit) {
    (void)manager;
    (void)limit;
    return -1;
}

SEED_WEAK int64_t keel_vthread_join(int64_t manager, int64_t deadline_ns);
int64_t keel_vthread_join(int64_t manager, int64_t deadline_ns) {
    (void)manager;
    (void)deadline_ns;
    return 0;
}

SEED_WEAK int64_t keel_vthread_spawned(int64_t manager);
int64_t keel_vthread_spawned(int64_t manager) {
    (void)manager;
    return 0;
}

SEED_WEAK int64_t keel_vthread_completed(int64_t manager);
int64_t keel_vthread_completed(int64_t manager) {
    (void)manager;
    return 0;
}

SEED_WEAK void keel_vthread_close(int64_t manager);
void keel_vthread_close(int64_t manager) {
    (void)manager;
}

SEED_WEAK bool keel_vthread_report_cleanup_failure(int64_t manager, int64_t code);
bool keel_vthread_report_cleanup_failure(int64_t manager, int64_t code) {
    (void)manager;
    (void)code;
    return false;
}

SEED_WEAK int64_t keel_vthread_join_cleanup(int64_t manager, int64_t deadline_ns);
int64_t keel_vthread_join_cleanup(int64_t manager, int64_t deadline_ns) {
    (void)manager;
    (void)deadline_ns;
    return -1;
}

SEED_WEAK int64_t keel_vthread_destroy_checked(int64_t manager);
int64_t keel_vthread_destroy_checked(int64_t manager) {
    (void)manager;
    return -1;
}

SEED_WEAK int64_t keel_vthread_offload_cpu(int64_t manager,
    int64_t (*entry)(int64_t), int64_t arg);
int64_t keel_vthread_offload_cpu(int64_t manager, int64_t (*entry)(int64_t),
    int64_t arg) {
    (void)manager;
    (void)entry;
    (void)arg;
    return -1;
}

/* The bootstrap compiler has no scheduler. Reject admission without
 * consuming the caller's frame or invoking its initializer. */
#ifndef _WIN32
SEED_WEAK
#endif
int32_t keel_vthread_spawn_stackless_frame(int64_t manager, keel_sl_init_fn_t init_fn,
    void* arg, void* out) {
    (void)manager;
    (void)init_fn;
    (void)arg;
    (void)out;
    return KEEL_SPAWN_SHUTTING_DOWN;
}

#ifndef _WIN32
SEED_WEAK
#endif
int32_t keel_vscope_spawn_stackless(int64_t scope, keel_sl_init_fn_t init_fn,
    void* arg, void* out) {
    (void)scope;
    (void)init_fn;
    (void)arg;
    (void)out;
    return KEEL_SPAWN_SHUTTING_DOWN;
}

SEED_WEAK int64_t keel_vthread_scope_spawn_dispatch(int64_t scope, int64_t entry,
    int64_t arg);
int64_t keel_vthread_scope_spawn_dispatch(int64_t scope, int64_t entry,
    int64_t arg) {
    (void)scope;
    (void)entry;
    (void)arg;
    return -1;
}

SEED_WEAK void keel_vthread_scope_cancel(int64_t scope);
void keel_vthread_scope_cancel(int64_t scope) {
    (void)scope;
}

SEED_WEAK bool keel_vthread_scope_poll(int64_t scope);
bool keel_vthread_scope_poll(int64_t scope) {
    (void)scope;
    return false;
}

SEED_WEAK int64_t keel_vthread_spawn_native(int64_t manager,
    void (*run)(int64_t), int64_t arg);
int64_t keel_vthread_spawn_native(int64_t manager, void (*run)(int64_t),
    int64_t arg) {
    (void)manager;
    (void)run;
    (void)arg;
    return -1;
}

SEED_WEAK int64_t keel_vthread_spawn_prepare_notified(int64_t manager,
    int64_t size, int64_t alignment, void (*done)(int64_t), int64_t ctx);
int64_t keel_vthread_spawn_prepare_notified(int64_t manager, int64_t size,
    int64_t alignment, void (*done)(int64_t), int64_t ctx) {
    (void)manager;
    (void)size;
    (void)alignment;
    (void)done;
    (void)ctx;
    return -1;
}

/* Streaming filesystem stubs for KOVA_BOOTSTRAP_WITHOUT_RT_CORE=1 links before
 * libkova_rt_core exists. Real implementations live in runtime/fs/c_abi_exports.kova. */
SEED_WEAK int64_t keel_fs_stream_open(int64_t fs, const char* path,
    int64_t path_len, int64_t mode);
int64_t keel_fs_stream_open(int64_t fs, const char* path,
    int64_t path_len, int64_t mode) {
    (void)fs;
    (void)path;
    (void)path_len;
    (void)mode;
    return -1;
}

SEED_WEAK void keel_fs_stream_drop(int64_t file);
void keel_fs_stream_drop(int64_t file) {
    (void)file;
}

SEED_WEAK int64_t keel_fs_stream_metadata(int64_t file);
int64_t keel_fs_stream_metadata(int64_t file) {
    (void)file;
    return -1;
}

SEED_WEAK int64_t keel_fs_stream_readdir(int64_t file, int64_t limit);
int64_t keel_fs_stream_readdir(int64_t file, int64_t limit) {
    (void)file;
    (void)limit;
    return -1;
}

SEED_WEAK int64_t keel_fs_stream_dir_count(int64_t snapshot);
int64_t keel_fs_stream_dir_count(int64_t snapshot) {
    (void)snapshot;
    return 0;
}

SEED_WEAK const char* keel_fs_stream_dir_name(int64_t snapshot, int64_t index);
const char* keel_fs_stream_dir_name(int64_t snapshot, int64_t index) {
    (void)snapshot;
    (void)index;
    return "";
}

SEED_WEAK int64_t keel_fs_stream_dir_kind(int64_t snapshot, int64_t index);
int64_t keel_fs_stream_dir_kind(int64_t snapshot, int64_t index) {
    (void)snapshot;
    (void)index;
    return 0;
}

SEED_WEAK void keel_fs_stream_dir_destroy(int64_t snapshot);
void keel_fs_stream_dir_destroy(int64_t snapshot) {
    (void)snapshot;
}

SEED_WEAK int64_t keel_fs_stream_read(int64_t file, int64_t offset,
    int64_t len, int64_t bytes);
int64_t keel_fs_stream_read(int64_t file, int64_t offset,
    int64_t len, int64_t bytes) {
    (void)file;
    (void)offset;
    (void)len;
    (void)bytes;
    return -1;
}

SEED_WEAK int64_t keel_fs_stream_write(int64_t file, int64_t offset,
    int64_t bytes);
int64_t keel_fs_stream_write(int64_t file, int64_t offset, int64_t bytes) {
    (void)file;
    (void)offset;
    (void)bytes;
    return -1;
}

SEED_WEAK int64_t keel_fs_stream_sync(int64_t file, bool data_only);
int64_t keel_fs_stream_sync(int64_t file, bool data_only) {
    (void)file;
    (void)data_only;
    return -1;
}

SEED_WEAK int64_t keel_fs_stream_close(int64_t file);
int64_t keel_fs_stream_close(int64_t file) {
    (void)file;
    return -1;
}

SEED_WEAK int64_t keel_fs_stream_write_cleanup(int64_t file, int64_t bytes);
int64_t keel_fs_stream_write_cleanup(int64_t file, int64_t bytes) {
    (void)file;
    (void)bytes;
    return -1;
}

SEED_WEAK keel_coro_frame_hdr_t* keel_sl_signal_wait_current_init(
    keel_task_ctx_t* ctx, int64_t watcher, int64_t deadline_ns, int64_t* out);
keel_coro_frame_hdr_t* keel_sl_signal_wait_current_init(
    keel_task_ctx_t* ctx, int64_t watcher, int64_t deadline_ns, int64_t* out) {
    (void)ctx;
    (void)watcher;
    (void)deadline_ns;
    if (out) { *out = -1; }
    return NULL;
}

SEED_WEAK bool kova_vscope_close(uintptr_t scope);
bool kova_vscope_close(uintptr_t scope) {
    (void)scope;
    return false;
}

SEED_WEAK bool kova_vthread_can_wait_bounded(int64_t handle);
bool kova_vthread_can_wait_bounded(int64_t handle) {
    (void)handle;
    return false;
}

SEED_WEAK void keel_arena_set_label(uintptr_t arena, const char* label);
void keel_arena_set_label(uintptr_t arena, const char* label) {
    (void)arena;
    (void)label;
}

SEED_WEAK bool kova_mem_arena_census(const void* mgr, void* out_report,
    void* out_sites, size_t sites_cap);
bool kova_mem_arena_census(const void* mgr, void* out_report,
    void* out_sites, size_t sites_cap) {
    (void)mgr;
    (void)out_report;
    (void)out_sites;
    (void)sites_cap;
    return false;
}

SEED_WEAK uint32_t kova_replay_wake_decision_v1(uint32_t state);
uint32_t kova_replay_wake_decision_v1(uint32_t state) { return state; }

SEED_WEAK bool kova_sched_deque_admit(void* deque, uintptr_t task, uint64_t queue);
bool kova_sched_deque_admit(void* deque, uintptr_t task, uint64_t queue) {
    (void)deque; (void)task; (void)queue;
    return false;
}

SEED_WEAK uint64_t kova_timer_next_absolute(void* q);
uint64_t kova_timer_next_absolute(void* q) { (void)q; return 0; }

SEED_WEAK int32_t kova_sl_local_step(void* handle);
int32_t kova_sl_local_step(void* handle) { (void)handle; return 0; }

SEED_WEAK int32_t kova_reactor_sleep_timed(void* reactor, uint64_t ns, void* cancel,
    void* cb, void* ctx, void** out_timer, uint64_t* out_raw);
int32_t kova_reactor_sleep_timed(void* reactor, uint64_t ns, void* cancel,
    void* cb, void* ctx, void** out_timer, uint64_t* out_raw) {
    (void)reactor; (void)ns; (void)cancel; (void)cb; (void)ctx;
    if (out_timer) *out_timer = NULL;
    if (out_raw) *out_raw = 0;
    return -1;
}

SEED_WEAK bool keel_mpmc_chan_try_send_status(keel_mpmc_chan_t* ch, int64_t value,
    keel_wait_status_t* status_out);
bool keel_mpmc_chan_try_send_status(keel_mpmc_chan_t* ch, int64_t value,
    keel_wait_status_t* status_out) {
    (void)ch; (void)value;
    if (status_out) *status_out = (keel_wait_status_t)0;
    return false;
}

SEED_WEAK bool keel_mpmc_chan_try_recv_status(keel_mpmc_chan_t* ch, int64_t* out,
    keel_wait_status_t* status_out);
bool keel_mpmc_chan_try_recv_status(keel_mpmc_chan_t* ch, int64_t* out,
    keel_wait_status_t* status_out) {
    (void)ch; (void)out;
    if (status_out) *status_out = (keel_wait_status_t)0;
    return false;
}

SEED_WEAK bool keel_mpmc_chan_wait_op_arm_recv(keel_mpmc_chan_t* ch, keel_wait_op_t* op,
    keel_carrier_wait_node_t* node, int64_t* out_val, keel_wait_status_t* out_status);
bool keel_mpmc_chan_wait_op_arm_recv(keel_mpmc_chan_t* ch, keel_wait_op_t* op,
    keel_carrier_wait_node_t* node, int64_t* out_val, keel_wait_status_t* out_status) {
    (void)ch; (void)op; (void)node; (void)out_val;
    if (out_status) *out_status = (keel_wait_status_t)0;
    return false;
}

SEED_WEAK bool keel_mpmc_chan_wait_op_arm_send(keel_mpmc_chan_t* ch, int64_t value,
    keel_wait_op_t* op, keel_carrier_wait_node_t* node, keel_wait_status_t* out_status);
bool keel_mpmc_chan_wait_op_arm_send(keel_mpmc_chan_t* ch, int64_t value,
    keel_wait_op_t* op, keel_carrier_wait_node_t* node, keel_wait_status_t* out_status) {
    (void)ch; (void)value; (void)op; (void)node;
    if (out_status) *out_status = (keel_wait_status_t)0;
    return false;
}

SEED_WEAK uint64_t kova_vthread_next_deadline(int64_t manager);
uint64_t kova_vthread_next_deadline(int64_t manager) { (void)manager; return 0; }

SEED_WEAK int64_t kova_vthread_cleanup_until(int64_t manager, uint64_t end);
int64_t kova_vthread_cleanup_until(int64_t manager, uint64_t end) {
    (void)manager; (void)end;
    return 0;
}

SEED_WEAK void* kova_vthread_local_stackless(int64_t manager);
void* kova_vthread_local_stackless(int64_t manager) { (void)manager; return NULL; }

SEED_WEAK bool keel_comutex_try_lock(keel_comutex_t* mutex);
bool keel_comutex_try_lock(keel_comutex_t* mutex) { (void)mutex; return false; }

SEED_WEAK keel_wait_status_t keel_comutex_lock(keel_comutex_t* mutex,
    keel_cancel_state_t* cancel, int64_t deadline_ns);
keel_wait_status_t keel_comutex_lock(keel_comutex_t* mutex,
    keel_cancel_state_t* cancel, int64_t deadline_ns) {
    (void)mutex; (void)cancel; (void)deadline_ns;
    return (keel_wait_status_t)0;
}

SEED_WEAK void keel_completion_signal(keel_completion_t* c);
void keel_completion_signal(keel_completion_t* c) { (void)c; }

SEED_WEAK int64_t keel_sync_chan_create_with_permits(int64_t capacity);
int64_t keel_sync_chan_create_with_permits(int64_t capacity) { (void)capacity; return 0; }

SEED_WEAK int64_t keel_sync_chan_reserve(int64_t channel, int64_t deadline_ns,
    int64_t size, int64_t alignment, int64_t out);
int64_t keel_sync_chan_reserve(int64_t channel, int64_t deadline_ns,
    int64_t size, int64_t alignment, int64_t out) {
    (void)channel; (void)deadline_ns; (void)size; (void)alignment; (void)out;
    return 0;
}

SEED_WEAK int64_t keel_sync_permit_storage(int64_t handle);
int64_t keel_sync_permit_storage(int64_t handle) { (void)handle; return 0; }

SEED_WEAK void keel_sync_permit_send(int64_t handle);
void keel_sync_permit_send(int64_t handle) { (void)handle; }

SEED_WEAK void keel_sync_permit_abort(int64_t handle);
void keel_sync_permit_abort(int64_t handle) { (void)handle; }

SEED_WEAK void keel_sync_resource_publish(uintptr_t source, uintptr_t owner, uintptr_t waiters);
void keel_sync_resource_publish(uintptr_t source, uintptr_t owner, uintptr_t waiters) {
    (void)source; (void)owner; (void)waiters;
}

SEED_WEAK int32_t keel_sync_wait_resource(uintptr_t owner, uintptr_t predicate,
    uintptr_t first, uintptr_t second, uintptr_t third,
    void* cancel, int64_t deadline, bool fast, bool lock_wait, bool pin_data);
int32_t keel_sync_wait_resource(uintptr_t owner, uintptr_t predicate,
    uintptr_t first, uintptr_t second, uintptr_t third,
    void* cancel, int64_t deadline, bool fast, bool lock_wait, bool pin_data) {
    (void)owner; (void)predicate; (void)first; (void)second; (void)third;
    (void)cancel; (void)deadline; (void)fast; (void)lock_wait; (void)pin_data;
    return 0;
}

SEED_WEAK bool keel_vthread_is_closing(int64_t manager);
bool keel_vthread_is_closing(int64_t manager) { (void)manager; return false; }

SEED_WEAK int64_t kova_vthread_isolated_with_options(int64_t workers, int64_t max_tasks,
    uintptr_t options);
int64_t kova_vthread_isolated_with_options(int64_t workers, int64_t max_tasks,
    uintptr_t options) {
    (void)workers; (void)max_tasks; (void)options;
    return 0;
}

SEED_WEAK int32_t kova_sl_permit_reserve(int64_t handle, bool scoped, void* init, int64_t job);
int32_t kova_sl_permit_reserve(int64_t handle, bool scoped, void* init, int64_t job) {
    (void)handle; (void)scoped; (void)init; (void)job;
    return 0;
}

SEED_WEAK void kova_sl_permit_resolve(int64_t job, bool commit);
void kova_sl_permit_resolve(int64_t job, bool commit) { (void)job; (void)commit; }

SEED_WEAK int64_t kova_sl_scope_active(int64_t scope);
int64_t kova_sl_scope_active(int64_t scope) { (void)scope; return 0; }
