#pragma once

#include "rt_sched_fair.h"
#include "kova/runtime/rt_internal.h"

enum {
    KOVA_CPU_BASE_NS = 50000,
    KOVA_CPU_MIN_NS = 2000,
    KOVA_CPU_MAX_NS = 100000,
    KOVA_CPU_CLEANUP_NS = 10000,
    KOVA_CPU_PERIOD_NS = 1000000000,
    KOVA_CREDIT_COMPENSATION = 1u << 1,
    KOVA_CREDIT_EMERGENCY = 1u << 2
};

typedef enum {
    KOVA_CPU_ORDINARY, KOVA_CPU_CLEANUP, KOVA_CPU_DEADLINE
} kova_cpu_lane_t;

typedef struct {
    uint64_t cpu_reserved_ns, cpu_actual_ns, cpu_overshoot_ns, cpu_refunded_ns;
    uint64_t emergency_cpu_ns, compensation_cpu_ns; /* subset of cpu_actual_ns */
    uint64_t throttle_count, throttle_ns, throttle_start_ns;
    bool throttled;
} kova_credit_stats_t;

/* One gate (cpu.gate) covers all three buckets, counters and admission.
 * cpu_debt_ns is the live debt_ns of the corresponding authority. */
struct kova_group_shared {
    kova_cpu_authority_t cpu;
    kova_cpu_authority_t cleanup;
    kova_cpu_authority_t deadline;
    kova_credit_stats_t stats[3];
    uint32_t active_running; /* One slot per lease, even for a dual debit. */
    uint64_t next_lease_id;
    uint64_t cleanup_rate_ns, cleanup_burst_ns;
    uint64_t live_tasks, cleanup_tasks, cleanup_slots;
    uint64_t conservative_wall_samples;
};

bool kova_credit_init(kova_resource_group_t *group, kova_group_shared_t *shared,
                      uint64_t now_ns);
void kova_credit_destroy(kova_resource_group_t *group);

/* Caller owns a live group reference. A successful grant transfers a separate
 * reference to the single dispatch owner. Never copy or requeue a live lease. */
bool kova_credit_reserve(kova_resource_group_t *group, kova_cpu_lane_t lane,
                         uint64_t quantum_ns, uint64_t now_ns, kova_run_lease_t *out);
bool kova_credit_emergency(kova_resource_group_t *group, uint64_t now_ns, kova_run_lease_t *out);
void kova_sched_cleanup_scope(keel_coro_fn_t fn, void *arg);
void kova_sched_renew_expired_lease(void);
void kova_credit_settle(kova_run_lease_t *lease, uint64_t now_ns, uint64_t actual_ns);

/* Native admission uses the scheduler's existing two-phase spawn protocol.
 * The caller holds a live group until prepare returns. Child spawns inherit
 * this owner, including on a compensation carrier. */
keel_spawn_err_t kova_sched_prepare_group(keel_ws_sched_t *ws, keel_local_sched_t *local,
    kova_resource_group_t *group, uint8_t lane, keel_coro_fn_t fn, void *arg, void **reservation);
bool kova_credit_cleanup_ready(kova_resource_group_t *group);
bool kova_credit_admit(ready_task_t *task, kova_resource_group_t *group);
void kova_credit_retire(ready_task_t *task, bool completed);
uint64_t kova_credit_thread_cpu_ns(void);


/* The aligned pool allocation includes a parallel array after the sealed
 * worker records. Only logical workers own counters, never physical spares. */
typedef struct {
    KOVA_RT_CACHELINE KOVA_RT_ATOMIC(uint64_t) runnable;
} kova_credit_worker_t;

void kova_credit_worker_init(ws_worker_t *worker);
void kova_credit_worker_destroy(ws_worker_t *worker);
void kova_credit_publish(ready_task_t *task);
void kova_credit_taken(ready_task_t *task);
bool kova_credit_pending(ws_worker_t *worker);
bool kova_sched_dispatch_spare(ws_worker_t *physical, ready_task_t *task);
