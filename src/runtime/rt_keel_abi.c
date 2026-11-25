#include "keel/runtime/rt_keel_abi.h"
#include "keel/runtime/rt_fs.h"
#include "keel/runtime/rt_internal.h"

#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>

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

/* Keep the application dispatcher optional in this archive member. Native
 * clients may use the scalar ABI without defining a Keel entry point. */
#if defined(_MSC_VER)
extern void keel_fn_keel_vthread_entry(int64_t entry, int64_t arg);
void keel_missing_vthread_entry(int64_t entry, int64_t arg) {
    (void)entry;
    (void)arg;
}
#pragma comment(linker, "/alternatename:keel_fn_keel_vthread_entry=keel_missing_vthread_entry")
#elif defined(__APPLE__)
extern void keel_fn_keel_vthread_entry(int64_t entry, int64_t arg) __attribute__((weak_import));
#else
extern void keel_fn_keel_vthread_entry(int64_t entry, int64_t arg) __attribute__((weak));
#endif

typedef struct {
    void (*dispatch)(int64_t entry, int64_t arg);
    int64_t entry;
    int64_t arg;
} scope_dispatch_t;

static int run_scoped_entry(keel_cancel_state_t* cancel, void* context, int64_t* result) {
    (void)result;
    scope_dispatch_t call = *(scope_dispatch_t*)context;
    free(context);
    if (keel_cancel_is_canceled(cancel) ||
        (cancel->deadline_ns > 0 && keel_monotonic_now_ns() >= (uint64_t)cancel->deadline_ns)) {
        return -1;
    }
    call.dispatch(call.entry, call.arg);
    return 0;
}

int64_t keel_vthread_scope_create(int64_t handle, int64_t deadline_ns) {
    vthread_manager_t* manager = (vthread_manager_t*)(intptr_t)handle;
    if (!manager || deadline_ns < 0) return 0;
    keel_vscope_t* scope = manager->isolated
        ? keel_vscope_create_ws(manager->sched.ws, NULL, deadline_ns)
        : keel_vscope_create_local(manager->sched.local, NULL, deadline_ns);
    return (int64_t)(intptr_t)scope;
}

int64_t keel_vthread_scope_spawn_dispatch(int64_t scope, int64_t entry, int64_t arg) {
    if (!scope) return KEEL_SPAWN_SHUTTING_DOWN;
    void (*dispatch)(int64_t, int64_t) = keel_fn_keel_vthread_entry;
#if defined(_MSC_VER)
    if (dispatch == keel_missing_vthread_entry) return KEEL_SPAWN_SHUTTING_DOWN;
#else
    if (!dispatch) return KEEL_SPAWN_SHUTTING_DOWN;
#endif
    scope_dispatch_t* call = malloc(sizeof(*call));
    if (!call) return KEEL_SPAWN_OVERLOADED;
    *call = (scope_dispatch_t){.dispatch = dispatch, .entry = entry, .arg = arg};
    keel_spawn_err_t status = keel_vscope_spawn((keel_vscope_t*)(intptr_t)scope, run_scoped_entry, call);
    if (status != KEEL_SPAWN_OK) free(call);
    return status;
}

void keel_vthread_scope_cancel(int64_t scope) {
    if (scope) keel_vscope_cancel((keel_vscope_t*)(intptr_t)scope);
}

int64_t keel_vthread_scope_join(int64_t scope) {
    return scope ? keel_vscope_join((keel_vscope_t*)(intptr_t)scope) : -1;
}

void keel_vthread_scope_destroy(int64_t scope) {
    keel_vscope_destroy((keel_vscope_t*)(intptr_t)scope);
}

typedef struct sync_share {
    struct sync_share* next;
    int64_t handle;
    int64_t kind;
    int64_t token;
} sync_share_t;

static atomic_flag sync_shares_gate = ATOMIC_FLAG_INIT;
static sync_share_t* sync_shares;
static int64_t sync_share_sequence;

static void lock_sync_shares(void) {
    while (atomic_flag_test_and_set_explicit(&sync_shares_gate, memory_order_acquire)) {}
}

static void unlock_sync_shares(void) {
    atomic_flag_clear_explicit(&sync_shares_gate, memory_order_release);
}

int64_t keel_sync_export_handle(int64_t handle, int64_t kind) {
    if (!handle) return 0;
    sync_share_t* new_share = malloc(sizeof(*new_share));
    lock_sync_shares();
    for (sync_share_t* share = sync_shares; share; share = share->next) {
        if (share->handle == handle && share->kind == kind) {
            int64_t token = share->token;
            unlock_sync_shares();
            free(new_share);
            return token;
        }
    }
    if (!new_share || sync_share_sequence == INT64_MAX) {
        unlock_sync_shares();
        free(new_share);
        return 0;
    }
    int64_t token = ++sync_share_sequence;
    *new_share = (sync_share_t){.next = sync_shares, .handle = handle, .kind = kind, .token = token};
    sync_shares = new_share;
    unlock_sync_shares();
    return token;
}

