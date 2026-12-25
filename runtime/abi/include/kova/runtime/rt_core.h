#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
#include <atomic>
extern "C" {
#else
#include <stdatomic.h>
#endif

typedef enum {
    KEEL_TRAP_ISOLATE_TASK = 0,
    KEEL_TRAP_POISON_AND_ABORT = 1,
} keel_trap_action_t;

typedef enum {
    KEEL_CLEANUP_NORMAL = 0,
    KEEL_CLEANUP_ERROR = 1,
    KEEL_CLEANUP_TRAP = 2,
    KEEL_CLEANUP_CANCEL = 3,
} keel_cleanup_reason_t;

typedef enum {
    KEEL_CLEANUP_KIND_DEFER = 0,
    KEEL_CLEANUP_KIND_ERRDEFER = 1,
    KEEL_CLEANUP_KIND_USING = 2,
    KEEL_CLEANUP_KIND_TASK_SCOPE = 3,
    KEEL_CLEANUP_KIND_LOCK_POISON = 4,
    KEEL_CLEANUP_KIND_ISLAND_UNPIN = 5,
    KEEL_CLEANUP_KIND_EVIDENCE = 6,
} keel_cleanup_kind_t;

typedef void (*keel_cleanup_fn_t)(void* ctx, keel_cleanup_reason_t reason);

typedef struct keel_cleanup_node {
    struct keel_cleanup_node* prev;
    keel_cleanup_fn_t fn;
    void* ctx;
    uint32_t kind;
    uint32_t armed;
} keel_cleanup_node_t;

/* Nodes belong to the current execution and must stay live until detached.
 * Pop detaches the top node without running it. Unwind runs and detaches every
 * node above the saved mark, including nodes registered by a cleanup. */
void keel_cleanup_push(keel_cleanup_node_t* node, keel_cleanup_kind_t kind,
                       keel_cleanup_fn_t fn, void* ctx);
void keel_cleanup_pop(keel_cleanup_node_t* node);
void keel_cleanup_disarm(keel_cleanup_node_t* node);
keel_cleanup_node_t* keel_cleanup_top(void);
void keel_cleanup_unwind_to(keel_cleanup_node_t* target_top, keel_cleanup_reason_t reason);

typedef enum {
    KEEL_SLOT_DOMAIN,
    KEEL_SLOT_SCOPED,
} keel_slot_kind_t;

typedef enum {
    KEEL_SCOPED_SLOT_CAPABILITY,
    KEEL_SCOPED_SLOT_NET_EGRESS,
} keel_scoped_slot_id_t;

typedef struct keel_scoped_slot {
    keel_cleanup_node_t cleanup;
    keel_scoped_slot_id_t id;
    const void* value;
    void (*dispose)(struct keel_scoped_slot*);
} keel_scoped_slot_t;

/* A scoped binding follows the execution and is detached on unwind. The
 * storage and value must stay live until the binding is popped or unwound. */
void keel_scoped_slot_push(keel_scoped_slot_t* slot, keel_scoped_slot_id_t id,
                           const void* value, void (*dispose)(keel_scoped_slot_t*));
void keel_scoped_slot_pop(keel_scoped_slot_t* slot);
const void* keel_scoped_slot_current(keel_scoped_slot_id_t id);

enum {
    KEEL_CAP_FS_READ             = 1u << 0,
    KEEL_CAP_FS_WRITE            = 1u << 1,
    KEEL_CAP_NET_EGRESS          = 1u << 2,
    KEEL_CAP_NET_LISTEN          = 1u << 3,
    KEEL_CAP_SPAWN               = 1u << 4,
    KEEL_CAP_CLOCK               = 1u << 5,
    KEEL_CAP_ENV                 = 1u << 6,
    KEEL_CAP_UNRESTRICTED_EGRESS = 1u << 7,
};

typedef struct {
    uint64_t mask;
} keel_attenuation_cap_t;

#ifdef __cplusplus
static_assert(sizeof(keel_attenuation_cap_t) == 8, "keel_attenuation_cap_t must be 8 bytes");
#else
_Static_assert(sizeof(keel_attenuation_cap_t) == 8, "keel_attenuation_cap_t must be 8 bytes");
#endif

typedef struct {
    keel_scoped_slot_t slot;
    keel_attenuation_cap_t effective;
    keel_attenuation_cap_t previous;
} keel_cap_scope_t;

keel_attenuation_cap_t keel_cap_current(void);
keel_attenuation_cap_t keel_cap_intersect(keel_attenuation_cap_t captured, keel_attenuation_cap_t caller);
/* Capture at closure/spawn creation and push at entry. The snapshot retains
 * egress only if the current scope has unrestricted egress. */
keel_attenuation_cap_t keel_cap_snapshot(void);
/* Caller-owned storage allows stack binding with zero allocations. */
void keel_cap_scope_push(keel_cap_scope_t* scope, keel_attenuation_cap_t captured);
void keel_cap_scope_pop(keel_cap_scope_t* scope);
/* The returned token must be passed to the matching LIFO pop. */
keel_attenuation_cap_t keel_cap_push_attenuated(keel_attenuation_cap_t cap);
void keel_cap_pop(keel_attenuation_cap_t prev);
bool keel_cap_require(uint64_t bit);

typedef enum {
    KEEL_TRAP_KIND_RUNTIME = 0,
    KEEL_TRAP_KIND_QUOTA_EXCEEDED,
    KEEL_TRAP_KIND_BOUNDS_OUT_OF_RANGE,
    KEEL_TRAP_KIND_ARITHMETIC_OVERFLOW,
    KEEL_TRAP_KIND_DIV_BY_ZERO,
    KEEL_TRAP_KIND_POISONED_LOCK,
    KEEL_TRAP_KIND_REENTRANT_ITER,
    KEEL_TRAP_KIND_ISLAND_VIOLATION,
    KEEL_TRAP_KIND_EXPLICIT_PANIC,
} keel_trap_kind_t;

typedef struct {
    keel_trap_kind_t kind;
    const char* message;
    uintptr_t pcs[8];
    uint32_t pc_count;
    bool holding_shared_lock;
} keel_trap_info_t;

typedef enum {
    KEEL_TRAP_DECISION_ISOLATE_TASK = 0,
    KEEL_TRAP_DECISION_ABORT_PROCESS = 1,
    KEEL_TRAP_DECISION_POISON_AND_ABORT = 2,
} keel_trap_decision_t;

typedef keel_trap_decision_t (*keel_trap_decide_fn)(void* ctx, const keel_trap_info_t* info,
                                                   bool holding_shared_lock);

typedef struct keel_evidence_frame {
    struct keel_evidence_frame* prev;
    void* payload;
} keel_evidence_frame_t;

#if defined(__cplusplus)
static_assert(sizeof(keel_evidence_frame_t) == 16, "evidence frame ABI");
#else
_Static_assert(sizeof(keel_evidence_frame_t) == 16, "evidence frame ABI");
#endif

typedef struct {
    keel_trap_decide_fn decide;
    void* ctx;
} keel_error_manager_t;

typedef struct {
    uint64_t type_id;
    const void* value;
} keel_ctx_evidence_t;

/* The frame, cleanup node, and any referenced payload must outlive the
 * binding. Pop or unwind the frame before leaving its stack scope. */
void keel_evidence_mem_push(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup, void* mgr);
void keel_evidence_mem_pop(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup);
void keel_evidence_err_push(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup,
                            keel_error_manager_t* mgr);
void keel_evidence_err_pop(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup);
void keel_evidence_task_push(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup, void* mgr);
void keel_evidence_task_pop(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup);
void* keel_evidence_task_current(void);
void keel_evidence_ctx_push(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup,
                            keel_ctx_evidence_t* entry);
void keel_evidence_ctx_pop(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup);
const void* keel_evidence_manager_get(uint64_t slot);
/* Reserved source-site identities emitted for compiler-owned evidence. */
const void* keel_evidence_compiler_get(uint64_t site);

typedef enum {
    KEEL_SHUTDOWN_CLOSE_ADMISSION = 1,
    KEEL_SHUTDOWN_CANCEL_DRAIN,
    KEEL_SHUTDOWN_FLUSH_TRACE,
    KEEL_SHUTDOWN_DESTROY_SERVICES,
    KEEL_SHUTDOWN_DESTROY_ROOT_MEM,
} keel_shutdown_phase_t;

typedef struct keel_domain keel_domain_t;
typedef void (*keel_shutdown_fn)(keel_domain_t*, keel_shutdown_phase_t, void*);

typedef struct keel_budget_ledger {
    struct keel_budget_ledger* parent;
#ifdef __cplusplus
    std::atomic<int64_t> used;
    std::atomic<int64_t> direct_used;
#else
    _Atomic int64_t used;
    _Atomic int64_t direct_used;
#endif
    int64_t limit;
} keel_budget_ledger_t;

/* Limits are nonnegative (INT64_MAX is unbounded). Initialize before sharing,
 * and keep the parent chain alive and immutable until all charges are released.
 * Reserve all ancestors or roll back. Release at the original charge ledger. */
void keel_budget_ledger_init(keel_budget_ledger_t* ledger, keel_budget_ledger_t* parent, int64_t limit);
bool keel_budget_ledger_try_charge(keel_budget_ledger_t* ledger, int64_t bytes);
bool keel_budget_ledger_release(keel_budget_ledger_t* ledger, int64_t bytes);
int64_t keel_budget_ledger_used(const keel_budget_ledger_t* ledger);
/* Includes ancestor limits. Observations may include concurrent reservations. */
int64_t keel_budget_ledger_remaining(const keel_budget_ledger_t* ledger);

#define KEEL_DOMAIN_MAX_SHUTDOWN_HOOKS 16

struct keel_domain {
    uint64_t domain_id;
    uint64_t rng_seed;
    int64_t root_budget_bytes;
    int64_t used_budget_bytes;
    bool accepting_tasks;
    int shutdown_phases[5];  // Completed phases, in execution order.
    int shutdown_count;
    /* Runtime-private shutdown bookkeeping and callbacks. */
    bool shutdown_gate;    // Reserved for ABI compatibility.
    uint32_t budget_users;
    size_t shutdown_hook_count;
    struct {
        keel_shutdown_phase_t phase;
        keel_shutdown_fn fn;
        void* ctx;
    } shutdown_hooks[KEEL_DOMAIN_MAX_SHUTDOWN_HOOKS];
    /* DomainSlot set at boot, shared by executions in this domain. */
    keel_attenuation_cap_t capability_ceiling;
    keel_budget_ledger_t budget_ledger;
};

typedef struct {
    keel_domain_t* domain;
    int64_t deadline_ns;     // 0 = no deadline; monotonically tightened
    int64_t budget_limit;
    int64_t budget_used;
    uint64_t trace_span_id;
    bool budget_gate;       // Reserved for ABI compatibility.
    keel_budget_ledger_t budget_ledger;
} keel_task_scope_t;

void keel_domain_boot(keel_domain_t* dom, uint64_t domain_id, int64_t budget_bytes, uint64_t rng_seed);
void keel_domain_boot_with_cap(keel_domain_t* dom, uint64_t domain_id, int64_t budget_bytes,
                               uint64_t rng_seed, keel_attenuation_cap_t ceiling);
/* Register before shutdown. Hooks in a phase run in registration order. The
 * first shutdown caller executes the hooks. Reentrant calls return immediately. */
bool keel_domain_on_shutdown(keel_domain_t* dom, keel_shutdown_phase_t phase,
                             keel_shutdown_fn fn, void* ctx);
void keel_domain_shutdown(keel_domain_t* dom);
bool keel_domain_accepts_tasks(const keel_domain_t* dom);
int64_t keel_domain_budget_used(const keel_domain_t* dom);

void keel_task_scope_init(keel_task_scope_t* scope, keel_domain_t* dom,
                          int64_t parent_deadline_ns, int64_t timeout_ns, int64_t budget_limit);
bool keel_task_budget_charge(keel_task_scope_t* scope, int64_t bytes);
/* Release bytes previously charged to this scope. */
bool keel_task_budget_release(keel_task_scope_t* scope, int64_t bytes);

typedef struct {
    char kind[48];
    char message[256];
    uint64_t domain_id;
    uint64_t thread_id;  /* OS thread identity when available. */
    uint64_t task_id;    /* Zero when no task ID is available. */
    uint64_t timestamp_ns;
    keel_trap_kind_t trap_kind;
    uint32_t pc_count;   /* Zero for a message-only fatal record. */
    uintptr_t pcs[8];
    bool holding_shared_lock;
} keel_fatal_packet_t;

/* First writer wins. Text is copied into bounded static storage. The returned
 * packet is immutable until reset, which requires all readers/writers to stop. */
bool keel_rt_record_fatal_packet(const char* kind, const char* message,
                                 uint64_t domain_id, uint64_t task_id);
const keel_fatal_packet_t* keel_rt_get_fatal_packet(void);
/* The packet owner calls this after writing the diagnostic. */
void keel_rt_mark_fatal_emitted(void);
/* Returns false on reentry by the owner or after the bounded wait expires. */
bool keel_rt_wait_fatal_emitted(void);
void keel_rt_reset_fatal_packet_for_test(void);

void keel_rt_domain_boot(void);
#if !defined(KEEL_WASM_MINIMAL)
/* Register at startup after boot, before launching workers. */
bool keel_rt_on_flush(keel_shutdown_fn fn, void* ctx);
#endif
void keel_rt_domain_shutdown(void);

void keel_rt_enter_shared_write_lock(void);
void keel_rt_exit_shared_write_lock(void);
keel_trap_action_t keel_rt_evaluate_trap(const char* kind, const char* msg);

/* ============================================================
 * ErrorManager trap isolation (`.IsolateTask` vs `.PoisonAndAbort`)
 * ============================================================ */

/* Consulted with the running task's shared-write-lock depth. Returning
 * KEEL_TRAP_ISOLATE_TASK unwinds to the enclosing isolation boundary when the
 * task holds no shared write lock; the abort action is always fatal. */
typedef int64_t (*keel_trap_handler_fn)(void* ctx, const char* kind, const char* msg,
                                        int64_t holding_shared_lock);
typedef int64_t (*keel_isolated_fn)(void* arg);

/* Returns true and initializes result_out on success. On a recovered trap,
 * returns false and writes trap_out. Its message belongs to this execution
 * until the next trap or execution teardown. An active evidence policy takes
 * precedence over decide, which must not suspend. Outputs may be NULL.
 * The stack between fn and a trap must permit non-local jumps. */
bool keel_rt_isolate_call(keel_isolated_fn fn, void* arg,
                          keel_trap_decide_fn decide, void* decide_ctx,
                          int64_t* result_out, keel_trap_info_t* trap_out);

/* Native boundary for callbacks that require language unwinding. After Keel
 * trap cleanup, unwind must throw and fn must catch the exception before
 * returning. During this unwinding, keel_cleanup_pop accepts each detached
 * node address once without accessing its storage. If tracking runs out of
 * memory, the runtime finishes the cleanup callbacks and reports a fatal
 * runtime trap. Returns false if the boundary handled a trap. */
typedef void (*keel_trap_unwind_fn)(void);
bool keel_rt_isolate_call_unwind(keel_isolated_fn fn, void* arg, keel_trap_unwind_fn unwind);

void keel_trap_with_kind(keel_trap_kind_t kind, const char* msg);
void keel_trap_rethrow(const keel_trap_info_t* info);

/* FFI export trap boundary: masks any enclosing Kova isolation frame,
 * ErrorManager handler, and outer cleanup chain across external C/C++ frames.
 * Caller passes a 3-pointer stack guard buffer to enter/exit. */
typedef struct kova_ffi_trap_guard {
    void* saved_isolation_top;
    void* saved_err_top;
    void* saved_cleanup_floor;
} kova_ffi_trap_guard_t;
void kova_rt_ffi_trap_enter(void* guard);
void kova_rt_ffi_trap_exit(void* guard);

/* Runs fn(arg) under an active ErrorManager trap boundary. If fn traps:
 * - on_trap (or the innermost keel_err_mgr_push handler) decides the action.
 * - KEEL_TRAP_ISOLATE_TASK with holding_lock == 0 unwinds cleanly, restores
 *   the coroutine/thread mem and ctx scope depths saved at entry, records the
 *   message for keel_rt_last_trap_message(), and returns 0 with *trapped_out=1.
 * - KEEL_TRAP_POISON_AND_ABORT or holding_lock > 0 records the fatal packet
 *   and exits 101.
 * Boundaries nest; the innermost one catches the trap. */
int64_t keel_rt_trap_try_call(keel_isolated_fn fn, void* arg,
                              keel_trap_handler_fn on_trap, void* handler_ctx,
                              int64_t* trapped_out);
/* Thread/coroutine-local scoped ErrorManager push/pop for `with (err: ...)`.
 * Handlers installed here take precedence over the try_call handler. */
void keel_err_mgr_push(keel_trap_handler_fn on_trap, void* ctx);
void keel_err_mgr_pop(void);
/* Message of the most recent isolated trap on this execution, or "". */
const char* keel_rt_last_trap_message(void);
/* Number of live custom MemManager descriptors (diagnostics and leak tests). */
size_t keel_custom_mem_mgr_live_count(void);

/* ============================================================
 * Custom MemManager hook ABI
 * ============================================================ */

typedef void* (*keel_custom_alloc_fn)(void* state, int64_t size, int64_t align);
typedef void (*keel_custom_destroy_fn)(void* state);
typedef int64_t (*keel_custom_used_fn)(void* state);

/* Registers a user-owned MemManager and returns a tagged handle suitable for
 * keel_mem_push / `with (mem: ...)`. The runtime never frees `state`; it calls
 * destroy_fn exactly once from keel_custom_mem_mgr_destroy (or
 * keel_arena_destroy on the handle). alloc_fn must return 16-byte-aligned
 * storage for `align == 16` and NULL when the quota is exhausted. */
int64_t keel_custom_mem_mgr_create(void* state, keel_custom_alloc_fn alloc_fn,
                                   keel_custom_destroy_fn destroy_fn,
                                   keel_custom_used_fn used_fn);
void keel_custom_mem_mgr_destroy(int64_t handle);
int64_t keel_custom_mem_mgr_used(int64_t handle);
int64_t keel_scope_arena_mem_handle_create(void* state, keel_custom_alloc_fn alloc_fn,
                                           keel_custom_destroy_fn destroy_fn,
                                           keel_custom_used_fn used_fn);
void keel_scope_arena_mem_handle_destroy(int64_t handle);

#ifdef __cplusplus
}
#endif
