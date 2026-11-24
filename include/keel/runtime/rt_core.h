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

typedef struct {
    uint64_t domain_id;
    uint64_t rng_seed;
    int64_t root_budget_bytes;
    int64_t used_budget_bytes;
    bool accepting_tasks;
    int shutdown_phases[5];  // Records 5-phase reverse shutdown order
    int shutdown_count;
} keel_domain_t;

typedef struct {
    keel_domain_t* domain;
    int64_t deadline_ns;     // 0 = no deadline; monotonically tightened
    int64_t budget_limit;
    int64_t budget_used;
    uint64_t trace_span_id;
} keel_task_scope_t;

void keel_domain_boot(keel_domain_t* dom, uint64_t domain_id, int64_t budget_bytes, uint64_t rng_seed);
void keel_domain_shutdown(keel_domain_t* dom);

void keel_task_scope_init(keel_task_scope_t* scope, keel_domain_t* dom,
                          int64_t parent_deadline_ns, int64_t timeout_ns, int64_t budget_limit);
bool keel_task_budget_charge(keel_task_scope_t* scope, int64_t bytes);

void keel_rt_enter_shared_write_lock(void);
void keel_rt_exit_shared_write_lock(void);
keel_trap_action_t keel_rt_evaluate_trap(const char* kind, const char* msg);

#ifdef __cplusplus
}
#endif
