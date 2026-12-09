#pragma once

#include "keel/runtime/rt_internal.h"

uint64_t keel_carrier_current_owner_id(void);

/* Set the common wait state before publishing a carrier-specific waker. */
static inline void keel_wait_op_reset(keel_wait_op_t* op) {
    keel_wait_gate_init(&op->gate);
    op->core = (keel_wait_slot_core_t){0};
    op->token = keel_wait_next_token();
    if (!keel_wait_core_init(&op->core, 0, op->token, 0))
        keel_rt_fatal_trap("failed to initialize a wait operation");
    op->completed_outcome = KEEL_WAIT_COMPLETED;
    op->winning_arm = KEEL_WAIT_NO_ARM;
    op->result = 0;
    op->user = NULL;
}
