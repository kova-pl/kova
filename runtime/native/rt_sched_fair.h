#pragma once

#include "rt_resource_internal.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef struct ready_task ready_task_t;
typedef struct ws_worker ws_worker_t;

typedef struct {
    void *head;
    void *tail;
} kova_sched_fifo_t;
KOVA_RT_LAYOUT(kova_sched_fifo_t, 16, 8);
KOVA_RT_OFFSET(kova_sched_fifo_t, head, 0);
KOVA_RT_OFFSET(kova_sched_fifo_t, tail, 8);

typedef struct {
    void *entries;
    uint32_t size;
    uint32_t capacity;
} kova_sched_heap_t;
KOVA_RT_LAYOUT(kova_sched_heap_t, 16, 8);
KOVA_RT_OFFSET(kova_sched_heap_t, entries, 0);
KOVA_RT_OFFSET(kova_sched_heap_t, size, 8);
KOVA_RT_OFFSET(kova_sched_heap_t, capacity, 12);

struct kova_worker_group_state {
    KOVA_RT_CACHELINE uint64_t vruntime;
    int64_t cpu_credit_ns;
    int64_t io_byte_credit;
    int64_t io_op_credit;
    uint64_t last_run_ns;
    uint64_t oldest_background_ns;
    kova_resource_group_t *group;
    uint32_t active_heap_index;
    uint16_t worker_index;
    uint16_t flags;

    KOVA_RT_CACHELINE kova_sched_fifo_t priority[3];/*  64 */
    kova_sched_fifo_t cleanup;

    KOVA_RT_CACHELINE kova_sched_heap_t deadline;
    int64_t priority_deficit[3];
    int64_t cleanup_deficit_ns;
    int64_t deadline_credit_ns;
    uint64_t lifo_started_ns;

    KOVA_RT_CACHELINE void *lifo;
    uint64_t runnable_count;
    uint64_t lease_id;
    uint64_t enqueue_sequence;
    uint64_t observed_generation;
    uint64_t next_refill_ns;
    uint64_t reserved[2];
};
KOVA_RT_LAYOUT(kova_worker_group_state_t, 256, 64);
KOVA_RT_OFFSET(kova_worker_group_state_t, vruntime, 0);
KOVA_RT_OFFSET(kova_worker_group_state_t, cpu_credit_ns, 8);
KOVA_RT_OFFSET(kova_worker_group_state_t, io_byte_credit, 16);
KOVA_RT_OFFSET(kova_worker_group_state_t, io_op_credit, 24);
KOVA_RT_OFFSET(kova_worker_group_state_t, last_run_ns, 32);
KOVA_RT_OFFSET(kova_worker_group_state_t, oldest_background_ns, 40);
KOVA_RT_OFFSET(kova_worker_group_state_t, group, 48);
KOVA_RT_OFFSET(kova_worker_group_state_t, active_heap_index, 56);
KOVA_RT_OFFSET(kova_worker_group_state_t, worker_index, 60);
KOVA_RT_OFFSET(kova_worker_group_state_t, flags, 62);
KOVA_RT_OFFSET(kova_worker_group_state_t, priority, 64);
KOVA_RT_OFFSET(kova_worker_group_state_t, cleanup, 112);
KOVA_RT_OFFSET(kova_worker_group_state_t, deadline, 128);
KOVA_RT_OFFSET(kova_worker_group_state_t, priority_deficit, 144);
KOVA_RT_OFFSET(kova_worker_group_state_t, cleanup_deficit_ns, 168);
KOVA_RT_OFFSET(kova_worker_group_state_t, deadline_credit_ns, 176);
KOVA_RT_OFFSET(kova_worker_group_state_t, lifo_started_ns, 184);
KOVA_RT_OFFSET(kova_worker_group_state_t, lifo, 192);
KOVA_RT_OFFSET(kova_worker_group_state_t, runnable_count, 200);
KOVA_RT_OFFSET(kova_worker_group_state_t, lease_id, 208);
KOVA_RT_OFFSET(kova_worker_group_state_t, enqueue_sequence, 216);
KOVA_RT_OFFSET(kova_worker_group_state_t, observed_generation, 224);
KOVA_RT_OFFSET(kova_worker_group_state_t, next_refill_ns, 232);
KOVA_RT_OFFSET(kova_worker_group_state_t, reserved, 240);

/* Grant under the authority gate, then settle once on dispatch exit.
 * A steal transfers queue ownership only, never a live grant. */
typedef struct {
    KOVA_RT_CACHELINE keel_lightlock_t gate;
    uint64_t last_refill_ns;
    uint64_t refill_remainder;
    uint64_t available_ns;
    uint64_t outstanding_ns;
    uint64_t debt_ns;
    uint32_t running;
    uint32_t flags;
} kova_cpu_authority_t;
KOVA_RT_LAYOUT(kova_cpu_authority_t, 64, 64);
KOVA_RT_OFFSET(kova_cpu_authority_t, gate, 0);
KOVA_RT_OFFSET(kova_cpu_authority_t, last_refill_ns, 8);
KOVA_RT_OFFSET(kova_cpu_authority_t, refill_remainder, 16);
KOVA_RT_OFFSET(kova_cpu_authority_t, available_ns, 24);
KOVA_RT_OFFSET(kova_cpu_authority_t, outstanding_ns, 32);
KOVA_RT_OFFSET(kova_cpu_authority_t, debt_ns, 40);
KOVA_RT_OFFSET(kova_cpu_authority_t, running, 48);
KOVA_RT_OFFSET(kova_cpu_authority_t, flags, 52);

typedef struct {
    kova_resource_group_t *group;
    uint64_t group_generation;
    uint64_t lease_id;
    uint64_t reserved_cpu_ns;
    uint64_t start_wall_ns;
    uint64_t start_cpu_ns;
    uint64_t dispatch_limit_ns;
    uint32_t lane;
    uint32_t flags;
} kova_run_lease_t;
KOVA_RT_LAYOUT(kova_run_lease_t, 64, 8);
KOVA_RT_OFFSET(kova_run_lease_t, group, 0);
KOVA_RT_OFFSET(kova_run_lease_t, group_generation, 8);
KOVA_RT_OFFSET(kova_run_lease_t, lease_id, 16);
KOVA_RT_OFFSET(kova_run_lease_t, reserved_cpu_ns, 24);
KOVA_RT_OFFSET(kova_run_lease_t, start_wall_ns, 32);
KOVA_RT_OFFSET(kova_run_lease_t, start_cpu_ns, 40);
KOVA_RT_OFFSET(kova_run_lease_t, dispatch_limit_ns, 48);
KOVA_RT_OFFSET(kova_run_lease_t, lane, 56);
KOVA_RT_OFFSET(kova_run_lease_t, flags, 60);

bool kova_fair_ingest(
    ws_worker_t *worker,
    ready_task_t *item,
    uint64_t now_ns);

ready_task_t *kova_fair_take(
    ws_worker_t *worker,
    uint64_t now_ns,
    kova_run_lease_t *lease);

void kova_fair_settle(
    ws_worker_t *worker,
    kova_run_lease_t *lease,
    uint64_t end_wall_ns,
    uint64_t end_cpu_ns);

uint64_t kova_fair_next_refill(
    ws_worker_t *worker,
    uint64_t now_ns);

#ifdef __cplusplus
}
#endif
