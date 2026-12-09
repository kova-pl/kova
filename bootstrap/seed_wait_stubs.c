/* Link-only entry points for the portable seed and its LLVM worker. */
#include "keel/runtime/rt_wait_core.h"

#include <stdio.h>
#include <stdlib.h>

static _Noreturn void seed_wait_unavailable(void) {
    fputs("kova-seed: native wait operations require the self-hosted runtime\n", stderr);
    abort();
}

bool keel_wait_core_init(keel_wait_slot_core_t* slot, uint64_t gen, uint64_t token, uint64_t op) {
    seed_wait_unavailable();
}

int32_t keel_wait_core_state(keel_wait_slot_core_t* slot, uint64_t gen, uint64_t token, uint64_t op) {
    seed_wait_unavailable();
}

int32_t keel_wait_core_park(keel_wait_slot_core_t* slot, uint64_t gen, uint64_t token, uint64_t op) {
    seed_wait_unavailable();
}

int32_t keel_wait_core_settle(keel_wait_slot_core_t* slot, uint64_t gen, uint64_t token, uint64_t op,
                              int32_t terminal) {
    seed_wait_unavailable();
}

int32_t keel_wait_core_wake(keel_wait_slot_core_t* slot, uint64_t gen, uint64_t token, uint64_t op) {
    seed_wait_unavailable();
}

int32_t keel_wait_core_cancel(keel_wait_slot_core_t* slot, uint64_t gen, uint64_t token, uint64_t op) {
    seed_wait_unavailable();
}

int32_t keel_wait_core_complete_io(keel_wait_slot_core_t* slot, uint64_t gen, uint64_t token, uint64_t op) {
    seed_wait_unavailable();
}

int32_t keel_wait_cleanup_reserve_acquire(keel_cleanup_reserve_t* ledger, uint8_t lane) {
    seed_wait_unavailable();
}

bool keel_wait_cleanup_reserve_release(keel_cleanup_reserve_t* ledger, uint8_t lane) {
    seed_wait_unavailable();
}
