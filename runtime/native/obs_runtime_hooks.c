#include "obs_runtime_hooks.h"

uint64_t obs_next_incarnation(void) {
    static _Atomic uint64_t next = 1;
    return atomic_fetch_add_explicit(&next, 1, memory_order_relaxed);
}

#include <kova/runtime/kova_obs_v3.h>
extern uint64_t keel_monotonic_now_ns(void);
extern bool kova_obs_active(void);
extern void kova_obs_runtime_write_at(uint64_t, uintptr_t, uintptr_t, uintptr_t);
#if !defined(_WIN32)
#pragma weak kova_obs_runtime_write_at
#endif

static void obs_write(uint64_t now, kova_obs_record_t record, const obs_identity_v3_t* id,
                      const obs_extension_v3_t* ext) {
#if !defined(_WIN32)
    if (!kova_obs_runtime_write_at) return; // bootstrap without Kova runtime
#endif
    kova_obs_runtime_write_at(now, (uintptr_t)&record, (uintptr_t)id, (uintptr_t)ext);
}

void obs_meter_missing(uint64_t id, uint64_t gen) {
    if (!kova_obs_active()) return;
    obs_identity_v3_t identity = {.task_id64=id, .incarnation=gen};
    obs_write(keel_monotonic_now_ns(), (kova_obs_record_t){.event_kind=0x100f}, &identity, NULL);
}
