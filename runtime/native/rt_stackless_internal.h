#pragma once

#include "keel/runtime/rt_stackless.h"

#if !defined(__wasm__)
keel_async_frame_hdr_t** keel_async_frame_slot(void);
#endif

#if !defined(KEEL_WASM_MINIMAL)
void keel_async_slab_read_stats(keel_sl_stats_t* stats);
#endif
