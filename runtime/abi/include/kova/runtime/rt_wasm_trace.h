#ifndef KEEL_RT_WASM_TRACE_H
#define KEEL_RT_WASM_TRACE_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define KEEL_WASM_TRACE_NO_CALLER UINT32_MAX
#define KEEL_WASM_TRACE_CAPACITY UINT32_C(65536)

/* Save the returned caller in the activation and restore it on every exit.
 * At suspension, restore the caller, then re-enter on resumption. The runtime
 * tracks one synchronously executing stack per WASM instance. */
uint32_t keel_wasm_trace_enter(uint32_t fn_id);
void keel_wasm_trace_leave(uint32_t caller_id);

/* Invoke between scenarios, with no instrumented activation on the stack. */
void keel_wasm_trace_reset(void);
uint32_t keel_wasm_trace_overflowed(void);

/* Native harnesses supply this symbol themselves. */
#if defined(__wasm__)
__attribute__((import_module("keel:trace"), import_name("hit")))
#endif
void keel_wasm_trace_host_hit(uint32_t fn_id, uint32_t caller_id);

#ifdef __cplusplus
}
#endif

#endif
