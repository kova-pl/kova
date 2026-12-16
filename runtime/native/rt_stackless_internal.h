#pragma once

#include "keel/runtime/rt_stackless.h"

#if !defined(__wasm__)
#include "keel/runtime/rt_obs_stub.h"

keel_async_frame_hdr_t** keel_async_frame_slot(void);
bool keel_sl_cleanup_cancelled(void);
void keel_sl_cleanup_claim(void);
void keel_sl_cleanup_finish(void);
void keel_sl_cleanup_enter(void);
void keel_sl_cleanup_leave(void);
void kova_sl_check_pending_destroy(void);

static inline void keel_sl_heartbeat_flatten_sites(const keel_async_frame_hdr_t* frame, uint32_t sites[4]) {
    for (unsigned i = 0; i < 4 && frame; ++i, frame = frame->parent)
        sites[i] = frame->suspend_point;
}
uint64_t* keel_stackless_owner_id_slot(void);
keel_carrier_heartbeat_128b_t* keel_carrier_hb128_current(void);
void keel_sched_carrier_hb128_step(keel_carrier_heartbeat_128b_t* slot, uint32_t site_id);
void keel_carrier_hb128_record_task_polled(keel_carrier_heartbeat_128b_t* slot);
void keel_carrier_hb128_record_io_poll(keel_carrier_heartbeat_128b_t* slot,
                                      int is_zero_timeout, int is_empty_wake);
#endif

#if !defined(KEEL_WASM_MINIMAL)
void keel_async_slab_read_stats(keel_sl_stats_t* stats);
#endif
