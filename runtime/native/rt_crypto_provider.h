#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Status values match the existing rt_os_crypto ABI. */
enum {
    KEEL_PROVIDER_INVALID = -1,
    KEEL_PROVIDER_SYSTEM = -2,
    KEEL_PROVIDER_UNAVAILABLE = -3,
    KEEL_PROVIDER_AUTH = -4,
};

enum { KEEL_CRYPTO_KEY_BYTES = 32, KEEL_CRYPTO_NONCE_BYTES = 12, KEEL_CRYPTO_TAG_BYTES = 16 };

/* CryptoProvider borrows caller storage for one operation. Empty spans may be
 * NULL. AEAD uses ciphertext || tag, with output sized exactly for the result.
 * Input and output may start at the same address. Other spans must be disjoint
 * from output. Open authenticates before decrypting and clears output on
 * authentication failure. Direction is 0 for open and 1 for seal. */
int32_t keel_rt_crypto_chacha20_poly1305(int32_t seal, const uint8_t* key,
    const uint8_t* nonce, const uint8_t* aad, size_t aad_len,
    const uint8_t* input, size_t input_len, uint8_t* output, size_t output_len);
int32_t keel_rt_crypto_aes256_gcm(int32_t seal, const uint8_t* key,
    const uint8_t* nonce, const uint8_t* aad, size_t aad_len,
    const uint8_t* input, size_t input_len, uint8_t* output, size_t output_len);

/* SHA-384 for a 48-byte output, SHA-512 for a 64-byte output. */
int32_t keel_rt_crypto_sha512(const uint8_t* input, size_t len, uint8_t* output, size_t output_len);
void keel_rt_crypto_zeroize(uint8_t* data, size_t len);

#ifdef __cplusplus
}
#endif
