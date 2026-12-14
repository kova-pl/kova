/* Link-only entry points for the portable seed and its LLVM worker. */
#include "keel/runtime/rt_wait_core.h"
#include "keel/runtime/rt_net_public.h"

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

/* Networking is unavailable until the self-hosted runtime is built. */
int64_t keel_udp_bind_addr(const char* host, int64_t port) {
    (void)host;
    (void)port;
    return -1;
}

int64_t keel_udp_send_to_addr(int64_t fd, const char* host, int64_t port,
                              const char* data, int64_t len) {
    (void)fd;
    (void)host;
    (void)port;
    (void)data;
    (void)len;
    return -1;
}
