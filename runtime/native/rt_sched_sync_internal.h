#pragma once

#include "keel/runtime/rt_internal.h"

uint64_t keel_carrier_current_owner_id(void);

/* Set the common wait state before publishing a carrier-specific waker. */
void keel_wait_op_reset(keel_wait_op_t* op);
