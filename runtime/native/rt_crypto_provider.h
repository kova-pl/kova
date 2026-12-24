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

/* Native asymmetric operators use raw X25519 keys or P-256 scalars,
 * uncompressed SEC 1 public keys, SHA-256 digests, and fixed r || s signatures. */
int32_t keel_rt_crypto_x25519_public(const uint8_t private_key[32], uint8_t output[32]);
int32_t keel_rt_crypto_x25519_shared(const uint8_t private_key[32],
    const uint8_t peer_public_key[32], uint8_t output[32]);
int32_t keel_rt_crypto_p256_public(const uint8_t private_key[32], uint8_t output[65]);
int32_t keel_rt_crypto_p256_sign(const uint8_t private_key[32],
    const uint8_t digest[32], uint8_t output[64]);
int32_t keel_rt_crypto_p256_verify(const uint8_t public_key[65],
    const uint8_t digest[32], const uint8_t signature[64]);

/* Frozen backend-agnostic native crypto provider ABI (M27-A).
 * Returns 0 on success (or 1/0 for predicate ops) and KEEL_PROVIDER_UNAVAILABLE
 * when no static native crypto backend is linked. */
/* Fixed opaque storage for streaming SHA-1 and SHA-256 contexts.
 * 16 * uint64_t (128 bytes, 8-byte aligned) fits BoringSSL/AWS-LC and OpenSSL
 * SHA_CTX (96-100 bytes) and SHA256_CTX (112 bytes) across Linux x86_64/arm64,
 * macOS arm64, and Windows x64 with zero heap allocation. */
enum { KEEL_CRYPTO_SHA_CTX_WORDS = 16 };

int32_t keel_rt_crypto_sha1(const uint8_t* input, size_t len, uint8_t output[20]);
int32_t keel_rt_crypto_sha1_init(uint64_t state[KEEL_CRYPTO_SHA_CTX_WORDS]);
int32_t keel_rt_crypto_sha1_update(uint64_t state[KEEL_CRYPTO_SHA_CTX_WORDS],
    const uint8_t* input, size_t len);
int32_t keel_rt_crypto_sha1_final(const uint64_t state[KEEL_CRYPTO_SHA_CTX_WORDS],
    uint8_t output[20]);

int32_t keel_rt_crypto_sha256(const uint8_t* input, size_t len, uint8_t output[32]);
int32_t keel_rt_crypto_sha256_init(uint64_t state[KEEL_CRYPTO_SHA_CTX_WORDS]);
int32_t keel_rt_crypto_sha256_update(uint64_t state[KEEL_CRYPTO_SHA_CTX_WORDS],
    const uint8_t* input, size_t len);
int32_t keel_rt_crypto_sha256_final(const uint64_t state[KEEL_CRYPTO_SHA_CTX_WORDS],
    uint8_t output[32]);
int32_t keel_rt_crypto_hmac_sha256(const uint8_t* key, size_t key_len,
    const uint8_t* msg, size_t msg_len, uint8_t output[32]);
int32_t keel_rt_crypto_ed25519_public(const uint8_t seed[32], uint8_t public_key[32]);
int32_t keel_rt_crypto_ed25519_sign(const uint8_t seed[32],
    const uint8_t* msg, size_t msg_len, uint8_t signature[64]);
int32_t keel_rt_crypto_ed25519_verify(const uint8_t public_key[32],
    const uint8_t* msg, size_t msg_len, const uint8_t signature[64]);
/* Returns 1 if equal, 0 if unequal, or < 0 (KEEL_PROVIDER_INVALID / UNAVAILABLE). */
int32_t keel_rt_crypto_constant_time_eq(const uint8_t* a, const uint8_t* b, size_t len);
/* Returns 1 when a native crypto provider backend is active, 0 for fallback. */
int32_t keel_rt_crypto_provider_active(void);

/* Existing OS entropy source, independent of the static libcrypto backend. */
int32_t keel_crypto_random_bytes(uint8_t* output, size_t len);

#ifdef __cplusplus
}
#endif
