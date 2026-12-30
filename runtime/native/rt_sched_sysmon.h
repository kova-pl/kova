#pragma once

#include "rt_sched_internal.h"

enum { KOVA_CARRIER_IDLE, KOVA_CARRIER_RUNNING, KOVA_CARRIER_BLOCKED };
enum { KOVA_SPARE_CAP = 4, KOVA_SAMPLE_NS = 1000000, KOVA_STALL_NS = 5000000 };

typedef struct {
    _Atomic uint64_t generation, dispatch_started_ns, last_progress_ns;
    _Atomic uint32_t blocking_depth, execution_state;
    /* Only the monitor writes the sampling history and eligibility. */
    uint64_t previous;
    _Atomic uint64_t eligible;
} kova_carrier_progress_t;

typedef struct {
    keel_sched_sysmon_t* monitor;
    keel_os_thread_t thread;
    size_t cursor;
    bool started;
    atomic_bool finished;
    kova_carrier_progress_t progress;
    /* Only the owning spare binds, retires and counts its physical pins. */
    ws_worker_t* physical;
    size_t pin_count;
    keel_task_envelope_64b_t* dispatch_envelope;
    bool dispatch_pinned;
} kova_spare_t;

struct keel_sched_sysmon {
    ready_sched_t* sched;
    uint32_t limit;
    keel_os_thread_t thread;
    kova_sched_park_t park;
    atomic_bool stopping;
    atomic_uint active, peak;
    _Atomic uint64_t marked, suspected;
    kova_spare_t spares[KOVA_SPARE_CAP];
    kova_carrier_progress_t carriers[];
};

void kova_sched_blocking_enter(void);
void kova_sched_blocking_leave(void);
bool kova_sched_edf_pending(ws_worker_t* worker);
uint32_t kova_sched_deque_depth(uintptr_t deque);
void kova_sched_compensate(void* arg);
extern KEEL_THREAD_LOCAL kova_spare_t* kova_running_spare;
