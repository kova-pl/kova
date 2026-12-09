#pragma once

#include "keel/runtime/rt_internal.h"

uint64_t keel_carrier_current_owner_id(void);

/* Set the common wait state before publishing a carrier-specific waker. */
static inline void keel_wait_op_reset(keel_wait_op_t* op) {
    keel_wait_gate_init(&op->gate);
    op->outcome = KEEL_WAIT_PENDING;
    op->winning_arm = KEEL_WAIT_NO_ARM;
    op->result = 0;
    op->user = NULL;
}
