#include "rt_wasm_internal.h"

#if defined(__wasm__)
// WASI or a host object supplies a strong definition. Bare Wasm has no
// monotonic clock. Keep simulated capabilities import-free and trap only
// when a live clock is requested without a provider.
__attribute__((weak)) uint64_t keel_monotonic_now_ns(void) {
    keel_rt_fatal_trap("monotonic clock unavailable");
}
#endif
