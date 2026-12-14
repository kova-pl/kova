/* Bootstrap crypto buffer shims for Stage-0/Stage-1 before kova_rt_core is built.
 * Kept separate from seed_debug_os_stubs.c so kova-seed-boot does not reference
 * keel_bytes_* before kova_rt_seed.bc is materialized into rt_seed.o. */
#include "keel/runtime/rt_collections.h"
#include "keel/runtime/rt_os_crypto.h"
#include "kova_pal_debug_os.h"

void keel_crypto_wipe_buffer(int64_t out) {
    if (!out) return;
    kova_pal_crypto_wipe((uint8_t*)keel_bytes_data(out), (size_t)keel_bytes_len(out));
    keel_bytes_commit(out, 0);
}

int32_t keel_crypto_random_buffer(int64_t out) {
    if (!out) return KEEL_CRYPTO_INVALID;
    keel_crypto_wipe_buffer(out);
    int64_t size = keel_bytes_capacity(out);
    int32_t status = keel_crypto_random_bytes((uint8_t*)keel_bytes_data(out), (size_t)size);
    if (!status) keel_bytes_commit(out, size);
    return status;
}
