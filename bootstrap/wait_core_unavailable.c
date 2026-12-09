#include "keel/runtime/rt_wait_core.h"

#include <stdio.h>
#include <stdlib.h>

/* The Mach-O bootstrap linker pulls in native runtime members that reference
 * the Kova Wait Core before a compiler is available to build those exports.
 * Only the seed and the temporary compiler used to build runtime-core link
 * this archive. A bootstrap path that actually uses a wait must fail loudly. */
static _Noreturn void wait_unavailable(void) {
    fputs("bootstrap compiler cannot use Wait Core before runtime-core is built\n", stderr);
    abort();
}

#define BOOTSTRAP_WAIT(result, name)                                                    \
    result name(keel_wait_slot_core_t* slot, uint64_t gen, uint64_t token, uint64_t op) { \
        (void)slot; (void)gen; (void)token; (void)op;                                   \
        wait_unavailable();                                                           \
    }

BOOTSTRAP_WAIT(bool, keel_wait_core_init)
BOOTSTRAP_WAIT(int32_t, keel_wait_core_state)
BOOTSTRAP_WAIT(int32_t, keel_wait_core_park)
BOOTSTRAP_WAIT(int32_t, keel_wait_core_cancel)
BOOTSTRAP_WAIT(int32_t, keel_wait_core_complete_io)

int32_t keel_wait_core_settle(keel_wait_slot_core_t* slot, uint64_t gen, uint64_t token,
                              uint64_t op, int32_t terminal) {
    (void)terminal;
    return keel_wait_core_park(slot, gen, token, op);
}

int32_t keel_wait_cleanup_reserve_acquire(keel_cleanup_reserve_t* ledger, uint8_t lane) {
    (void)ledger;
    (void)lane;
    wait_unavailable();
}

bool keel_wait_cleanup_reserve_release(keel_cleanup_reserve_t* ledger, uint8_t lane) {
    (void)ledger;
    (void)lane;
    wait_unavailable();
}
