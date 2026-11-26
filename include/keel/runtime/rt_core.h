#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef enum {
    KEEL_TRAP_ISOLATE_TASK = 0,
    KEEL_TRAP_POISON_AND_ABORT = 1,
} keel_trap_action_t;

typedef enum {
    KEEL_SHUTDOWN_CLOSE_ADMISSION = 1,
    KEEL_SHUTDOWN_CANCEL_DRAIN,
    KEEL_SHUTDOWN_FLUSH_TRACE,
    KEEL_SHUTDOWN_DESTROY_SERVICES,
    KEEL_SHUTDOWN_DESTROY_ROOT_MEM,
} keel_shutdown_phase_t;

typedef struct keel_domain keel_domain_t;
typedef void (*keel_shutdown_fn)(keel_domain_t*, keel_shutdown_phase_t, void*);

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
};

typedef struct {
    keel_domain_t* domain;
    int64_t deadline_ns;     // 0 = no deadline; monotonically tightened
    int64_t budget_limit;
    int64_t budget_used;
    uint64_t trace_span_id;
    bool budget_gate;       // Reserved for ABI compatibility.
} keel_task_scope_t;

void keel_domain_boot(keel_domain_t* dom, uint64_t domain_id, int64_t budget_bytes, uint64_t rng_seed);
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
void keel_rt_domain_shutdown(void);
void keel_ctx_push(uint64_t type_id, const void* ptr);
void keel_ctx_pop(uint64_t type_id);
const void* keel_ctx_get(uint64_t type_id);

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

#ifdef __cplusplus
}
#endif
