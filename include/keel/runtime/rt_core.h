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

#ifdef __cplusplus
}
#endif
