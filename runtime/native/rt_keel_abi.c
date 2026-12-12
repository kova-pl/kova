#include "keel/runtime/rt_keel_abi.h"
#include "keel/runtime/rt_host_os.h"
#include "keel/runtime/rt_collections.h"
#include "keel/runtime/rt_fs.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_io.h"
#include "keel/runtime/rt_mem.h"

#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#if defined(_WIN32)
#include <direct.h>
#else
#include <unistd.h>
#endif

extern int64_t keel_argc(void);
extern const char* keel_argv(int64_t idx);

typedef struct {
    bool isolated;
    size_t workers;
    size_t max_tasks;
    _Atomic bool shutting_down;
    union {
        keel_ws_sched_t* ws;
        keel_local_sched_t* local;
    } sched;
    _Atomic(keel_sl_sched_t*) stackless;
    keel_os_mutex_t cpu_gate;
    keel_offload_pool_t* cpu;
} vthread_manager_t;

static atomic_flag stackless_gate = ATOMIC_FLAG_INIT;

static void lock_stackless(void) {
    while (atomic_flag_test_and_set_explicit(&stackless_gate, memory_order_acquire)) {}
}

static void unlock_stackless(void) {
    atomic_flag_clear_explicit(&stackless_gate, memory_order_release);
}

static keel_sl_sched_t* manager_stackless(vthread_manager_t* manager) {
    if (!manager) return NULL;
    if (atomic_load_explicit(&manager->shutting_down, memory_order_acquire)) return NULL;
    keel_sl_sched_t* sched = atomic_load_explicit(&manager->stackless, memory_order_acquire);
    if (sched) return sched;
    lock_stackless();
    sched = atomic_load_explicit(&manager->stackless, memory_order_relaxed);
    if (!sched && !atomic_load_explicit(&manager->shutting_down, memory_order_relaxed)) {
        sched = manager->isolated
                    ? keel_sl_sched_create(manager->workers, manager->max_tasks)
                    : keel_sl_sched_create_local(manager->max_tasks);
        if (sched) {
            atomic_store_explicit(&manager->stackless, sched, memory_order_release);
        }
    }
    unlock_stackless();
    return sched;
}

static int64_t manager_ws_wait_idle(vthread_manager_t* manager, int64_t deadline_ns) {
    if (manager->isolated) {
        return keel_ws_sched_wait_idle(manager->sched.ws, (uint64_t)deadline_ns);
    }
    return keel_local_sched_wait_idle(manager->sched.local, (uint64_t)deadline_ns);
}

static bool manager_has_active(vthread_manager_t* manager, keel_sl_sched_t* stackless) {
    keel_task_stats_t stats = manager->isolated ? keel_ws_sched_stats(manager->sched.ws)
                                                : keel_local_sched_stats(manager->sched.local);
    if (stats.active_tasks != 0) return true;
    return stackless && keel_sl_sched_stats(stackless).active != 0;
}

static bool manager_drained(vthread_manager_t* manager, keel_sl_sched_t* stackless,
                            int64_t slice_deadline) {
    int64_t ws_idle = manager_ws_wait_idle(manager, slice_deadline);
    int64_t sl_idle = stackless ? keel_sl_sched_wait_idle(stackless, slice_deadline) : 1;
    if (!ws_idle || !sl_idle) return false;
    // A task may have spawned onto the other scheduler while that side was
    // draining. The non-driving counter check gives one simultaneous snapshot.
    return !manager_has_active(manager, stackless);
}

static bool fits_size(int64_t value) {
    return value >= 0 && (uint64_t)value <= SIZE_MAX;
}

int64_t keel_os_args_count(void) { return keel_argc(); }

const char* keel_os_arg(int64_t index) { return keel_argv(index); }

const char* keel_os_cwd(void) {
#if defined(_WIN32)
    char* cwd = _getcwd(NULL, 0);
#else
    char* cwd = getcwd(NULL, 0);
#endif
    if (!cwd) return "";
    size_t len = strlen(cwd);
    char* out = keel_rt_alloc_cstr(len);
    if (out) memcpy(out, cwd, len + 1);
    free(cwd);
    return out ? out : "";
}

int64_t keel_os_pid(void) {
#if defined(_WIN32)
    return (int64_t)GetCurrentProcessId();
#else
    return (int64_t)getpid();
#endif
}

void keel_os_exit(int64_t code) {
    keel_rt_domain_shutdown();
    exit((int)code);
}

