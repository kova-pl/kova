/* Link-only entry points for the portable seed and its LLVM worker. */
#include "keel/runtime/rt_internal.h"

#include <stdio.h>
#include <stdlib.h>

static _Noreturn void seed_wait_unavailable(void) {
    fputs("kova-seed: native wait operations require the self-hosted runtime\n", stderr);
    abort();
}

#define SEED_WAIT_STUB(result, name, ...) result name(__VA_ARGS__) { seed_wait_unavailable(); }
#define SLOT_IDENTITY keel_wait_slot_core_t* slot, uint64_t gen, uint64_t token, uint64_t op
#define RESERVE_LANE keel_cleanup_reserve_t* ledger, uint8_t lane
SEED_WAIT_STUB(bool, keel_wait_core_init, SLOT_IDENTITY)
SEED_WAIT_STUB(int32_t, keel_wait_core_state, SLOT_IDENTITY)
SEED_WAIT_STUB(int32_t, keel_wait_core_park, SLOT_IDENTITY)
SEED_WAIT_STUB(int32_t, keel_wait_core_settle, SLOT_IDENTITY, int32_t terminal)
SEED_WAIT_STUB(int32_t, keel_wait_core_wake, SLOT_IDENTITY)
SEED_WAIT_STUB(int32_t, keel_wait_core_cancel, SLOT_IDENTITY)
SEED_WAIT_STUB(int32_t, keel_wait_core_complete_io, SLOT_IDENTITY)
SEED_WAIT_STUB(int32_t, keel_wait_cleanup_reserve_acquire, RESERVE_LANE)
SEED_WAIT_STUB(bool, keel_wait_cleanup_reserve_release, RESERVE_LANE)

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
