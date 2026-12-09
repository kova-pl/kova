#include "../rt_crypto_provider.h"

#include <stdatomic.h>

void keel_rt_crypto_zeroize(uint8_t* data, size_t len) {
    volatile uint8_t* bytes = data;
    for (size_t i = 0; i < len; ++i) {
        bytes[i] = 0;
    }
    atomic_signal_fence(memory_order_seq_cst);
}
