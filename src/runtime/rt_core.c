#include "keel/runtime/rt_core.h"

#include <stdatomic.h>
#include <stdio.h>
#include <string.h>
#include <time.h>

static _Thread_local int g_shared_write_lock_depth = 0;

static int64_t monotonic_now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 1000000000LL + (int64_t)ts.tv_nsec;
}

void keel_domain_boot(keel_domain_t* dom, uint64_t domain_id, int64_t budget_bytes, uint64_t rng_seed) {
    memset(dom, 0, sizeof(*dom));
    dom->domain_id = domain_id;
    dom->rng_seed = rng_seed ? rng_seed : 0x517CC1B727220A95ULL;
    dom->root_budget_bytes = budget_bytes;
    dom->accepting_tasks = true;
}

void keel_domain_shutdown(keel_domain_t* dom) {
    if (!dom) return;
    dom->shutdown_count = 0;
    /* Phase 1: Stop accepting new tasks */
    dom->accepting_tasks = false;
    dom->shutdown_phases[dom->shutdown_count++] = 1;
    /* Phase 2: Cancel and drain TaskManager coroutines & in-flight I/O */
    dom->shutdown_phases[dom->shutdown_count++] = 2;
    /* Phase 3: Flush trace telemetry */
    dom->shutdown_phases[dom->shutdown_count++] = 3;
    /* Phase 4: Destroy io / clock / rng */
    dom->shutdown_phases[dom->shutdown_count++] = 4;
    /* Phase 5: Destroy root MemManager */
    dom->used_budget_bytes = 0;
    dom->shutdown_phases[dom->shutdown_count++] = 5;
}

void keel_task_scope_init(keel_task_scope_t* scope, keel_domain_t* dom,
                          int64_t parent_deadline_ns, int64_t timeout_ns, int64_t budget_limit) {
    memset(scope, 0, sizeof(*scope));
    scope->domain = dom;
    scope->budget_limit = budget_limit;
    if (timeout_ns > 0) {
        int64_t cand = monotonic_now_ns() + timeout_ns;
        scope->deadline_ns = (parent_deadline_ns > 0 && parent_deadline_ns < cand) ? parent_deadline_ns : cand;
    } else {
        scope->deadline_ns = parent_deadline_ns;
    }
}

bool keel_task_budget_charge(keel_task_scope_t* scope, int64_t bytes) {
    if (!scope || bytes <= 0) return true;
    if (scope->budget_limit > 0 && scope->budget_used + bytes > scope->budget_limit) {
        return false;
    }
    if (scope->domain && scope->domain->root_budget_bytes > 0 &&
        scope->domain->used_budget_bytes + bytes > scope->domain->root_budget_bytes) {
        return false;
    }
    scope->budget_used += bytes;
    if (scope->domain) scope->domain->used_budget_bytes += bytes;
    return true;
}

void keel_rt_enter_shared_write_lock(void) {
    ++g_shared_write_lock_depth;
}

void keel_rt_exit_shared_write_lock(void) {
    if (g_shared_write_lock_depth > 0) --g_shared_write_lock_depth;
}

keel_trap_action_t keel_rt_evaluate_trap(const char* kind, const char* msg) {
    (void)kind;
    (void)msg;
    if (g_shared_write_lock_depth > 0) {
        return KEEL_TRAP_POISON_AND_ABORT;
    }
    return KEEL_TRAP_ISOLATE_TASK;
}
