#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define KEEL_CORO_STACK_SIZE (512ULL * 1024ULL)
#define KEEL_CORO_GUARD_SIZE 4096ULL

typedef enum {
    KEEL_CONC_LOCAL = 0,
    KEEL_CONC_ISOLATED = 1,
    KEEL_CONC_SHARED_SYNC = 2,
} keel_conc_mode_t;

typedef enum {
    KEEL_SPAWN_OK = 0,
    KEEL_SPAWN_OVERLOADED = 1,
    KEEL_SPAWN_SHUTTING_DOWN = 2,
} keel_spawn_err_t;

typedef void (*keel_coro_fn_t)(void* arg);

typedef struct keel_coro_ctx {
#if defined(_WIN32)
    void* fiber;
#elif defined(__aarch64__) || defined(__arm64__)
    void* x19;
    void* x20;
    void* x21;
    void* x22;
    void* x23;
    void* x24;
    void* x25;
    void* x26;
    void* x27;
    void* x28;
    void* fp;
    void* lr;
    void* sp;
    uint64_t d8;
    uint64_t d9;
    uint64_t d10;
    uint64_t d11;
    uint64_t d12;
    uint64_t d13;
    uint64_t d14;
    uint64_t d15;
#else
    void* rsp;
    void* rbx;
    void* rbp;
    void* r12;
    void* r13;
    void* r14;
    void* r15;
#endif
} keel_coro_ctx_t;

typedef struct keel_coro {
    keel_coro_ctx_t ctx;
    void* stack_base;      // mmap base (first 4KB is PROT_NONE guard page)
    size_t stack_size;
    keel_coro_fn_t fn;
    void* arg;
    bool finished;
} keel_coro_t;

typedef struct {
    keel_conc_mode_t mode;
    size_t max_tasks;
    size_t active_tasks;
    bool shutting_down;
    keel_coro_t* queue[256];
    size_t q_head;
    size_t q_tail;
    size_t q_count;
} keel_task_mgr_t;

void keel_task_mgr_init(keel_task_mgr_t* mgr, keel_conc_mode_t mode, size_t max_tasks);
keel_spawn_err_t keel_task_mgr_spawn(keel_task_mgr_t* mgr, keel_coro_fn_t fn, void* arg);
void keel_task_mgr_run_all(keel_task_mgr_t* mgr);
void keel_task_mgr_shutdown(keel_task_mgr_t* mgr);
void keel_coro_yield(void);

// Bounded Channel[i64]
typedef struct {
    int64_t* buf;
    size_t cap;
    size_t head;
    size_t tail;
    size_t count;
} keel_chan_i64_t;

void keel_chan_i64_init(keel_chan_i64_t* ch, size_t cap);
void keel_chan_i64_free(keel_chan_i64_t* ch);
bool keel_chan_i64_try_send(keel_chan_i64_t* ch, int64_t val);
bool keel_chan_i64_try_recv(keel_chan_i64_t* ch, int64_t* out);


// TaskStats observability snapshot
typedef struct {
    uint64_t spawned_total;
    uint64_t completed_total;
    size_t active_tasks;
    uint64_t steal_count;
} keel_task_stats_t;

keel_task_stats_t keel_task_mgr_stats(const keel_task_mgr_t* mgr);

/* The legacy rt_sync.h waker has a separate callback-based representation.
 * A carrier waker owns a reference to one wait episode. Retain before copying
 * it to another owner. Disarm on the waiting execution, then release the
 * caller's reference. Foreign owners may wake and release it even after exit. */
typedef struct keel_wake_target keel_wake_target_t;
typedef struct keel_carrier_wake_ops keel_wake_ops_t;
typedef struct {
    keel_wake_target_t* target;
    const keel_wake_ops_t* ops;
} keel_carrier_waker_t;

keel_carrier_waker_t keel_coro_arm_waker(void);
bool keel_coro_park_with_waker(keel_carrier_waker_t waker, uint64_t deadline_ns);
void keel_coro_disarm_waker(keel_carrier_waker_t waker);
void keel_waker_retain(keel_carrier_waker_t waker);
void keel_waker_release(keel_carrier_waker_t waker);
void keel_waker_wake(keel_carrier_waker_t waker);

typedef struct {
    uint64_t total_allocated;   /* Cumulative mappings or Fiber handles created. */
    uint64_t pool_reused;
    size_t live_stacks;        /* Checked out by active tasks, including parked tasks. */
    size_t cached_stacks;
    /* Tier 2 below-SP physical-page reclaim. */
    uint64_t reclaimed_pages;
    /* Tier 3 home-worker fixed-VA stack freeze/thaw. */
    uint64_t freeze_count;
    uint64_t thaw_count;
    size_t frozen_live;
    size_t frozen_bytes_live;
    size_t frozen_bytes_peak;
    uint64_t pin_promotions;
} keel_stack_stats_t;

typedef struct keel_ws_sched keel_ws_sched_t;
typedef struct keel_local_sched keel_local_sched_t;
typedef struct keel_os_sched keel_os_sched_t;

typedef struct {
    uint64_t dispatch_count;
    uint64_t idle_wait_count;
    bool sleeping;
} keel_ws_worker_stats_t;

