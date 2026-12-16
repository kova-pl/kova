#include "keel/runtime/rt_internal.h"
#include "rt_alloc_alignment.h"
#include <stddef.h>
#include <stdlib.h>

/* Scalar offsets used by the Kova drain and channel operations. */
_Static_assert(offsetof(keel_task_mgr_t, max_tasks) == 8 && offsetof(keel_task_mgr_t, active_tasks) == 16 &&
    offsetof(keel_task_mgr_t, shutting_down) == 24 && offsetof(keel_task_mgr_t, queue) == 32 &&
    offsetof(keel_task_mgr_t, q_head) == 2080 && offsetof(keel_task_mgr_t, q_tail) == 2088 &&
    offsetof(keel_task_mgr_t, q_count) == 2096 && offsetof(keel_task_mgr_t, stack_pool) == 2104 &&
    sizeof(keel_task_mgr_t) == 2112, "legacy task manager ABI");
_Static_assert(offsetof(keel_chan_i64_t, cap) == 8 && offsetof(keel_chan_i64_t, head) == 16 &&
    offsetof(keel_chan_i64_t, tail) == 24 && offsetof(keel_chan_i64_t, count) == 32 &&
    sizeof(keel_chan_i64_t) == 40, "legacy channel ABI");

/* Native stack and synchronization storage for the legacy manual drain.
 * The C view is passed only for the lifetime of this call. */
typedef struct {
    keel_task_mgr_t* manager;
    void* parent;
    keel_os_mutex_t* gate;
    keel_os_cond_t* changed;
    keel_deadline_queue_t* deadlines;
    keel_exec_cache_t* fibers;
    keel_machine_ctx_t* machine;
    const keel_exec_scheduler_ops_t* ops;
} kova_legacy_drain_t;

extern void kova_legacy_drain_run(kova_legacy_drain_t*);
extern void kova_legacy_drain_ready(void*, keel_exec_rec_t*);
extern void kova_legacy_drain_deadline_add(void*, keel_wake_target_t*, uint64_t);
extern void kova_legacy_drain_deadline_remove(void*, keel_wake_target_t*);
extern void kova_legacy_task_mgr_stats(const keel_task_mgr_t*, keel_task_stats_t*);

keel_task_stats_t keel_task_mgr_stats(const keel_task_mgr_t* manager) {
    keel_task_stats_t stats;
    kova_legacy_task_mgr_stats(manager, &stats);
    return stats;
}

void kova_legacy_drain_on_stack(keel_task_mgr_t* manager, void* parent) {
    static const keel_exec_scheduler_ops_t ops = {
        kova_legacy_drain_ready, kova_legacy_drain_deadline_add, kova_legacy_drain_deadline_remove, NULL,
    };
    keel_os_mutex_t gate;
    keel_os_cond_t changed;
    keel_deadline_queue_t deadlines = {0};
    keel_exec_cache_t fibers;
    keel_machine_ctx_t machine = {0};
    bool converted;
    if (!keel_exec_cache_init(&fibers) || !keel_os_mutex_init(&gate) ||
        !keel_os_cond_init(&changed) || !keel_stack_enter_thread(&machine, &converted)) abort();
    kova_legacy_drain_t drain = {manager, parent, &gate, &changed, &deadlines, &fibers, &machine, &ops};
    kova_legacy_drain_run(&drain);
    keel_stack_leave_thread(converted);
    keel_os_cond_destroy(&changed);
    keel_os_mutex_destroy(&gate);
}

keel_stack_pool_t* kova_legacy_slab_pool_create(void) {
    keel_stack_pool_t* pool = malloc(sizeof(*pool));
    if (!pool || keel_stack_pool_init(pool, 0, 0)) return pool;
    free(pool);
    return NULL;
}


_Static_assert(sizeof(keel_comutex_t) == sizeof(bool) && sizeof(keel_semaphore_t) == 32 &&
               sizeof(keel_completion_t) == 32, "Kova sync handle layouts");

void* kova_sync_share_storage(void) {
    static struct { _Atomic uint64_t gate; void* first; int64_t sequence; } shares;
    return &shares;
}

size_t kova_sync_malloc_alignment(void) { return KEEL_MALLOC_ALIGNMENT; }

/* Native mutex storage follows the Kova manager in the same allocation. */
void* kova_vthread_alloc(size_t bytes) {
    const size_t alignment = _Alignof(keel_os_mutex_t);
    const size_t offset = (bytes + alignment - 1) & ~(alignment - 1);
    char* manager = calloc(1, offset + sizeof(keel_os_mutex_t));
    if (!manager) return NULL;
    keel_os_mutex_t* gate = (void*)(manager + offset);
    if (!keel_os_mutex_init(gate)) {
        free(manager);
        return NULL;
    }
    *(keel_os_mutex_t**)manager = gate;
    atomic_init((_Atomic uintptr_t*)(manager + 24), 0);
    atomic_init((_Atomic bool*)(manager + 49), false);
    return manager;
}

void* kova_vthread_stackless_gate(void) {
    static _Atomic uint32_t gate;
    return &gate;
}

/* One monotonic ID counter and 64 intrusive bucket heads. Accessed only
 * under kova_vthread_stackless_gate by rt.sync.vthread_manager. */
void* kova_vthread_registry(void) {
    static struct { int64_t last; uintptr_t bucket[64]; } registry;
    return &registry;
}

void kova_vthread_stackful_stats(void* sched, bool isolated, keel_task_stats_t* out) {
    *out = isolated ? keel_ws_sched_stats(sched) : keel_local_sched_stats(sched);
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