int64_t keel_sync_import_handle(int64_t token, int64_t kind) {
    lock_sync_shares();
    int64_t handle = 0;
    for (sync_share_t* share = sync_shares; share; share = share->next) {
        if (share->token == token && share->kind == kind) {
            handle = share->handle;
            break;
        }
    }
    unlock_sync_shares();
    return handle;
}

static void unshare_sync_handle(int64_t handle, int64_t kind) {
    lock_sync_shares();
    sync_share_t** link = &sync_shares;
    while (*link && ((*link)->handle != handle || (*link)->kind != kind)) {
        link = &(*link)->next;
    }
    sync_share_t* share = *link;
    if (share) *link = share->next;
    unlock_sync_shares();
    free(share);
}

int64_t keel_sync_chan_send(int64_t channel, int64_t value) {
    if (!channel) return KEEL_SYNC_WAIT_INIT_FAILED;
    return keel_mpmc_chan_send_wait((keel_mpmc_chan_t*)(intptr_t)channel, value, keel_cancel_current(), 0);
}

int64_t keel_sync_chan_recv(int64_t channel, int64_t slot) {
    if (!channel || !slot) return KEEL_SYNC_WAIT_INIT_FAILED;
    return keel_mpmc_chan_recv_wait((keel_mpmc_chan_t*)(intptr_t)channel, (int64_t*)(intptr_t)slot,
                                   keel_cancel_current(), 0);
}

void keel_sync_chan_destroy(int64_t channel) {
    unshare_sync_handle(channel, KEEL_SYNC_SHARE_CHANNEL);
    keel_vthread_chan_destroy(channel);
}

int64_t keel_sync_mutex_create(void) {
    keel_comutex_t* mutex = malloc(sizeof(*mutex));
    if (mutex) keel_comutex_init(mutex);
    return (int64_t)(intptr_t)mutex;
}

int64_t keel_sync_mutex_lock(int64_t mutex) {
    if (!mutex) return KEEL_SYNC_WAIT_INIT_FAILED;
    return keel_comutex_lock((keel_comutex_t*)(intptr_t)mutex, NULL, 0);
}

void keel_sync_mutex_unlock(int64_t mutex) {
    if (mutex) keel_comutex_unlock((keel_comutex_t*)(intptr_t)mutex);
}

void keel_sync_mutex_destroy(int64_t mutex) {
    unshare_sync_handle(mutex, KEEL_SYNC_SHARE_MUTEX);
    free((void*)(intptr_t)mutex);
}

int64_t keel_sync_sem_create(int64_t permits) {
    if (permits < 0) return 0;
    keel_semaphore_t* semaphore = malloc(sizeof(*semaphore));
    if (semaphore) keel_semaphore_init(semaphore, permits);
    return (int64_t)(intptr_t)semaphore;
}

int64_t keel_sync_sem_acquire(int64_t semaphore) {
    if (!semaphore) return KEEL_SYNC_WAIT_INIT_FAILED;
    return keel_semaphore_acquire_wait((keel_semaphore_t*)(intptr_t)semaphore, NULL, 0);
}

void keel_sync_sem_release(int64_t semaphore) {
    if (semaphore) keel_semaphore_release((keel_semaphore_t*)(intptr_t)semaphore);
}

void keel_sync_sem_destroy(int64_t semaphore) {
    unshare_sync_handle(semaphore, KEEL_SYNC_SHARE_SEMAPHORE);
    free((void*)(intptr_t)semaphore);
}

int64_t keel_sync_completion_create(void) {
    keel_completion_t* completion = malloc(sizeof(*completion));
    if (completion) keel_completion_init(completion);
    return (int64_t)(intptr_t)completion;
}

void keel_sync_completion_complete(int64_t completion) {
    if (completion) keel_completion_complete((keel_completion_t*)(intptr_t)completion);
}

int64_t keel_sync_completion_wait(int64_t completion) {
    if (!completion) return KEEL_SYNC_WAIT_INIT_FAILED;
    return keel_completion_wait((keel_completion_t*)(intptr_t)completion, keel_cancel_current(), 0);
}

void keel_sync_completion_destroy(int64_t completion) {
    unshare_sync_handle(completion, KEEL_SYNC_SHARE_COMPLETION);
    free((void*)(intptr_t)completion);
}

int64_t keel_io_reactor_create(void) {
    return (int64_t)(intptr_t)keel_reactor_create();
}

