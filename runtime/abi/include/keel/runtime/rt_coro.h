#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "keel/runtime/rt_sync.h"

#include "keel/runtime/rt_obs_stub.h"

#ifdef __cplusplus
extern "C" {
#endif

#define KEEL_CORO_STACK_SIZE (512ULL * 1024ULL)
#define KEEL_CORO_GUARD_SIZE 4096ULL
#define KEEL_CORO_SLAB_SIZE (4ULL * 1024ULL * 1024ULL)
#define KEEL_CORO_SLAB_SMALL_STACK_SIZE (16ULL * 1024ULL)
#define KEEL_CORO_SLAB_DEFAULT_STACK_SIZE (32ULL * 1024ULL)

/* Select 16 KiB or 32 KiB for newly created schedulers and legacy task
 * batches. Zero restores the environment default (KEEL_STACK_SLAB=1
 * selects 32 KiB). Returns false for unsupported sizes or backends. */
bool keel_coro_set_slab_stack_size(size_t bytes);

/* The bound is zero on a native stack or an OS-managed fiber. Call the
 * prologue check before allocating or touching a frame on a coroutine stack. */
uintptr_t keel_coro_current_stack_limit(void);
void keel_coro_stack_check(size_t frame_bytes);

/* Run a synchronous C callback on this thread's native stack. The callback
 * must return normally and may call systemstack recursively. It may not
 * suspend the requesting coroutine or unwind across the call boundary. */
void* keel_systemstack_call(void* (*fn)(void*), void* arg);

typedef struct keel_coro_slab_pool keel_coro_slab_pool_t;
typedef struct {
    size_t stack_size;
    size_t slab_count;
    size_t vma_count;       /* Slab mappings owned by this pool. The OS may merge adjacent VMAs. */
    size_t active_stacks;
    size_t idle_slabs;
    uint64_t reclaimed_slabs;
} keel_coro_slab_stats_t;

typedef enum {
    KEEL_CONC_LOCAL = 0,
    KEEL_CONC_ISOLATED = 1,
    KEEL_CONC_SHARED_SYNC = 2,
} keel_conc_mode_t;

typedef enum {
    KEEL_SPAWN_OK = 0,
    KEEL_SPAWN_OVERLOADED = 1,
    KEEL_SPAWN_SHUTTING_DOWN = 2,
    KEEL_SPAWN_TIMED_OUT = 3,
    KEEL_SPAWN_CANCELED = 4,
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
    struct keel_stack_pool* stack_pool;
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

typedef struct keel_exec_rec keel_exec_rec_t;

/* The borrowed current execution is NULL on a raw OS thread. Callers that
 * cancel from another thread must keep the execution alive until the call
 * returns. Cancellation is permanent and wakes interruptible waits. The
 * owner delivers it at a cancellation boundary and unwinds its own cleanups. */
keel_exec_rec_t* keel_task_current_exec(void);
bool keel_task_is_canceled(void);
void keel_task_cancel_current(void);
void keel_task_cancel_exec(keel_exec_rec_t* exec);

/* The timeout is relative. Nested shields can only shorten the deadline.
 * Leave in LIFO order using the value returned by enter. */
uint64_t keel_cancel_shield_enter(uint64_t timeout_ns);
void keel_cancel_shield_leave(uint64_t prev_deadline_ns);

/* The caller must retire its wait registration before releasing its storage
 * after a false return. Use the transport park for mandatory drains. */
bool keel_coro_park_interruptible(keel_carrier_waker_t waker, uint64_t deadline_ns);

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

#define KEEL_OBS_CURSOR_SLOTS 64u
#define KEEL_OBS_ASYNC_SITES 4u

enum {
    KEEL_OBS_ENTITY_TASK = 1,
    KEEL_OBS_WAIT_READY = 0,
    KEEL_OBS_WAIT_RUNNING = 1,
    KEEL_OBS_WAIT_PARKED = 2,
    KEEL_OBS_WAIT_LOCK = 3,
    KEEL_OBS_WAIT_IO = 4,
    KEEL_OBS_WAIT_TASK = 5,
    KEEL_OBS_WAIT_CHANNEL = 6,
};

typedef struct keel_sched_obs_worker keel_sched_obs_worker_t;
typedef struct {
    uint64_t running_since_mono_ns;
    uint32_t last_site_id;
    uint32_t ack_epoch;
    bool in_systemstack;
    bool stale;
    uint64_t missed_slots; /* Cumulative task registrations missed on this shard. */
} keel_sched_obs_summary_t;

typedef struct {
    uint32_t epoch;
    uint32_t slots_scanned;
    size_t count;
    bool complete;
} keel_sched_obs_page_t;

/* Scheduler lifetime rules also apply to these handles. One control reader
 * per worker. Epochs increase strictly, with zero reserved for disabled.
 * Start a new query only after the old one is complete or abandoned. */
keel_sched_obs_worker_t* keel_ws_sched_obs_worker(keel_ws_sched_t* sched, size_t index);
keel_sched_obs_worker_t* keel_local_sched_obs_worker(keel_local_sched_t* sched);
bool keel_ws_sched_obs_query(keel_ws_sched_t* sched, uint32_t epoch);
bool keel_local_sched_obs_query(keel_local_sched_t* sched, uint32_t epoch);
keel_sched_obs_summary_t keel_sched_obs_summary(const keel_sched_obs_worker_t* worker,
                                               uint32_t epoch, uint64_t deadline_ns,
                                               uint64_t now_ns);
/* Owner scheduler boundary only. Epoch zero in the result means no work
 * was done. A continuation is implicit in the worker's cursor. */
keel_sched_obs_page_t keel_sched_obs_cursor_tick(keel_sched_obs_worker_t* worker,
                                                size_t max_slots, keel_obs_entity_snap_t* out,
                                                size_t out_cap);
/* Copies the published page into caller storage. An undersized buffer leaves
 * the page published. A drained page lets the worker scan its next batch. */
bool keel_sched_obs_poll(keel_sched_obs_worker_t* worker, keel_sched_obs_page_t* page,
                         keel_obs_entity_snap_t* out, size_t out_cap);
/* keel_obs_config_t.snapshot adapter. The context is a keel_ws_sched_t*. */
keel_obs_status_t keel_ws_sched_obs_snapshot(void* ctx, uint16_t opcode, uint64_t entity_or_tag,
    uint32_t generation, const uint8_t build_id[KEEL_OBS_BUILD_ID_BYTES], uint8_t* out, uint32_t* length);

struct keel_async_frame_hdr;
/* Current task only. The frame chain must be alive on this thread for this
 * call. Only suspend_point values are retained, including across freeze. */
void keel_sched_obs_note_wait(uint16_t wait_kind, uint64_t wait_target_id,
                              uint32_t wait_target_gen, uint32_t last_site_id,
                              uint64_t request_tag, const struct keel_async_frame_hdr* frame);
/* Bracket a native-stack callback using this wrapper when publishing
 * systemstack activity for stalled-worker reports. */
void* keel_sched_obs_systemstack_call(void* (*fn)(void*), void* arg);

typedef struct {
    uint64_t dispatch_count;
    uint64_t idle_wait_count;
    bool sleeping;
} keel_ws_worker_stats_t;

/* Per-worker gauges sampled once per shard. Runnable includes queued and
 * executing tasks. Steals, worker parks and rejected submissions are totals. */
typedef struct {
    alignas(64) uint64_t active_tasks;
    uint64_t runqueue_depth, steals, parks;
    uint64_t io_waiters, channel_waiters, overload_rejections;
    uint32_t cleanup_in_use, runnable_ppm;
} RuntimePressureVector;
bool keel_ws_sched_pressure(keel_ws_sched_t*, RuntimePressureVector* out);

/* Drain closes admission permanently. On a live scheduler the snapshot copies
 * up to cap active task IDs (including reserved permits). NULL skips the copy. */
typedef enum { KEEL_SCHED_RUNNING, KEEL_SCHED_DRAINING, KEEL_SCHED_QUIESCENT } keel_sched_state_t;
typedef struct { keel_sched_state_t state; size_t active_tasks, in_flight_wakes; } keel_quiescence_t;
void keel_ws_sched_begin_drain(keel_ws_sched_t*);
void keel_local_sched_begin_drain(keel_local_sched_t*);
keel_quiescence_t keel_ws_sched_why_not_quiescent(keel_ws_sched_t*, uint64_t* ids, size_t cap);
keel_quiescence_t keel_local_sched_why_not_quiescent(keel_local_sched_t*, uint64_t* ids, size_t cap);

/* Normal tasks (including reservations and parked tasks) use max_tasks.
 * Zero selects this bounded default. Each cleanup class has its own slot. */
#define KEEL_SCHED_DEFAULT_MAX_TASKS 65536u
/* Zero num_workers selects the host default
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
keel_coro_slab_stats_t keel_ws_sched_slab_stats(keel_ws_sched_t* sched);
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
keel_coro_slab_stats_t keel_local_sched_slab_stats(keel_local_sched_t* sched);
size_t keel_local_sched_reclaim_idle_stacks(keel_local_sched_t* sched);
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

#ifdef __cplusplus
}
#endif