int64_t keel_wall_now_ns(void) {
#if defined(_WIN32)
    FILETIME file_time;
    GetSystemTimeAsFileTime(&file_time);
    uint64_t ticks = ((uint64_t)file_time.dwHighDateTime << 32) | file_time.dwLowDateTime;
    const uint64_t unix_epoch_100ns = UINT64_C(116444736000000000);
    if (ticks < unix_epoch_100ns) return 0;
    uint64_t ns = (ticks - unix_epoch_100ns) * UINT64_C(100);
    return ns > (uint64_t)INT64_MAX ? INT64_MAX : (int64_t)ns;
#else
    struct timespec ts;
    if (clock_gettime(CLOCK_REALTIME, &ts) != 0) return 0;
    if (ts.tv_sec < 0 || ts.tv_sec > (time_t)(INT64_MAX / 1000000000)) return INT64_MAX;
    return (int64_t)ts.tv_sec * INT64_C(1000000000) + (int64_t)ts.tv_nsec;
#endif
}

int64_t keel_vthread_isolated_create(int64_t workers, int64_t max_tasks) {
    if (!fits_size(workers) || !fits_size(max_tasks)) return 0;
    vthread_manager_t* manager = malloc(sizeof(*manager));
    if (!manager) return 0;
    if (!keel_os_mutex_init(&manager->cpu_gate)) {
        free(manager);
        return 0;
    }
    manager->cpu = NULL;
    manager->isolated = true;
    manager->workers = (size_t)workers;
    manager->max_tasks = (size_t)max_tasks;
    atomic_init(&manager->shutting_down, false);
    atomic_init(&manager->stackless, NULL);
    manager->sched.ws = keel_ws_sched_create((size_t)workers, (size_t)max_tasks);
    if (!manager->sched.ws) {
        keel_os_mutex_destroy(&manager->cpu_gate);
        free(manager);
        return 0;
    }
    return (int64_t)(intptr_t)manager;
}

int64_t keel_vthread_local_create(int64_t max_tasks) {
    if (!fits_size(max_tasks)) return 0;
    vthread_manager_t* manager = malloc(sizeof(*manager));
    if (!manager) return 0;
    if (!keel_os_mutex_init(&manager->cpu_gate)) {
        free(manager);
        return 0;
    }
    manager->cpu = NULL;
    manager->isolated = false;
    manager->workers = 0;
    manager->max_tasks = (size_t)max_tasks;
    atomic_init(&manager->shutting_down, false);
    atomic_init(&manager->stackless, NULL);
    manager->sched.local = keel_local_sched_create((size_t)max_tasks);
    if (!manager->sched.local) {
        keel_os_mutex_destroy(&manager->cpu_gate);
        free(manager);
        return 0;
    }
    return (int64_t)(intptr_t)manager;
}

void keel_vthread_destroy(int64_t handle) {
    vthread_manager_t* manager = (vthread_manager_t*)(intptr_t)handle;
    if (!manager) return;
    atomic_store_explicit(&manager->shutting_down, true, memory_order_release);
    keel_sl_sched_t* stackless =
        atomic_exchange_explicit(&manager->stackless, NULL, memory_order_acq_rel);
    if (stackless) {
        for (;;) {
            int64_t now = (int64_t)(keel_monotonic_now_ns() & (uint64_t)INT64_MAX);
            int64_t slice = now + INT64_C(1000000);
            if (manager_drained(manager, stackless, slice)) break;
        }
        keel_sl_sched_destroy(stackless);
    } else {
        (void)manager_ws_wait_idle(manager, 0);
    }
    if (manager->isolated) keel_ws_sched_destroy(manager->sched.ws);
    else keel_local_sched_destroy(manager->sched.local);
    keel_offload_pool_destroy(manager->cpu);
    keel_os_mutex_destroy(&manager->cpu_gate);
    free(manager);
}

typedef struct {
    keel_cpu_entry_fn_t entry;
    int64_t arg;
    keel_domain_t* domain;
    void* arena;
    keel_attenuation_cap_t cap;
} cpu_call_t;

static int64_t run_cpu_call(void* arg) {
    const cpu_call_t* call = arg;
    keel_context_frame_t** slot = keel_current_frame_slot();
    keel_context_frame_t* previous = *slot;
    keel_context_frame_t frame = {.domain = call->domain};
    *slot = &frame;
    keel_mem_push(call->arena);
    keel_cap_scope_t cap;
    keel_cap_scope_push(&cap, call->cap);
    const int64_t result = call->entry(call->arg);
    keel_cap_scope_pop(&cap);
    keel_mem_pop();
    *slot = previous;
    return result;
}

