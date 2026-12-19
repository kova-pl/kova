#pragma once

#define KEEL_RT_WASM_INTERNAL
#include "keel/runtime/rt_wasm.h"

#if defined(__wasm__)
extern KEEL_WASM_TLS keel_cleanup_node_t* keel_wasm_cleanup_chain;
extern KEEL_WASM_TLS bool keel_wasm_canceling;
extern KEEL_WASM_TLS bool keel_wasm_stepping;

bool keel_wasm_recover_step(void);
#endif
