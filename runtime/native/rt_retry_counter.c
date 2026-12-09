#define KEEL_RT_WASM_INTERNAL 1
#include "keel/runtime/rt_wasm.h"

typedef KEEL_RT_ATOMIC(int64_t) keel_retry_counter_t;

KEEL_WASM_ABI void keel_retry_counter_init(keel_retry_counter_t* counter, int64_t count) {
    keel_rt_atomic_init(counter, count);
}

KEEL_WASM_ABI int64_t keel_retry_counter_load(const keel_retry_counter_t* counter) {
    return keel_rt_atomic_load(counter, memory_order_acquire);
}

KEEL_WASM_ABI bool keel_retry_counter_try_debit(keel_retry_counter_t* counter) {
    int64_t remaining = keel_rt_atomic_load(counter, memory_order_relaxed);
    while (remaining != 0) {
        if (keel_rt_atomic_cas(counter, &remaining, remaining - 1,
                               memory_order_acq_rel, memory_order_relaxed)) {
            return true;
        }
    }
    return false;
}
