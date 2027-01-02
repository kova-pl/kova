#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Immutable input and scalar snapshots only. Native atomics stay private. */
#ifdef __cplusplus
#define KOVA_RG_ASSERT static_assert
#define KOVA_RG_ALIGNOF alignof
#else
#define KOVA_RG_ASSERT _Static_assert
#define KOVA_RG_ALIGNOF _Alignof
#endif
#define KOVA_RG_LAYOUT(type, bytes, alignment) \
    KOVA_RG_ASSERT(sizeof(type) == (bytes), #type " size"); \
    KOVA_RG_ASSERT(KOVA_RG_ALIGNOF(type) == (alignment), #type " alignment")
#define KOVA_RG_OFFSET(type, field, offset) \
    KOVA_RG_ASSERT(offsetof(type, field) == (offset), #type "." #field)

typedef struct {
    uint32_t weight;
    uint32_t max_parallelism;
    uint64_t cpu_rate_ns;
    uint64_t cpu_burst_ns;
    uint64_t deadline_rate_ns;
    uint64_t io_bytes_per_sec;
    uint64_t io_ops_per_sec;
    uint32_t cleanup_bps;
    uint32_t flags;
} kova_resource_group_config_t;
KOVA_RG_LAYOUT(kova_resource_group_config_t, 56, 8);
KOVA_RG_OFFSET(kova_resource_group_config_t, weight, 0);
KOVA_RG_OFFSET(kova_resource_group_config_t, max_parallelism, 4);
KOVA_RG_OFFSET(kova_resource_group_config_t, cpu_rate_ns, 8);
KOVA_RG_OFFSET(kova_resource_group_config_t, cpu_burst_ns, 16);
KOVA_RG_OFFSET(kova_resource_group_config_t, deadline_rate_ns, 24);
KOVA_RG_OFFSET(kova_resource_group_config_t, io_bytes_per_sec, 32);
KOVA_RG_OFFSET(kova_resource_group_config_t, io_ops_per_sec, 40);
KOVA_RG_OFFSET(kova_resource_group_config_t, cleanup_bps, 48);
KOVA_RG_OFFSET(kova_resource_group_config_t, flags, 52);

typedef struct {
    uint64_t id;
    uint64_t generation;
} kova_resource_group_handle_t;
KOVA_RG_LAYOUT(kova_resource_group_handle_t, 16, 8);
KOVA_RG_OFFSET(kova_resource_group_handle_t, id, 0);
KOVA_RG_OFFSET(kova_resource_group_handle_t, generation, 8);

typedef struct {
    uint64_t id;
    uint64_t generation;
    uint64_t running;
    uint64_t runnable;
    uint64_t parked;
    uint64_t cpu_ns;
    uint64_t cleanup_cpu_ns;
    uint64_t frame_bytes_live;
    uint64_t physical_committed;
    uint64_t retained_cache;
    uint64_t inflight_io;
    uint64_t pending_reclaim;
} kova_resource_group_snapshot_t;
KOVA_RG_LAYOUT(kova_resource_group_snapshot_t, 96, 8);
KOVA_RG_OFFSET(kova_resource_group_snapshot_t, id, 0);
KOVA_RG_OFFSET(kova_resource_group_snapshot_t, generation, 8);
KOVA_RG_OFFSET(kova_resource_group_snapshot_t, running, 16);
KOVA_RG_OFFSET(kova_resource_group_snapshot_t, runnable, 24);
KOVA_RG_OFFSET(kova_resource_group_snapshot_t, parked, 32);
KOVA_RG_OFFSET(kova_resource_group_snapshot_t, cpu_ns, 40);
KOVA_RG_OFFSET(kova_resource_group_snapshot_t, cleanup_cpu_ns, 48);
KOVA_RG_OFFSET(kova_resource_group_snapshot_t, frame_bytes_live, 56);
KOVA_RG_OFFSET(kova_resource_group_snapshot_t, physical_committed, 64);
KOVA_RG_OFFSET(kova_resource_group_snapshot_t, retained_cache, 72);
KOVA_RG_OFFSET(kova_resource_group_snapshot_t, inflight_io, 80);
KOVA_RG_OFFSET(kova_resource_group_snapshot_t, pending_reclaim, 88);

#undef KOVA_RG_OFFSET
#undef KOVA_RG_LAYOUT
#undef KOVA_RG_ALIGNOF
#undef KOVA_RG_ASSERT

/* All lookups validate both handle words under the registry guard. */
int32_t kova_rg_create(
    void *scheduler,
    uint64_t parent_id,
    uint64_t parent_generation,
    const void *config,
    void *out_handle);

bool kova_rg_retain(uint64_t id, uint64_t generation);
void kova_rg_release(uint64_t id, uint64_t generation);

int32_t kova_rg_close(uint64_t id, uint64_t generation);

bool kova_rg_snapshot(
    uint64_t id, uint64_t generation, void *out);

#ifdef __cplusplus
}
#endif
