#pragma once

#include <stdint.h>
#include "rt_execution_facts.h"

/* Optional companion to the frozen submit view. Borrow only inside
 * choose_target. NULL for unmetered tasks or decisions without a task.
 * Capabilities describe the last checkpoint and confer no authority. */
const KovaExecutionFactsViewV1* kova_sched_policy_facts(void);

struct keel_sl_task_layout;
void kova_sched_edf_retire(struct keel_sl_task_layout* task);

#define KEEL_SCHED_POLICY_ABI_VERSION 1u

/* Borrowed, immutable snapshots valid only for the duration of the callback.
 * Worker ids are zero-based. UINT32_MAX requests the default decision. */
typedef struct keel_sched_submit_view {
    uint32_t worker_count, default_target;
    uint64_t sched_deadline_ns;
    uint8_t sched_priority, sched_flags;
    uint8_t reserved[6];
} keel_sched_submit_view_t;

typedef struct keel_sched_steal_view {
    uint32_t worker_count, thief, default_victim, attempt;
} keel_sched_steal_view_t;

typedef struct keel_sched_batch_view {
    uint32_t worker_count, worker, available, default_limit;
} keel_sched_batch_view_t;

/* Register once before startup. Callbacks must not block, suspend, allocate
 * or submit recursively. Preferences cannot override affinity or admission.
 * Destroy the context only after workers and compensators have joined. */
typedef struct keel_sched_policy {
    uint32_t abi_version;
    uint32_t struct_size;
    uint64_t flags;
    void* context;
    uint32_t (*choose_target)(void* context, const keel_sched_submit_view_t* view);
    uint32_t (*choose_victim)(void* context, const keel_sched_steal_view_t* view);
    uint32_t (*batch_limit)(void* context, const keel_sched_batch_view_t* view);
    void (*destroy_context)(void* context);
} keel_sched_policy_t;
