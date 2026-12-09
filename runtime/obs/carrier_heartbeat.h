#ifndef KEEL_OBS_CARRIER_HEARTBEAT_H
#define KEEL_OBS_CARRIER_HEARTBEAT_H

#include "keel/runtime/rt_obs_stub.h"
#include <stdatomic.h>

typedef struct {
    uint64_t since;
    uint32_t site;
    uint32_t systemstack;
    uint32_t sites[4];
    uint32_t active;
} keel_heartbeat_snapshot_t;

static inline keel_heartbeat_snapshot_t keel_heartbeat_load(const keel_carrier_heartbeat_128b_t* slot) {
    keel_heartbeat_snapshot_t value = {
        .since = atomic_load_explicit(&slot->running_since_mono_ns, memory_order_relaxed),
        .site = atomic_load_explicit(&slot->last_site_id, memory_order_relaxed),
        .systemstack = atomic_load_explicit(&slot->in_systemstack, memory_order_relaxed),
        .active = atomic_load_explicit(&slot->active_state, memory_order_relaxed),
    };
    for (unsigned i = 0; i < 4; ++i)
        value.sites[i] = atomic_load_explicit(&slot->async_sites[i], memory_order_relaxed);
    return value;
}

void keel_heartbeat_attach(void);
void keel_heartbeat_detach(void);
keel_heartbeat_snapshot_t keel_heartbeat_enter(uint64_t now, uint32_t site, const uint32_t* sites);
void keel_heartbeat_leave(keel_heartbeat_snapshot_t previous);
void keel_heartbeat_sites(uint32_t site, const uint32_t* sites);
uint32_t keel_heartbeat_systemstack(uint32_t entering);

#endif
