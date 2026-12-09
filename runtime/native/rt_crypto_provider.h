#pragma once

#include <stddef.h>
#include <stdint.h>

/* CryptoProvider borrows caller storage for the duration of an operation. */
void keel_rt_crypto_zeroize(uint8_t* data, size_t len);
