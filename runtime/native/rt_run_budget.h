#pragma once

#include "rt_execution_facts.h"
#include "rt_sched_fair.h"

#ifdef __cplusplus
extern "C" {
#endif

enum {
    KOVA_RUN_INITIAL_FUEL = 128,
    KOVA_RUN_CLOCK_INTERVAL = 16,
    KOVA_TCP_TURN_BYTES = 65536,
    KOVA_TCP_TURN_CALLS = 8,
    KOVA_TCP_TURN_NS = 20000
};

typedef struct {
    void *task;
    kova_run_lease_t *lease;
    KovaExecutionMeter *meter;
    uint64_t wall_end_ns;
    uint64_t cpu_start_ns;
    uint64_t cpu_limit_ns;
    uint64_t next_clock_check_ns;
    uint32_t fuel;
    uint16_t clock_countdown;
    uint8_t level;
    uint8_t flags;
} kova_run_budget_t;
KOVA_RT_LAYOUT(kova_run_budget_t, 64, 8);
KOVA_RT_OFFSET(kova_run_budget_t, task, 0);
KOVA_RT_OFFSET(kova_run_budget_t, lease, 8);
KOVA_RT_OFFSET(kova_run_budget_t, meter, 16);
KOVA_RT_OFFSET(kova_run_budget_t, wall_end_ns, 24);
KOVA_RT_OFFSET(kova_run_budget_t, cpu_start_ns, 32);
KOVA_RT_OFFSET(kova_run_budget_t, cpu_limit_ns, 40);
KOVA_RT_OFFSET(kova_run_budget_t, next_clock_check_ns, 48);
KOVA_RT_OFFSET(kova_run_budget_t, fuel, 56);
KOVA_RT_OFFSET(kova_run_budget_t, clock_countdown, 60);
KOVA_RT_OFFSET(kova_run_budget_t, level, 62);
KOVA_RT_OFFSET(kova_run_budget_t, flags, 63);

/* Unsafe suspension latches the request until the next safe boundary.
 * This budget is independent of the task's hard poll counter. */
bool kova_run_budget_slow(kova_run_budget_t *budget, uint32_t caps);
bool kova_io_slice_due(kova_run_budget_t *budget, uint64_t started_ns);

static inline bool
kova_run_budget_due(kova_run_budget_t *b,
                    uint32_t cost,
                    uint32_t caps)
{
    if (!b)
        return false;

    if (cost >= b->fuel) {
        b->fuel = 0;
        return kova_run_budget_slow(b, caps);
    }

    b->fuel -= cost;

    if (b->clock_countdown <= 1u)
        return kova_run_budget_slow(b, caps);

    --b->clock_countdown;
    return false;
}

#ifdef __cplusplus
}
#endif
