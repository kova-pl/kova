#ifndef KOVA_OBS_SAFEPOINT_H
#define KOVA_OBS_SAFEPOINT_H

#include <kova/runtime/kova_exec_flags.h>
#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
extern thread_local kova_exec_flags_t kova_exec_worker_flags;
#else
extern _Thread_local kova_exec_flags_t kova_exec_worker_flags;
#endif

// Worker-owned. Other threads may only request bits while the worker is live.
static inline kova_exec_flags_t *kova_exec_current_flags(void) {
    return &kova_exec_worker_flags;
}
bool kova_exec_bind_worker(uint32_t worker_id);
void kova_obs_safepoint_slow_path(void);

static inline void kova_exec_safepoint_poll(void) {
    uint64_t bits = kova_exec_peek(kova_exec_current_flags());
#if defined(__GNUC__) || defined(__clang__)
    if (__builtin_expect(bits != 0, 0))
#else
    if (bits != 0)
#endif
        kova_obs_safepoint_slow_path();
}

#define KOVA_OBS_MAX_PRED 32u
#define KOVA_OBS_FIELD_ARG0 1u
#define KOVA_OBS_FIELD_ARG1 2u
#define KOVA_OBS_FIELD_TASK 4u

// Straight-line conjunction of masked equalities. No callbacks or pointers.
typedef struct kova_obs_pred {
    uint64_t field, mask, value;
} kova_obs_pred_t;

typedef struct kova_obs_probe_lease {
    uint64_t lease_id, site_mask, expires_mono_ns;
    uint64_t max_events, max_bytes, rate_limit_per_sec, allowed_field_mask;
    uint32_t pred_count;
    kova_obs_pred_t pred_vm[KOVA_OBS_MAX_PRED];
} kova_obs_probe_lease_t;

// Optional worker-local, nonblocking lease accounting. Cleared on detach.
typedef bool (*kova_obs_budget_hook_t)(uint64_t lease_id, uint32_t bytes);
void kova_obs_set_budget_hook(kova_obs_budget_hook_t hook);
struct kova_obs_record;
// One lease per bound worker. Site N uses bit N. Bytes include the whole slot.
// Only static loc_id, PROBE_HIT and the runtime timestamp are unconditional metadata.
uint64_t kova_obs_mono_ns(void);
bool kova_obs_probe_install(const kova_obs_probe_lease_t *lease);
bool kova_obs_probe_revoke(uint64_t lease_id);
bool kova_obs_probe_try_capture(const struct kova_obs_record *slot);

#ifdef __cplusplus
}
#endif
#endif
