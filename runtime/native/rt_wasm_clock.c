#include "rt_wasm_internal.h"

#if defined(__wasm__)
extern bool keel_task_is_canceled(void);

// WASI or a host object supplies a strong definition. Bare Wasm has no
// monotonic clock. Keep simulated capabilities import-free and trap only
// when a live clock is requested without a provider.
__attribute__((weak)) uint64_t keel_monotonic_now_ns(void) {
    keel_rt_fatal_trap("monotonic clock unavailable");
}

// Host timer providers may supply strong definitions. Bare Wasm reports
// KEEL_SLEEP_UNSUPPORTED (16) for non-zero or unbounded sleeps while honoring
// cancellation and zero-duration immediate completion.
__attribute__((weak)) bool keel_task_sleep_supported(void) { return false; }

__attribute__((weak)) int32_t keel_task_sleep_ns(int64_t ns) {
    if (ns < 0) return 10; /* KEEL_IO_OTHER */
    if (keel_task_is_canceled()) return 4; /* KEEL_IO_CANCELED */
    if (ns == 0) return 0;
    return 16; /* KEEL_SLEEP_UNSUPPORTED */
}

__attribute__((weak)) int32_t keel_task_sleep_forever(void) {
    if (keel_task_is_canceled()) return 4; /* KEEL_IO_CANCELED */
    return 16; /* KEEL_SLEEP_UNSUPPORTED */
}
#endif
