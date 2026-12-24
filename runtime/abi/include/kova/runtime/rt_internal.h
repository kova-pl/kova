#pragma once

/* Private C11 contract shared by the runtime modules. Keep platform and
 * scheduler representations out of the compiler-facing ABI. */
#include "kova/runtime/rt_wait_core.h"
#include "kova/runtime/rt_coro.h"
#include "kova/runtime/rt_core.h"
#include "kova/runtime/rt_mem.h"
#include "kova/runtime/rt_sim.h"

#if defined(__cplusplus)
#include <atomic>
#else
#include <stdatomic.h>
#endif

#if defined(_WIN32)
#include <winsock2.h>
#include <windows.h>
#include <fenv.h>
#else
#include <pthread.h>
#include <sched.h>
#endif

#ifdef __cplusplus
extern "C" {
#endif

#if defined(_WIN32)
typedef CRITICAL_SECTION keel_os_mutex_t;
typedef CONDITION_VARIABLE keel_os_cond_t;
typedef HANDLE keel_os_thread_t;
typedef DWORD keel_os_thread_id_t;
#elif defined(__linux__)
/* libkova_rt.a may be compiled against musl headers (40-byte pthread_mutex_t on
 * aarch64) and linked against glibc (--libc=gnu, 48-byte pthread_mutex_t on
 * aarch64). Pad mutex and cond storage to 64 bytes (8-byte aligned) so either
 * libc fits safely in structs, static globals, and dynamic allocations. */
typedef union {
    pthread_mutex_t native;
    uint64_t _abi_pad[8];
} keel_os_mutex_t;
typedef union {
    pthread_cond_t native;
    uint64_t _abi_pad[8];
} keel_os_cond_t;
typedef pthread_t keel_os_thread_t;
typedef pthread_t keel_os_thread_id_t;
#if defined(__cplusplus)
#define KEEL_OS_MUTEX_INITIALIZER { PTHREAD_MUTEX_INITIALIZER }
#define KEEL_OS_COND_INITIALIZER { PTHREAD_COND_INITIALIZER }
static_assert(sizeof(keel_os_mutex_t) >= 48,
              "keel_os_mutex_t must fit both musl and glibc pthread_mutex_t on Linux");
static_assert(sizeof(keel_os_cond_t) >= 48,
              "keel_os_cond_t must fit both musl and glibc pthread_cond_t on Linux");
#else
#define KEEL_OS_MUTEX_INITIALIZER { .native = PTHREAD_MUTEX_INITIALIZER }
#define KEEL_OS_COND_INITIALIZER { .native = PTHREAD_COND_INITIALIZER }
_Static_assert(sizeof(keel_os_mutex_t) >= 48,
               "keel_os_mutex_t must fit both musl and glibc pthread_mutex_t on Linux");
_Static_assert(sizeof(keel_os_cond_t) >= 48,
               "keel_os_cond_t must fit both musl and glibc pthread_cond_t on Linux");
#endif
static inline pthread_mutex_t* keel_os_mutex_native(keel_os_mutex_t* mutex) {
    return &mutex->native;
}
static inline pthread_cond_t* keel_os_cond_native(keel_os_cond_t* cond) {
    return &cond->native;
}
#else
typedef pthread_mutex_t keel_os_mutex_t;
typedef pthread_cond_t keel_os_cond_t;
typedef pthread_t keel_os_thread_t;
typedef pthread_t keel_os_thread_id_t;
#define KEEL_OS_MUTEX_INITIALIZER PTHREAD_MUTEX_INITIALIZER
#define KEEL_OS_COND_INITIALIZER PTHREAD_COND_INITIALIZER
static inline pthread_mutex_t* keel_os_mutex_native(keel_os_mutex_t* mutex) {
    return mutex;
}
static inline pthread_cond_t* keel_os_cond_native(keel_os_cond_t* cond) {
    return cond;
}
#endif

/* Wait-operation gates are held only for short, non-blocking state changes.
 * A TTAS spin gate avoids a per-wait mutex lifecycle while preserving the
 * single-winner transition from PENDING to a terminal outcome. */
#if defined(__cplusplus)
typedef struct {
    std::atomic<uint32_t> state;
} keel_wait_gate_t;
typedef std::atomic<uint8_t> keel_wait_done_t;
#else
typedef struct {
    _Atomic uint32_t state;
} keel_wait_gate_t;
typedef _Atomic uint8_t keel_wait_done_t;
#endif

static inline void keel_wait_spin_pause(void) {
#if defined(_WIN32)
    YieldProcessor();
#elif defined(__x86_64__) || defined(__i386__)
    __builtin_ia32_pause();
#elif defined(__aarch64__) || defined(__arm64__)
    __asm__ __volatile__("yield" ::: "memory");
#endif
}

static inline void keel_wait_spin_yield(void) {
#if defined(_WIN32)
    SwitchToThread();
#else
    sched_yield();
#endif
}

static inline void keel_wait_gate_init(keel_wait_gate_t* gate) {
#if defined(__cplusplus)
    gate->state.store(0, std::memory_order_relaxed);
#else
    atomic_store_explicit(&gate->state, 0, memory_order_relaxed);
#endif
}

static inline void keel_wait_gate_destroy(keel_wait_gate_t* gate) {
#if defined(__cplusplus)
    gate->state.store(0, std::memory_order_relaxed);
#else
    atomic_store_explicit(&gate->state, 0, memory_order_relaxed);
#endif
}

static inline bool keel_wait_gate_trylock(keel_wait_gate_t* gate) {
#if defined(__cplusplus)
    uint32_t expected = 0;
    return gate->state.compare_exchange_strong(expected, 1, std::memory_order_acquire,
                                               std::memory_order_relaxed);
#else
    uint32_t expected = 0;
    return atomic_compare_exchange_strong_explicit(&gate->state, &expected, 1,
                                                   memory_order_acquire, memory_order_relaxed);
#endif
}

static inline void keel_wait_gate_lock(keel_wait_gate_t* gate) {
    unsigned spins = 0;
    while (!keel_wait_gate_trylock(gate)) {
#if defined(__cplusplus)
        while (gate->state.load(std::memory_order_relaxed)) {
#else
        while (atomic_load_explicit(&gate->state, memory_order_relaxed)) {
#endif
            if (spins < 64) {
                keel_wait_spin_pause();
                ++spins;
            } else {
                keel_wait_spin_yield();
                spins = 0;
            }
        }
    }
}

static inline void keel_wait_gate_unlock(keel_wait_gate_t* gate) {
#if defined(__cplusplus)
    gate->state.store(0, std::memory_order_release);
#else
    atomic_store_explicit(&gate->state, 0, memory_order_release);
#endif
}

#if defined(_MSC_VER) && !defined(__clang__)
#define KEEL_THREAD_LOCAL __declspec(thread)
#elif defined(__cplusplus)
#define KEEL_THREAD_LOCAL thread_local
#else
#define KEEL_THREAD_LOCAL _Thread_local
#endif

/* M23 Track 4: stackful fiber-switching and stack freezing are deleted. */
#define KEEL_CORO_FREEZE_SUPPORTED 0

typedef void (*keel_os_thread_fn_t)(void* arg);
bool keel_os_mutex_init(keel_os_mutex_t* mutex);
void keel_os_mutex_destroy(keel_os_mutex_t* mutex);
void keel_os_mutex_lock(keel_os_mutex_t* mutex);
void keel_os_mutex_unlock(keel_os_mutex_t* mutex);
bool keel_os_mutex_trylock(keel_os_mutex_t* mutex);
bool keel_os_cond_init(keel_os_cond_t* cond);
void keel_os_cond_destroy(keel_os_cond_t* cond);
void keel_os_cond_signal(keel_os_cond_t* cond);
void keel_os_cond_broadcast(keel_os_cond_t* cond);
/* Absolute monotonic deadline, with zero meaning indefinite. As with any
 * condition variable, callers must recheck their predicate under mutex.
 * Returns false on timeout, with the mutex held in either case. */
bool keel_os_cond_wait(keel_os_cond_t* cond, keel_os_mutex_t* mutex, uint64_t deadline_ns);
bool keel_os_thread_start(keel_os_thread_t* thread, keel_os_thread_fn_t fn, void* arg);
bool keel_os_worker_start(keel_os_thread_t* thread, keel_os_thread_fn_t fn, void* arg);
/* Non-suspending CPU batches only. Refuse nested admission on a worker.
 * Run refused entries inline with the same bound, including OS failure. */
bool keel_os_bounded_worker_start(keel_os_thread_t* thread, keel_os_thread_fn_t fn, void* arg);
void keel_os_worker_inline(keel_os_thread_fn_t fn, void* arg);
void keel_os_thread_join(keel_os_thread_t thread);
void keel_os_thread_detach(keel_os_thread_t thread);
keel_os_thread_id_t keel_os_thread_id(void);
bool keel_os_thread_is_current(keel_os_thread_id_t thread);
uint64_t keel_monotonic_now_ns(void);

#if !defined(_WIN32)
/* Compare an open file with the current directory entry without following links. */
bool keel_osfs_same_file_entry(int file, int parent, const char* name);
#endif

struct keel_cancel_state;
struct keel_cancel_owner;

typedef struct keel_context_frame {
    int shared_write_lock_depth;
    keel_domain_t* domain;
    keel_chunk_mgr_t* mem_mgr;
    struct keel_cancel_state* cancel_state;
    uint64_t deadline_ns;
    uintptr_t mem_ledger;
} keel_context_frame_t;

/* The old push ABI has no caller-provided storage. Reserve its original
 * capacities with the execution, and use stack nodes for the new ABI. */
#define KEEL_SCOPE_MEM_MAX 128
#define KEEL_ERR_MGR_MAX 32

typedef struct {
    keel_evidence_frame_t frame;
    keel_cleanup_node_t cleanup;
} keel_evidence_binding_t;

typedef struct {
    keel_evidence_binding_t binding;
    keel_error_manager_t manager;
    keel_trap_handler_fn handler;
    void* ctx;
} keel_legacy_err_evidence_t;

typedef struct {
    keel_evidence_frame_t* mem_top;
    keel_evidence_frame_t* ctx_top;
    keel_evidence_frame_t* err_top;
    keel_evidence_frame_t* task_top;
    size_t mem_depth;
    size_t err_depth;
    keel_evidence_binding_t legacy_mem[KEEL_SCOPE_MEM_MAX];
    keel_legacy_err_evidence_t legacy_err[KEEL_ERR_MGR_MAX];
} keel_scope_stacks_t;

struct keel_isolation_frame;

/* Captured trap text lives inline with the execution so capture and rethrow
 * never allocate. Fatal packets keep their own smaller diagnostic bound. */
#define KEEL_TRAP_MESSAGE_CAPACITY 512u

typedef struct {
    struct keel_isolation_frame* isolation_top;
    char last_trap[KEEL_TRAP_MESSAGE_CAPACITY];
    bool in_trap_handler;
    bool unwinding_trap;
} keel_isolation_state_t;

typedef enum {
    KEEL_CARRIER_READY,
    KEEL_CARRIER_RUNNING,
    KEEL_CARRIER_PARKING,
    KEEL_CARRIER_PARKED,
    KEEL_CARRIER_DONE,
} keel_carrier_phase_t;

typedef struct keel_carrier_hooks {
    keel_carrier_waker_t (*arm)(keel_exec_rec_t* carrier);
    bool (*park)(keel_exec_rec_t* carrier, keel_carrier_waker_t waker, uint64_t deadline_ns);
    void (*disarm)(keel_exec_rec_t* carrier, keel_carrier_waker_t waker);
    keel_context_frame_t** (*current_frame_slot)(keel_exec_rec_t* carrier);
    bool is_coro;
} keel_carrier_hooks_t;

typedef struct {
    keel_exec_rec_t* carrier;
    const keel_carrier_hooks_t* hooks;
} keel_current_carrier_t;

struct keel_carrier_wake_ops {
    void (*retain)(keel_wake_target_t* target);
    void (*release)(keel_wake_target_t* target);
    void (*wake)(keel_wake_target_t* target);
};

/* Borrowed for the current execution only. The frame slot travels with the
 * execution record. A frame and its referenced objects must outlive its use. */
keel_current_carrier_t keel_current_carrier(void);
keel_context_frame_t** keel_current_frame_slot(void);
keel_context_frame_t* keel_current_frame(void);

/* Returns NULL on an unbound OS thread without initializing its carrier. */
keel_exec_rec_t* keel_carrier_bound(void);
void keel_exec_retain(keel_exec_rec_t* rec);
void keel_exec_release(keel_exec_rec_t* rec);
typedef struct {
    uint64_t deadline_ns;
    uint32_t depth;
} keel_cancel_shield_state_t;

keel_cancel_shield_state_t keel_task_shield_state(void);
void keel_task_restore_shield(keel_cancel_shield_state_t state);
bool keel_task_exec_canceled(const keel_exec_rec_t* rec);
keel_exec_rec_t* keel_task_interruptible_exec(void);
void keel_cancel_notify_task(keel_exec_rec_t* task, struct keel_cancel_state* task_state);
struct keel_cancel_state* keel_task_io_cancel(void);
struct keel_cancel_state* keel_task_ambient_cancel(void);
struct keel_cancel_owner* keel_cancel_owner_retain(const struct keel_cancel_state* state);
void keel_cancel_owner_release(struct keel_cancel_owner* owner);

keel_cleanup_node_t** keel_carrier_cleanup_slot(keel_exec_rec_t* rec);

#if defined(_WIN32)
typedef CONTEXT keel_trap_regs_t;
/* Capture in the boundary's own activation. Windows restores its PC, stack
 * pointer, nonvolatile GPRs and XMM registers via RtlRestoreContext. */
#if defined(__GNUC__) || defined(__clang__)
NTSYSAPI VOID NTAPI RtlCaptureContext(PCONTEXT regs) __attribute__((returns_twice));
#endif
#define keel_trap_save_regs(regs) RtlCaptureContext(regs)
#else
typedef struct {
    keel_coro_ctx_t ctx;
#if defined(__x86_64__)
    uintptr_t pc;
    uint32_t mxcsr;
    uint16_t x87_control;
#else
    uint64_t fpcr;
    uint64_t fpsr;
#endif
} keel_trap_regs_t;

__attribute__((returns_twice)) int keel_trap_save_regs(keel_trap_regs_t* regs);
#endif
#if defined(__cplusplus)
[[noreturn]]
#else
_Noreturn
#endif
void keel_trap_restore_regs(keel_trap_regs_t* regs);
void keel_trap_capture_pcs(keel_trap_info_t* info, uintptr_t fp, uintptr_t pc);
bool keel_rt_record_fatal_trap(const char* kind, const keel_trap_info_t* info,
                              uint64_t domain_id, uint64_t task_id);

/* The scope stacks are embedded in the execution record, so this is an O(1)
 * pointer derivation with no registry lookup or lock. */
keel_scope_stacks_t* keel_carrier_scopes(keel_exec_rec_t* rec);
/* Resource-owned nodes survive the registering call until removal or unwind. */
void keel_cleanup_register_owned(keel_cleanup_node_t* node, keel_cleanup_fn_t fn, void* owner);
bool keel_cleanup_try_remove(keel_cleanup_node_t* node);
void keel_cleanup_remove(keel_cleanup_node_t* node);
bool keel_trap_policy_active(void);
bool keel_trap_unwinding(void);
keel_isolation_state_t* keel_carrier_isolation(keel_exec_rec_t* rec);
void keel_trap_info_clear(keel_isolation_state_t* state);

/* Diagnostic count of oversized allocations still owned by the global pool. */
size_t keel_global_chunk_pool_large_count(void);

/* Scoped allocations shared by byte buffers and typed buffers. `arena` is
 * either a real keel_chunk_mgr_t* or a tagged custom MemManager handle. The
 * custom path requests `align` directly; the chunk path provides the same
 * alignment via a 16-byte-aligned byte span. Returns NULL on exhaustion. */
void* keel_mem_scoped_alloc(void* arena, size_t size, size_t align);
void* keel_chunk_mgr_alloc_aligned(keel_chunk_mgr_t* mgr, size_t size, size_t align);

void keel_trap(const char* msg);

/* Terminal runtime faults that must bypass user trap handlers. */
uint64_t keel_test_seed_from_environment(uint64_t seed);
void keel_rt_fatal_trap(const char* msg);

/* Legacy rt_sync.h owns the unprefixed node/queue names and layouts.
 * Resource predicates and membership share the resource lock. Acquire it
 * before an op gate, order two distinct op gates by address, and reject a
 * two-arm rendezvous on the same op. Publish results before unlocking. Retain
 * a notification under the op gate and fire it after releasing both locks.
 * Before destroying a stack op, unlink every arm and drain any callbacks
 * that can still access the op or its nodes. */
typedef enum {
    KEEL_WAIT_PENDING = 0,
    KEEL_WAIT_COMPLETED,
    KEEL_WAIT_CANCELED,
    KEEL_WAIT_TIMED_OUT,
    KEEL_WAIT_CLOSED,
} keel_wait_outcome_t;

#define KEEL_WAIT_NO_ARM SIZE_MAX

typedef struct keel_wait_op {
    keel_wait_gate_t gate;
    keel_wait_slot_core_t core;
    uint64_t token;
    /* Delivery-specific status, such as Closed or Lagged, for Completed. */
    keel_wait_outcome_t completed_outcome;
    size_t winning_arm;
    uintptr_t result;
    keel_carrier_waker_t waker;
    /* Engine-private back pointer to the sync runtime's request. */
    void* user;
} keel_wait_op_t;

typedef struct keel_carrier_wait_queue keel_carrier_wait_queue_t;
typedef struct keel_carrier_wait_node {
    struct keel_carrier_wait_node* prev;
    struct keel_carrier_wait_node* next;
    keel_carrier_wait_queue_t* queue;
    keel_wait_op_t* op;
    size_t arm_index;
    /* Engine-private owner of the node. Queues only carry nodes, so this
     * recovers the enclosing waiter from a foreign thread. */
    void* owner_ctx;
    /* Published by the thread that unlinks the node, after it has finished
     * accessing every field of the node and its waiter. */
    keel_wait_done_t done;
} keel_carrier_wait_node_t;

struct keel_carrier_wait_queue {
    keel_carrier_wait_node_t* head;
    keel_carrier_wait_node_t* tail;
    size_t count;
};

bool keel_wait_op_init(keel_wait_op_t* op);
void keel_wait_op_destroy(keel_wait_op_t* op);
keel_wait_outcome_t keel_wait_op_park(keel_wait_op_t* op, uint64_t deadline_ns);
keel_wait_outcome_t keel_wait_op_park_resource(keel_wait_op_t* op, uint64_t deadline_ns,
                                                 bool interruptible, uint16_t kind,
                                                 const void* resource);
keel_wait_outcome_t keel_wait_op_outcome(keel_wait_op_t* op);
bool keel_wait_op_begin_park(keel_wait_op_t* op);
/* Cleanup callbacks must be bounded and runnable on the calling carrier.
 * If their reserved slot is occupied or allocation fails, they run inline. */
void keel_local_sched_run_cleanup(keel_local_sched_t*, uint8_t lane, keel_coro_fn_t, void*);
void keel_ws_sched_run_cleanup(keel_ws_sched_t*, uint8_t lane, keel_coro_fn_t, void*);
keel_spawn_err_t keel_sched_prepare_spawn(keel_ws_sched_t*, keel_local_sched_t*,
                                          keel_coro_fn_t, void*, void** reservation);
void keel_sched_commit_spawn(void* reservation);
void keel_sched_abort_spawn(void* reservation);
void keel_os_sched_run_cleanup(keel_os_sched_t*, uint8_t lane, keel_coro_fn_t, void*);
/* For callbacks that borrow caller storage or must finish under a caller lock.
 * Runs synchronously with the current scheduler's reserve or a process reserve
 * for callers outside a scheduler. A busy lane falls back to running directly. */
void keel_sched_run_cleanup_inline(uint8_t lane, keel_coro_fn_t fn, void*);
uint64_t keel_wait_next_token(void);
void keel_wait_obs_emit(uint16_t kind, keel_wait_identity_t identity);
/* Called with op->gate held. On success the caller owns the returned
 * notification and must wake and release it after dropping its locks. */
keel_carrier_waker_t keel_wait_op_claim_locked(keel_wait_op_t* op, keel_wait_outcome_t outcome,
                                               size_t arm_index, uintptr_t result);
bool keel_wait_op_try_complete(keel_wait_op_t* op, keel_wait_outcome_t outcome,
                               size_t arm_index, uintptr_t result);
void keel_carrier_wait_queue_init(keel_carrier_wait_queue_t* queue);
void keel_carrier_wait_queue_push(keel_carrier_wait_queue_t* queue, keel_carrier_wait_node_t* node);
bool keel_carrier_wait_queue_remove(keel_carrier_wait_queue_t* queue, keel_carrier_wait_node_t* node);

/* Engine-private stack leases. The pool can be destroyed after all live
 * leases have returned. A null pool requests an uncached lease. */
#define KEEL_STACK_RECLAIM_DISABLED SIZE_MAX
typedef struct keel_stack keel_stack_t;
#if defined(__cplusplus)
typedef std::atomic<size_t> keel_stack_counter_t;
#else
typedef _Atomic size_t keel_stack_counter_t;
#endif
typedef struct {
    keel_os_mutex_t gate;
    keel_exec_rec_t* head;
} keel_exec_cache_t;
#define KEEL_EXEC_CACHE_CAPACITY 16

typedef struct {
    keel_stack_t* head;
    size_t cached;
    keel_stack_stats_t stats;
} keel_stack_quota_t;

typedef struct keel_stack_pool {
    keel_os_mutex_t gate;
    keel_stack_quota_t quota;
    keel_coro_slab_pool_t* slab;
    size_t capacity;
    size_t reclaim_watermark;
    keel_stack_counter_t carrier_cached;
    keel_stack_counter_t carrier_reused;
} keel_stack_pool_t;

typedef struct {
    keel_coro_t coro;
    void* sanitizer_fake_stack;
    void* stack_bottom;
    size_t stack_bytes;
    uintptr_t stack_limit;
    bool native_stack;
#if defined(_WIN32)
    fenv_t fp_env;
#else
    uint64_t fp_control;
    uint32_t fp_status;
#endif
} keel_machine_ctx_t;

bool keel_stack_pool_init(keel_stack_pool_t* pool, size_t capacity, size_t reclaim_watermark);
size_t keel_stack_slab_size(void);
keel_coro_slab_stats_t keel_stack_pool_slab_stats(keel_stack_pool_t* pool);
void keel_stack_pool_destroy(keel_stack_pool_t* pool);
keel_stack_stats_t keel_stack_pool_stats(keel_stack_pool_t* pool);
keel_stack_t* keel_stack_acquire(keel_stack_pool_t* pool);
void keel_stack_release(keel_stack_pool_t* pool, keel_stack_t* stack);
void keel_stack_release_uncached(keel_stack_pool_t* pool, keel_stack_t* stack);
bool keel_stack_can_cache_locally(const keel_stack_pool_t* pool);
/* Reclaim the physical pages of every cached stack. */
size_t keel_stack_pool_reclaim_all(keel_stack_pool_t* pool);
/* Tier 2: evict physical pages strictly below the page containing SP. The
 * active page and everything above it are never touched. */
size_t keel_stack_reclaim_below_sp(keel_stack_t* stack, void* current_sp);
void* keel_stack_usable_top(const keel_stack_t* stack);
void* keel_stack_usable_low(const keel_stack_t* stack);
void* keel_stack_sp(const keel_machine_ctx_t* ctx);
/* Remember the freeze/thaw telemetry in the owning pool. */
void keel_stack_pool_note_freeze(keel_stack_pool_t* pool, size_t bytes);
void keel_stack_pool_note_thaw(keel_stack_pool_t* pool, size_t bytes);
void keel_stack_pool_note_pin_promotion(keel_stack_pool_t* pool);
void keel_stack_pool_note_reclaim(keel_stack_pool_t* pool, size_t pages);
void keel_stack_prepare(keel_stack_t* stack, keel_machine_ctx_t* ctx);
/* Rebind a machine context to a stack without resetting its saved registers. */
void keel_stack_attach(keel_stack_t* stack, keel_machine_ctx_t* ctx);
bool keel_stack_enter_thread(keel_machine_ctx_t* ctx, bool* converted);
void keel_stack_leave_thread(bool converted);
void keel_stack_switch(keel_machine_ctx_t* from, keel_machine_ctx_t* to, bool exiting);
void keel_stack_first_entry(keel_machine_ctx_t* ctx);
void keel_carrier_copy_stack_bounds(keel_machine_ctx_t* ctx);
bool keel_carrier_on_coro_stack(void);
void* keel_carrier_call_on_native_stack(void* (*fn)(void*), void* arg);
void keel_exec_entry(void);
void keel_carrier_yield(void);

/* Engine-private timer queue. The caller serializes queue access. A popped
 * target carries the queue's reference until keel_deadline_deliver(). The
 * scheduler never holds its gate while delivering the expired notification. */
typedef struct keel_timer_node {
    struct keel_deadline_queue* queue;
    struct keel_timer_node* prev;
    struct keel_timer_node* next;
    uint64_t deadline;
} keel_timer_node_t;

typedef struct {
    keel_timer_node_t* head;
    keel_timer_node_t* tail;
    uint64_t minimum;
} keel_timer_bucket_t;

typedef struct keel_deadline_queue {
    uint64_t anchor;
    uint64_t occupied;
    keel_timer_bucket_t buckets[65];
} keel_deadline_queue_t;

void kova_timer_insert(keel_deadline_queue_t*, keel_timer_node_t*, uint64_t);
bool kova_timer_remove(keel_deadline_queue_t*, keel_timer_node_t*);
uint64_t kova_timer_next(keel_deadline_queue_t*);
keel_timer_node_t* kova_timer_pop(keel_deadline_queue_t*, uint64_t);

void keel_deadline_insert(keel_deadline_queue_t* queue, keel_wake_target_t* target, uint64_t deadline_ns);
bool keel_deadline_remove(keel_deadline_queue_t* queue, keel_wake_target_t* target);
uint64_t keel_deadline_next(keel_deadline_queue_t* queue);
keel_wake_target_t* keel_deadline_pop(keel_deadline_queue_t* queue, uint64_t now_ns);
void keel_deadline_deliver(keel_wake_target_t* target);

typedef struct {
    /* Only called once per READY transition, after releasing the carrier
     * gate. Publish before notifying workers. May run on a foreign thread. */
    void (*ready)(void* owner, keel_exec_rec_t* rec);
    /* Called with the carrier gate held. Scheduler gate must never nest
     * outside the carrier gate. */
    void (*deadline_add)(void* owner, keel_wake_target_t* target, uint64_t deadline_ns);
    void (*deadline_remove)(void* owner, keel_wake_target_t* target);
    void (*parked)(void* owner); /* Before releasing the carrier gate to wakers. */
} keel_exec_scheduler_ops_t;

/* Coalesce ready work from a batch of native reactor notifications. End the
 * batch before invoking any callback that can wait on the published work. */
void keel_sched_wake_batch_begin(void);
void keel_sched_wake_batch_end(void);


keel_exec_rec_t* keel_exec_create(keel_coro_fn_t fn, void* arg, keel_stack_pool_t* pool,
                                        keel_exec_cache_t* cache);
/* Called after terminal dispatch has returned to the scheduler. Cache access is
 * carrier-local, except that idle-stack reclaim may detach the list. */
bool keel_exec_cache_init(keel_exec_cache_t* cache);
void keel_exec_cache_destroy(keel_exec_cache_t* cache);
void keel_exec_recycle(keel_exec_rec_t* rec, keel_exec_cache_t* cache);
size_t keel_exec_cache_clear(keel_exec_cache_t* cache);
/* Spawn path for freeze mode: no stack is acquired until the first dispatch. */
keel_exec_rec_t* keel_exec_create_deferred(keel_coro_fn_t fn, void* arg, keel_stack_pool_t* pool);
uint64_t keel_exec_owner_id(keel_exec_rec_t* rec);
void keel_exec_attach(keel_exec_rec_t* rec, void* owner, const keel_exec_scheduler_ops_t* ops);
/* Tier 3 bindings. `home` is the owning worker or local scheduler; the flag
 * distinguishes a worker home from the local scheduler home. */
void keel_exec_bind_shared(keel_exec_rec_t* rec, keel_stack_t* stack, void* home, bool worker_home);
bool keel_exec_is_frozen(const keel_exec_rec_t* rec);
bool keel_exec_thaw(keel_exec_rec_t* rec, keel_stack_t* stack);
void keel_exec_promote(keel_exec_rec_t* rec);
bool keel_exec_on_shared_stack(const keel_exec_rec_t* rec);
int32_t keel_exec_freeze_pin_depth(const keel_exec_rec_t* rec);
void* keel_exec_home(const keel_exec_rec_t* rec);
bool keel_exec_home_is_worker(const keel_exec_rec_t* rec);
bool keel_exec_freezable(const keel_exec_rec_t* rec);
keel_stack_t* keel_exec_stack(const keel_exec_rec_t* rec);
/* Tier 3 pin hooks: keep a task on its fixed-VA stack while stack pointers
 * may be observed by an external thread. */
void keel_coro_pin_freeze(void);
void keel_coro_unpin_freeze(void);
/* Tier 4 helpers: engine-resident wait state for stackless interop. */
keel_wait_op_t* keel_carrier_acquire_wait_op(bool* is_inline);
void keel_carrier_release_wait_op(keel_wait_op_t* op, bool is_inline);
keel_carrier_wait_node_t* keel_carrier_inline_wait_node(void);
bool keel_carrier_is_coroutine(void);
/* True only when the current task was spawned into freeze mode, so callers
 * can keep the ordinary stack-resident wait path at zero extra allocation. */
bool keel_carrier_may_freeze(void);
keel_coro_t* keel_exec_legacy_coro(keel_exec_rec_t* rec);
keel_exec_rec_t* keel_exec_from_legacy_coro(keel_coro_t* coro);
/* Returns true when the task has terminated, granting permission to dispose.
 * On a nonterminal return another worker may already have acquired the stack. */
void keel_carrier_warn_stall(uint64_t started_ns);
void keel_carrier_set_dispatch_context(keel_exec_rec_t* rec, void* worker, void* obs_task, void* obs_running);
void* keel_carrier_dispatch_worker(void);
void* keel_carrier_dispatch_obs_task(void);
void* keel_carrier_dispatch_obs_running(void);
bool keel_exec_dispatch(keel_exec_rec_t* rec, keel_machine_ctx_t* scheduler);
keel_exec_rec_t* keel_exec_create_thread(keel_coro_fn_t fn, void* arg);
void keel_exec_run_thread(keel_exec_rec_t* rec);
void keel_exec_dispose(keel_exec_rec_t* rec);

typedef enum {
    KEEL_CHAOS_SEED = 16,
    KEEL_CHAOS_SPAWN,
    KEEL_CHAOS_READY,
    KEEL_CHAOS_DISPATCH,
    KEEL_CHAOS_SUSPEND,
    KEEL_CHAOS_COMPLETE,
    KEEL_CHAOS_QUEUE_JITTER,
    KEEL_CHAOS_YIELD,
    KEEL_CHAOS_CANCEL,
    KEEL_CHAOS_QUOTA,
    KEEL_CHAOS_BUDGET,
    KEEL_CHAOS_LOCK,
} keel_chaos_event_t;

void keel_sim_chaos_trace(keel_sim_chaos_t* chaos, uint64_t event, uint64_t subject, uint64_t detail);
bool keel_sim_chaos_chance(keel_sim_chaos_t* chaos, uint32_t ppm);

/* Dispatch observations for deterministic race tests. Callbacks run with no
 * carrier locks held. AFTER_RETURN runs on the scheduler with its frame bound.
 * Only a running task may install or clear its own observer. */
typedef enum {
    KEEL_SWITCH_BEFORE_PARK,
    KEEL_SWITCH_AFTER_RETURN,
} keel_switch_stage_t;

typedef void (*keel_switch_observer_t)(void* arg, keel_switch_stage_t stage);
void keel_carrier_set_switch_observer(keel_switch_observer_t observer, void* arg);
keel_carrier_phase_t keel_carrier_waker_phase(keel_carrier_waker_t waker);

#ifdef __cplusplus
}
#endif