/* Zero max_tasks means unlimited. Zero num_workers selects the host default
 * (at least two). Waits use an absolute monotonic deadline, or zero to wait
 * indefinitely. Active tasks include parked tasks. A worker cannot wait for
 * its own manager to drain. Destruction closes admission and drains; owners
 * must serialize destruction with external API calls, including other waits.
 * Retained wakers can still deliver wakes while destruction drains tasks. */
keel_ws_sched_t* keel_ws_sched_create(size_t num_workers, size_t max_tasks);
keel_spawn_err_t keel_ws_sched_spawn(keel_ws_sched_t* sched, keel_coro_fn_t fn, void* arg);
bool keel_ws_sched_wait_idle(keel_ws_sched_t* sched, uint64_t deadline_ns);
void keel_ws_sched_destroy(keel_ws_sched_t* sched);
keel_task_stats_t keel_ws_sched_stats(keel_ws_sched_t* sched);
keel_stack_stats_t keel_ws_sched_stack_stats(keel_ws_sched_t* sched);
size_t keel_ws_sched_num_workers(const keel_ws_sched_t* sched);
bool keel_ws_sched_worker_stats(keel_ws_sched_t* sched, size_t index, keel_ws_worker_stats_t* out);
/* Tier 3 opt-in: a worker lazily reserves one fixed-VA execution stack and
 * freezes parked tasks' live slices into heap buffers so the stack can serve
 * the next task. The default is off, and the feature is disabled on fibers
 * and sanitizer builds. */
void keel_ws_sched_set_freeze(keel_ws_sched_t* sched, bool enabled);
/* Drop cached stack mappings and their physical pages. Returns the number of
 * cached stacks that were reclaimed. */
size_t keel_ws_sched_reclaim_idle_stacks(keel_ws_sched_t* sched);

/* Local tasks run only when the creating OS thread calls wait_idle or
 * destroy. Foreign threads may spawn and wake tasks. Only the owner can
 * call wait_idle or destroy, and neither may be called from one of its tasks. */
keel_local_sched_t* keel_local_sched_create(size_t max_tasks);
keel_spawn_err_t keel_local_sched_spawn(keel_local_sched_t* sched, keel_coro_fn_t fn, void* arg);
bool keel_local_sched_wait_idle(keel_local_sched_t* sched, uint64_t deadline_ns);
void keel_local_sched_destroy(keel_local_sched_t* sched);
keel_task_stats_t keel_local_sched_stats(keel_local_sched_t* sched);
keel_stack_stats_t keel_local_sched_stack_stats(keel_local_sched_t* sched);
void keel_local_sched_set_freeze(keel_local_sched_t* sched, bool enabled);

keel_os_sched_t* keel_os_sched_create(size_t max_tasks);
keel_spawn_err_t keel_os_sched_spawn(keel_os_sched_t* sched, keel_coro_fn_t fn, void* arg);
bool keel_os_sched_wait_idle(keel_os_sched_t* sched, uint64_t deadline_ns);
void keel_os_sched_destroy(keel_os_sched_t* sched);
keel_task_stats_t keel_os_sched_stats(keel_os_sched_t* sched);

// Atomic[i64] with explicit memory ordering
typedef enum {
    KEEL_MEM_RELAXED = 0,
    KEEL_MEM_ACQUIRE = 1,
    KEEL_MEM_RELEASE = 2,
    KEEL_MEM_ACQ_REL = 3,
    KEEL_MEM_SEQ_CST = 4,
} keel_mem_order_t;

typedef struct {
    int64_t value;
} keel_atomic_i64_t;

int64_t keel_atomic_i64_load(const keel_atomic_i64_t* a, keel_mem_order_t order);
void keel_atomic_i64_store(keel_atomic_i64_t* a, int64_t val, keel_mem_order_t order);
int64_t keel_atomic_i64_fetch_add(keel_atomic_i64_t* a, int64_t delta, keel_mem_order_t order);
bool keel_atomic_i64_cas(keel_atomic_i64_t* a, int64_t* expected, int64_t desired, keel_mem_order_t order);

// Coroutine-aware Mutex & RwLock with lock-poisoning support
typedef struct {
    int32_t locked;
    bool poisoned;
} keel_mutex_t;

void keel_mutex_init(keel_mutex_t* m);
bool keel_mutex_lock(keel_mutex_t* m);
void keel_mutex_unlock(keel_mutex_t* m);
void keel_mutex_mark_poisoned(keel_mutex_t* m);

typedef struct {
    int32_t state;  // >0 readers, -1 writer, 0 unlocked
    bool poisoned;
} keel_rwlock_t;

void keel_rwlock_init(keel_rwlock_t* rw);
bool keel_rwlock_read_lock(keel_rwlock_t* rw);
void keel_rwlock_read_unlock(keel_rwlock_t* rw);
bool keel_rwlock_write_lock(keel_rwlock_t* rw);
void keel_rwlock_write_unlock(keel_rwlock_t* rw);
void keel_rwlock_mark_poisoned(keel_rwlock_t* rw);

#ifdef __cplusplus
}
#endif
