#ifndef KOVA_OBS_RUNTIME_HOOKS_H
#define KOVA_OBS_RUNTIME_HOOKS_H
#include <stdint.h>
#include <stdbool.h>
#include <stdatomic.h>

enum { OBS_LOCK_EMPTY, OBS_LOCK_FREE, OBS_LOCK_HELD, OBS_LOCK_UNKNOWN };
typedef struct {
    _Atomic uintptr_t key;
    _Atomic uint64_t version, resource_gen, hold_gen, owner_task, owner_incarnation, acquired_mono_ns;
    _Atomic uint32_t hold_site, state;
} obs_lock_cell_t;
typedef struct {
    uint64_t seq, mono_ns, resource_id, resource_gen, hold_gen, task_id, task_incarnation, wait_gen;
    uint32_t site_id;
    uint16_t action, flags;
    uint64_t observed_owner;
} obs_lock_lifecycle_t;
_Static_assert(sizeof(obs_lock_cell_t) == 64, "ownership cell");
_Static_assert(sizeof(obs_lock_lifecycle_t) == 80, "lock lifecycle");
uint64_t obs_next_incarnation(void);
void obs_meter_missing(uint64_t id, uint64_t gen);
#endif