int64_t keel_vthread_offload_cpu(int64_t handle, keel_cpu_entry_fn_t entry, int64_t arg) {
    vthread_manager_t* manager = (vthread_manager_t*)(intptr_t)handle;
    if (!manager || !entry || keel_task_is_canceled() ||
        keel_cancel_is_canceled(keel_task_ambient_cancel()) ||
        atomic_load_explicit(&manager->shutting_down, memory_order_acquire)) {
        return KEEL_SPAWN_SHUTTING_DOWN;
    }

    keel_os_mutex_lock(&manager->cpu_gate);
    if (!manager->cpu) {
        size_t workers = manager->isolated ? keel_ws_sched_num_workers(manager->sched.ws) : 2;
        manager->cpu = keel_offload_pool_create(workers, manager->max_tasks ? manager->max_tasks : 64);
    }
    keel_offload_pool_t* cpu = manager->cpu;
    keel_os_mutex_unlock(&manager->cpu_gate);
    if (!cpu) return KEEL_SPAWN_OVERLOADED;

    /* The caller lends its arena and job storage until the callback finishes.
     * Managed values returned by the callback then live in the caller's arena. */
    cpu_call_t call = {
        .entry = entry, .arg = arg, .domain = keel_current_frame()->domain,
        .arena = keel_mem_current(), .cap = keel_cap_snapshot(),
    };
    keel_io_err_t status = keel_offload_pool_run(cpu, run_cpu_call, &call, NULL, NULL);
    if (status == KEEL_IO_OK) return KEEL_SPAWN_OK;
    if (status == KEEL_IO_WOULD_BLOCK) return KEEL_SPAWN_OVERLOADED;
    if (status == KEEL_IO_CLOSED) return KEEL_SPAWN_SHUTTING_DOWN;
    return -1;
}

int64_t keel_vthread_spawn_native(int64_t handle, keel_coro_fn_t fn, void* arg) {
    vthread_manager_t* manager = (vthread_manager_t*)(intptr_t)handle;
    if (!manager || !fn) return KEEL_SPAWN_SHUTTING_DOWN;
    if (atomic_load_explicit(&manager->shutting_down, memory_order_acquire)) {
        return KEEL_SPAWN_SHUTTING_DOWN;
    }
    if (atomic_load_explicit(&manager->stackless, memory_order_acquire)) {
        keel_sl_record_stackful_fallback();
    }
    return manager->isolated ? keel_ws_sched_spawn(manager->sched.ws, fn, arg)
                             : keel_local_sched_spawn(manager->sched.local, fn, arg);
}

typedef struct {
    void* reservation;
    void* payload;
    keel_spawn_permit_callback_t run;
    keel_spawn_permit_callback_t drop;
    bool canceled;
} vthread_spawn_permit_t;

static void run_permitted_task(void* arg) {
    vthread_spawn_permit_t* permit = arg;
    keel_spawn_permit_callback_t entry = permit->canceled || keel_task_is_cancelled() ? permit->drop : permit->run;
    /* Both callbacks take the payload and free the permit before invoking Keel code. */
    entry((int64_t)(intptr_t)permit);
}

int64_t keel_vthread_spawn_prepare(int64_t handle, int64_t size, int64_t alignment) {
    vthread_manager_t* manager = (vthread_manager_t*)(intptr_t)handle;
    if (!manager || keel_task_is_cancelled() ||
        atomic_load_explicit(&manager->shutting_down, memory_order_acquire))
        return -KEEL_SPAWN_SHUTTING_DOWN;
    if (size < 0 || alignment <= 0 || (alignment & (alignment - 1)) != 0 ||
        (uint64_t)alignment > SIZE_MAX - sizeof(vthread_spawn_permit_t) ||
        (uint64_t)size > SIZE_MAX - sizeof(vthread_spawn_permit_t) - (size_t)alignment)
        return -KEEL_SPAWN_OVERLOADED;

    vthread_spawn_permit_t* permit = malloc(sizeof(*permit) + (size_t)size + (size_t)alignment);
    if (!permit) return -KEEL_SPAWN_OVERLOADED;
    uintptr_t mask = (uintptr_t)alignment - 1;
    permit->payload = (void*)(((uintptr_t)(permit + 1) + mask) & ~mask);
    keel_spawn_err_t status = keel_sched_prepare_spawn(manager->isolated ? manager->sched.ws : NULL,
        manager->isolated ? NULL : manager->sched.local, run_permitted_task, permit, &permit->reservation);
    if (status != KEEL_SPAWN_OK) {
        free(permit);
        return -(int64_t)status;
    }
    return (int64_t)(intptr_t)permit;
}

