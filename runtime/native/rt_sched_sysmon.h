#pragma once

#include "rt_sched_internal.h"

enum { KOVA_CARRIER_IDLE, KOVA_CARRIER_RUNNING, KOVA_CARRIER_BLOCKED };
enum { KOVA_SPARE_CAP = 4 };

typedef struct {
    _Atomic uint64_t generation, dispatch_started_ns, last_progress_ns;
    _Atomic uint32_t blocking_depth, execution_state;
} kova_carrier_progress_t;

struct keel_sched_sysmon {
    ready_sched_t* sched;
    uint32_t limit;
    kova_carrier_progress_t carriers[];
};

void kova_sched_blocking_enter(void);
void kova_sched_blocking_leave(void);
