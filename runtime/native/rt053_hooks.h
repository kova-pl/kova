#pragma once

#include "rt_resource_internal.h"

#ifdef __cplusplus
extern "C" {
#endif

/* Monotonic timestamps. Check both valid bits before computing a duration:
 * synchronous completion can skip T4 through T6. */
typedef enum {
    KOVA_T0_ARRIVAL, KOVA_T1_OBSERVED, KOVA_T2_SETTLED, KOVA_T3_RESULT,
    KOVA_T4_HANDOFF, KOVA_T5_TAKEN, KOVA_T6_DISPATCH, KOVA_T7_RESUMED
} kova_latency_stage_t;

typedef struct {
    uint64_t t[8];
    uint64_t task_id;
    uint64_t generation;
    uint32_t source;
    uint16_t owner;
    KOVA_RT_ATOMIC(uint8_t) valid_mask;
    uint8_t flags;
    uint64_t sequence;
} kova_latency_sample_t;
KOVA_RT_LAYOUT(kova_latency_sample_t, 96, 8);
KOVA_RT_OFFSET(kova_latency_sample_t, t, 0);
KOVA_RT_OFFSET(kova_latency_sample_t, task_id, 64);
KOVA_RT_OFFSET(kova_latency_sample_t, generation, 72);
KOVA_RT_OFFSET(kova_latency_sample_t, source, 80);
KOVA_RT_OFFSET(kova_latency_sample_t, owner, 84);
KOVA_RT_OFFSET(kova_latency_sample_t, valid_mask, 86);
KOVA_RT_OFFSET(kova_latency_sample_t, flags, 87);
KOVA_RT_OFFSET(kova_latency_sample_t, sequence, 88);

#ifdef KOVA_RT_TEST_HOOKS
typedef enum {
    RT053_H_ARM_CAS,
    RT053_H_CHANNEL_LINKED,
    RT053_H_CHANNEL_DELIVER,
    RT053_H_PENDING_RETURN,
    RT053_H_PRE_COMMIT,
    RT053_H_POST_COMMIT,
    RT053_H_OUTCOME_STORED,
    RT053_H_PRE_WAKE_CAS,
    RT053_H_POST_WAKE_CAS,
    RT053_H_CANCEL_LEASE,
    RT053_H_LEASE_RELEASE,
    RT053_H_PRE_PUBLISH,
    RT053_H_PRE_RECYCLE
} rt053_hook_t;

/* A hook under a channel lock may record progress but must never wait for
 * another participant that needs the lock. Install before starting workers. */
typedef void (*rt053_hook_fn)(rt053_hook_t point, void *task, uint64_t generation);
void rt053_test_hook(rt053_hook_t point, void *task, uint64_t generation);
#define RT053_HOOK(point, task, gen) rt053_test_hook((point), (task), (gen))
#else
#define RT053_HOOK(point, task, gen) ((void)0)
#endif

#ifdef __cplusplus
}
#endif