int64_t keel_vthread_spawn_permit_storage(int64_t handle) {
    return (int64_t)(intptr_t)((vthread_spawn_permit_t*)(intptr_t)handle)->payload;
}

void keel_vthread_spawn_permit_commit(int64_t handle, keel_spawn_permit_callback_t run,
                                      keel_spawn_permit_callback_t drop) {
    vthread_spawn_permit_t* permit = (vthread_spawn_permit_t*)(intptr_t)handle;
    permit->run = run;
    permit->drop = drop;
    permit->canceled = keel_task_is_cancelled();
    keel_sched_commit_spawn(permit->reservation);
}

void keel_vthread_spawn_permit_abort(int64_t handle) {
    vthread_spawn_permit_t* permit = (vthread_spawn_permit_t*)(intptr_t)handle;
    keel_sched_abort_spawn(permit->reservation);
    free(permit);
}

int64_t keel_vthread_spawn_stackless(int64_t handle, keel_sl_entry_fn_t entry, void* arg) {
    vthread_manager_t* manager = (vthread_manager_t*)(intptr_t)handle;
    if (!manager || !entry) return KEEL_SPAWN_SHUTTING_DOWN;
    if (atomic_load_explicit(&manager->shutting_down, memory_order_acquire)) {
        return KEEL_SPAWN_SHUTTING_DOWN;
    }
    keel_sl_sched_t* sched = manager_stackless(manager);
    if (!sched) return KEEL_SPAWN_OVERLOADED;
    int32_t status = keel_sl_sched_spawn(sched, entry, arg);
    return status == KEEL_SPAWN_OK ? KEEL_SPAWN_OK : status;
}

int64_t keel_vthread_join(int64_t handle, int64_t deadline_ns) {
    vthread_manager_t* manager = (vthread_manager_t*)(intptr_t)handle;
    if (!manager || deadline_ns < 0) return 0;
    for (;;) {
        keel_sl_sched_t* stackless =
            atomic_load_explicit(&manager->stackless, memory_order_acquire);
        int64_t now = (int64_t)(keel_monotonic_now_ns() & (uint64_t)INT64_MAX);
        int64_t slice = now + INT64_C(1000000);
        if (deadline_ns > 0 && deadline_ns < slice) slice = deadline_ns;
        bool drained;
        if (stackless) {
            drained = manager_drained(manager, stackless, slice);
        } else {
            drained = manager_ws_wait_idle(manager, slice) &&
                      !atomic_load_explicit(&manager->stackless, memory_order_acquire);
        }
        if (drained) return 1;
        if (deadline_ns > 0 && (int64_t)(keel_monotonic_now_ns() & (uint64_t)INT64_MAX) >= deadline_ns) return 0;
        if (slice == deadline_ns) return 0;
    }
}

