/* The portable seed links rt_sched before the Kova observation archive exists.
 * These hooks stay inert during Stage-1; later links use the real OBS exports. */
#include "kova/runtime/rt_types.h"

#if defined(__GNUC__) || defined(__clang__)
__attribute__((weak))
#endif
bool kova_obs_active(void) { return false; }
#if defined(__GNUC__) || defined(__clang__)
__attribute__((weak))
#endif
bool kova_obs_legacy(void) { return false; }
#if defined(__GNUC__) || defined(__clang__)
__attribute__((weak))
#endif
bool kova_obs_is_elevated(void) { return false; }
#if defined(__GNUC__) || defined(__clang__)
__attribute__((weak))
#endif
void kova_obs_runtime_write_at(uint64_t now, uintptr_t record, uintptr_t id, uintptr_t ext) {
    (void)now;
    (void)record;
    (void)id;
    (void)ext;
}
void kova_obs_wait_edge(uint32_t task, uint64_t arg, uint64_t gen, bool waking, uint8_t reason) {
    (void)task;
    (void)arg;
    (void)gen;
    (void)waking;
    (void)reason;
}
void kova_obs_lock_edge(uint16_t kind, uint32_t task, uint32_t loc, uintptr_t lock, uint64_t gen) {
    (void)kind;
    (void)task;
    (void)loc;
    (void)lock;
    (void)gen;
}