int64_t keel_io_reactor_sleep_ns(int64_t reactor, int64_t ns) {
    if (ns < 0) return KEEL_IO_OTHER;
    return keel_reactor_sleep_ns((keel_reactor_t*)(intptr_t)reactor, (uint64_t)ns, keel_cancel_current());
}

void keel_io_reactor_destroy(int64_t reactor) {
    keel_reactor_destroy((keel_reactor_t*)(intptr_t)reactor);
}

int64_t keel_io_offload_create(int64_t workers, int64_t capacity) {
    if (!fits_size(workers) || !fits_size(capacity)) return 0;
    return (int64_t)(intptr_t)keel_offload_pool_create((size_t)workers, (size_t)capacity);
}

void keel_io_offload_destroy(int64_t pool) {
    keel_offload_pool_destroy((keel_offload_pool_t*)(intptr_t)pool);
}

static KEEL_THREAD_LOCAL keel_io_err_t fs_os_error;

static keel_path_view_t cstr_path(const char* path) {
    return (keel_path_view_t){.ptr = path, .len = path ? strlen(path) : 0};
}

int64_t keel_fs_os_open(const char* root) {
    keel_osfs_t* fs = malloc(sizeof(*fs));
    if (!fs) {
        fs_os_error = KEEL_IO_OTHER;
        return 0;
    }
    fs_os_error = keel_osfs_init(fs, root);
    if (fs_os_error != KEEL_IO_OK) {
        free(fs);
        return 0;
    }
    return (int64_t)(intptr_t)fs;
}

int64_t keel_fs_os_mkdir_all(int64_t fs, const char* path) {
    return keel_osfs_mkdir_all((keel_osfs_t*)(intptr_t)fs, cstr_path(path));
}

const char* keel_fs_os_temp_dir(int64_t fs) {
    const size_t capacity = 64;
    char* name = malloc(capacity);
    if (!name) {
        fs_os_error = KEEL_IO_OTHER;
        return "";
    }
    fs_os_error = keel_osfs_temp_dir((keel_osfs_t*)(intptr_t)fs, name, capacity);
    if (fs_os_error == KEEL_IO_OK) return name;
    free(name);
    return "";
}

int64_t keel_fs_os_write_atomic(int64_t fs, const char* path, const char* content) {
    if (!fs) return KEEL_IO_CLOSED;
    if (!content) return KEEL_IO_OTHER;
    keel_fs_t view = keel_osfs_as_fs((keel_osfs_t*)(intptr_t)fs);
    return view.write_atomic(view.ctx, view.read_only, cstr_path(path),
                             (const uint8_t*)content, strlen(content));
}

const char* keel_fs_os_read_string(int64_t fs, const char* path, int64_t max_bytes) {
    if (!fs) {
        fs_os_error = KEEL_IO_CLOSED;
        return "";
    }
    if (!fits_size(max_bytes) || (uint64_t)max_bytes == SIZE_MAX) {
        fs_os_error = KEEL_IO_LIMIT_EXCEEDED;
        return "";
    }
    keel_fs_t view = keel_osfs_as_fs((keel_osfs_t*)(intptr_t)fs);
    keel_path_view_t name = cstr_path(path);
    size_t limit = (size_t)max_bytes;
    size_t capacity;
    fs_os_error = view.read_bounded(view.ctx, name, NULL, limit, &capacity);
    if (fs_os_error != KEEL_IO_OK) return "";

    /* A file can grow after the size probe. Retry within the caller's bound,
     * keeping each actual read on a single open file. */
    for (;;) {
        char* data = malloc(capacity + 1);
        if (!data) {
            fs_os_error = KEEL_IO_OTHER;
            return "";
        }
        size_t length;
        fs_os_error = view.read_bounded(view.ctx, name, (uint8_t*)data, capacity, &length);
        if (fs_os_error == KEEL_IO_OK) {
            /* Keel's native String representation ends at its first NUL. */
            if (memchr(data, '\0', length)) fs_os_error = KEEL_IO_OTHER;
            else if (length) {
                data[length] = '\0';
                return data;
            }
        }
        free(data);
        if (fs_os_error != KEEL_IO_LIMIT_EXCEEDED || capacity == limit) return "";
        size_t growth = capacity ? capacity : 1;
        capacity += growth < limit - capacity ? growth : limit - capacity;
    }
}

int64_t keel_fs_os_remove(int64_t fs, const char* path) {
    return keel_osfs_remove((keel_osfs_t*)(intptr_t)fs, cstr_path(path));
}

void keel_fs_os_destroy(int64_t fs) {
    keel_osfs_t* root = (keel_osfs_t*)(intptr_t)fs;
    if (!root) return;
    keel_osfs_destroy(root);
    free(root);
}

int64_t keel_fs_os_last_err(void) {
    return fs_os_error;
}
