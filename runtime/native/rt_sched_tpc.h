#pragma once
#include "rt_sched_internal.h"
#include "rt_tpc_affinity.h"

typedef struct kova_tpc_group kova_tpc_group_t;

/* Startup waits for every carrier. shutdown is idempotent. The external
 * owner joins once and destroys only after all borrowers have returned. */
kova_tpc_group_t* kova_tpc_start(uint32_t count, uint32_t capacity, bool strict);
void kova_tpc_shutdown(kova_tpc_group_t* group);
bool kova_tpc_join(kova_tpc_group_t* group);
void kova_tpc_destroy(kova_tpc_group_t* group);
int64_t kova_tpc_current_id(void);
int32_t kova_tpc_cpu(kova_tpc_group_t* group, uint32_t id);
int32_t kova_tpc_affinity(kova_tpc_group_t* group, uint32_t id);
