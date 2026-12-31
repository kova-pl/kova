#pragma once

#include "rt053_hooks.h"
#include "rt_completion.h"

#ifdef __cplusplus
extern "C" {
#endif

/* Driver-controlled virtual time for deterministic service and latency tests. */
void rt053_clock_set(uint64_t now_ns);
uint64_t rt053_clock_now(void);
void rt053_stamp(kova_latency_sample_t *sample, kova_latency_stage_t stage);

/* Initialize unpublished caller-owned storage. No scheduler, reactor or
 * completion pool is needed to construct the record. */
void rt053_completion_init(kova_io_completion_t *record, uint64_t pool_generation,
                           uint64_t slot_generation, uint64_t wait_generation);

#ifdef KOVA_RT_TEST_HOOKS
void rt053_set_hook(rt053_hook_fn hook);
#endif

#ifdef __cplusplus
}
#endif
