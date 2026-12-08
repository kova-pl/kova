#include "keel/runtime/rt_wasm_trace.h"

static uint32_t seen_words[2048];
static uint32_t current_fn_id = KEEL_WASM_TRACE_NO_CALLER;
static uint32_t overflowed;

uint32_t keel_wasm_trace_enter(uint32_t fn_id) {
    const uint32_t caller_id = current_fn_id;
    current_fn_id = fn_id;
    if (fn_id >= KEEL_WASM_TRACE_CAPACITY) {
        overflowed = 1;
        return caller_id;
    }
    uint32_t *word = &seen_words[fn_id >> 5];
    const uint32_t mask = UINT32_C(1) << (fn_id & 31);
    if ((*word & mask) == 0) {
        *word |= mask;
        keel_wasm_trace_host_hit(fn_id, caller_id);
    }
    return caller_id;
}

void keel_wasm_trace_leave(uint32_t caller_id) {
    current_fn_id = caller_id;
}

#if defined(__wasm__)
__attribute__((export_name("keel_wasm_trace_reset")))
#endif
void keel_wasm_trace_reset(void) {
    for (uint32_t i = 0; i < KEEL_WASM_TRACE_CAPACITY / 32; ++i)
        seen_words[i] = 0;
    current_fn_id = KEEL_WASM_TRACE_NO_CALLER;
    overflowed = 0;
}

#if defined(__wasm__)
__attribute__((export_name("keel_wasm_trace_overflowed")))
#endif
uint32_t keel_wasm_trace_overflowed(void) {
    return overflowed;
}
