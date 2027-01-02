/* Keep carrier fallbacks separate from the Stage-1 wait-core exports. */
#include "kova/runtime/rt_internal.h"
#include <stdlib.h>

#define SEED_WAIT_STUB(result, name, ...) result name(__VA_ARGS__) { abort(); }
SEED_WAIT_STUB(void, keel_wait_op_reset, keel_wait_op_t* op)
SEED_WAIT_STUB(bool, keel_wait_op_init, keel_wait_op_t* op)
SEED_WAIT_STUB(void, keel_wait_op_destroy, keel_wait_op_t* op)
SEED_WAIT_STUB(bool, keel_wait_op_begin_park, keel_wait_op_t* op)
SEED_WAIT_STUB(keel_wait_outcome_t, keel_wait_op_outcome, keel_wait_op_t* op)
SEED_WAIT_STUB(keel_wait_outcome_t, keel_wait_op_park_resource, keel_wait_op_t* op,
               uint64_t deadline, bool interruptible, uint16_t kind, const void* resource)
SEED_WAIT_STUB(keel_wait_outcome_t, keel_wait_op_park, keel_wait_op_t* op, uint64_t deadline)
SEED_WAIT_STUB(keel_carrier_waker_t, keel_wait_op_claim_locked, keel_wait_op_t* op,
               keel_wait_outcome_t outcome, size_t arm, uintptr_t result)
SEED_WAIT_STUB(bool, keel_wait_op_try_complete, keel_wait_op_t* op,
               keel_wait_outcome_t outcome, size_t arm, uintptr_t result)
SEED_WAIT_STUB(struct keel_cancel_owner*, kova_task_inherit_cancel, const struct keel_cancel_state* state)