static keel_task_stats_t vthread_stats(int64_t handle) {
    vthread_manager_t* manager = (vthread_manager_t*)(intptr_t)handle;
    if (!manager) return (keel_task_stats_t){0};
    keel_task_stats_t stats = manager->isolated ? keel_ws_sched_stats(manager->sched.ws)
                                                : keel_local_sched_stats(manager->sched.local);
    keel_sl_sched_t* stackless =
        atomic_load_explicit(&manager->stackless, memory_order_acquire);
    if (stackless) {
        keel_sl_stats_t sl = keel_sl_sched_stats(stackless);
        stats.spawned_total += (uint64_t)sl.spawned;
        stats.completed_total += (uint64_t)sl.completed;
        stats.active_tasks += (size_t)sl.active;
    }
    return stats;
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

int64_t keel_sl_stats_spawned(void) {
    return keel_sl_global_stats().spawned;
}

int64_t keel_sl_stats_suspends(void) {
    return keel_sl_global_stats().suspends;
}

int64_t keel_sl_stats_frame_bytes_peak(void) {
    return keel_sl_global_stats().frame_bytes_peak;
}

/* Importing std.task emits references to its spawn methods even if the
 * application only uses its clock or manager helpers. Provide a link-time
 * fallback that an application's own dispatcher overrides. */
extern void keel_trap(const char* message);
#if defined(_MSC_VER)
extern void keel_fn_keel_vthread_entry(int64_t entry, int64_t arg);
#pragma comment(linker, "/alternatename:keel_fn_keel_vthread_entry=keel_missing_vthread_entry")
#define KEEL_ENTRY_FALLBACK keel_missing_vthread_entry
#else
#define KEEL_ENTRY_FALLBACK keel_fn_keel_vthread_entry
__attribute__((weak, noinline))
#endif
void KEEL_ENTRY_FALLBACK(int64_t entry, int64_t arg) {
    (void)entry;
    (void)arg;
    keel_trap("virtual-thread spawn requires keel_vthread_entry");
}
#undef KEEL_ENTRY_FALLBACK

void keel_vthread_call_entry(int64_t entry, int64_t arg) {
    keel_fn_keel_vthread_entry(entry, arg);
}

typedef struct {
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
    keel_fn_keel_vthread_entry(call.entry, call.arg);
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
    scope_dispatch_t* call = malloc(sizeof(*call));
    if (!call) return KEEL_SPAWN_OVERLOADED;
    *call = (scope_dispatch_t){.entry = entry, .arg = arg};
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

int64_t keel_io_reactor_create(void) {
    return (int64_t)(intptr_t)keel_reactor_create();
}

int64_t keel_io_reactor_sleep_ns(int64_t reactor, int64_t ns) {
    if (ns < 0) return KEEL_IO_OTHER;
    if (keel_task_is_canceled()) return KEEL_IO_CANCELED;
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
    return keel_osfs_open_handle(root, &fs_os_error);
}

int64_t keel_fs_os_mkdir_all(int64_t fs, const char* path) {
    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    keel_io_err_t result = keel_osfs_mkdir_all(handle, cstr_path(path));
    keel_osfs_release_handle(handle);
    return result;
}

const char* keel_fs_os_temp_dir(int64_t fs) {
    const size_t capacity = 64;
    char* name = keel_rt_alloc_cstr(capacity - 1);
    if (!name) {
        fs_os_error = KEEL_IO_OTHER;
        return "";
    }
    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    fs_os_error = keel_osfs_temp_dir(handle, name, capacity);
    keel_osfs_release_handle(handle);
    if (fs_os_error == KEEL_IO_OK) return name;
    if (!keel_mem_has_scoped_arena()) free(name);
    return "";
}

int64_t keel_fs_os_write_atomic(int64_t fs, const char* path, const char* content) {
    if (!fs) return KEEL_IO_CLOSED;
    if (!content) return KEEL_IO_OTHER;
    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    keel_fs_t view = keel_osfs_as_fs(handle);
    keel_io_err_t result = view.write_atomic(view.ctx, view.read_only, cstr_path(path),
                                            (const uint8_t*)content, strlen(content));
    keel_osfs_release_handle(handle);
    return result;
}

int64_t keel_fs_os_write_bytes_atomic(int64_t fs, const char* path, int64_t bytes_handle) {
    if (!fs) return KEEL_IO_CLOSED;
    if (!path) return KEEL_IO_INVALID_PATH;
    if (!bytes_handle) return KEEL_IO_OTHER;
    const uint8_t* data = (const uint8_t*)keel_bytes_data(bytes_handle);
    int64_t len = keel_bytes_len(bytes_handle);
    if (len < 0 || (!data && len > 0)) return KEEL_IO_OTHER;
    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    keel_fs_t view = keel_osfs_as_fs(handle);
    keel_io_err_t result = view.write_atomic(view.ctx, view.read_only, cstr_path(path), data, (size_t)len);
    keel_osfs_release_handle(handle);
    return result;
}

static const char* osfs_read_string(keel_osfs_t* fs, const char* path, size_t limit) {
    keel_fs_t view = keel_osfs_as_fs(fs);
    keel_path_view_t name = cstr_path(path);
    size_t capacity;
    fs_os_error = view.read_bounded(view.ctx, name, NULL, limit, &capacity);
    if (fs_os_error != KEEL_IO_OK) return "";

    /* A file can grow after the size probe. Retry within the caller's bound,
     * keeping each actual read on a single open file. */
    for (;;) {
        char* data = keel_rt_alloc_cstr(capacity);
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
        if (!keel_mem_has_scoped_arena()) free(data);
        if (fs_os_error != KEEL_IO_LIMIT_EXCEEDED || capacity == limit) return "";
        size_t growth = capacity ? capacity : 1;
        capacity += growth < limit - capacity ? growth : limit - capacity;
    }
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
    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    const char* result = osfs_read_string(handle, path, (size_t)max_bytes);
    keel_osfs_release_handle(handle);
    return result;
}

int64_t keel_fs_os_remove(int64_t fs, const char* path) {
    keel_osfs_t* handle = keel_osfs_acquire_handle(fs);
    keel_io_err_t result = keel_osfs_remove(handle, cstr_path(path));
    keel_osfs_release_handle(handle);
    return result;
}

int64_t keel_fs_os_last_err(void) {
    return fs_os_error;
}

void keel_rt_set_env(const char* name, const char* value) {
    if (!name) return;
    keel_rt_host_setenv(name, value ? value : "");
}
