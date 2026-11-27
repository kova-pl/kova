#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

enum {
    KEEL_ED25519_SEED_SIZE = 32,
    KEEL_ED25519_PUBLIC_KEY_SIZE = 32,
    KEEL_ED25519_SIGNATURE_SIZE = 64,
};

/* Pure Ed25519 (RFC 8032 §5.1). Fixed-size inputs and outputs must be
 * present and output buffers must be disjoint from inputs. Empty message
 * spans may be NULL. Signing and key derivation use fixed work for a
 * given message length and do not branch or index on secret values. */
void keel_ed25519_public_key_from_seed(uint8_t public_key[KEEL_ED25519_PUBLIC_KEY_SIZE],
                                      const uint8_t seed[KEEL_ED25519_SEED_SIZE]);
void keel_ed25519_sign(uint8_t signature[KEEL_ED25519_SIGNATURE_SIZE],
                       const uint8_t seed[KEEL_ED25519_SEED_SIZE],
                       const uint8_t* message, size_t message_len);

/* Requires a canonical scalar and canonical, nonidentity prime-order
 * points for both the public key and R. */
bool keel_ed25519_verify(const uint8_t signature[KEEL_ED25519_SIGNATURE_SIZE],
                         const uint8_t public_key[KEEL_ED25519_PUBLIC_KEY_SIZE],
                         const uint8_t* message, size_t message_len);

/* Verify the bytewise concatenation of two spans without copying or
 * prehashing the message. */
bool keel_ed25519_verify_parts(const uint8_t signature[KEEL_ED25519_SIGNATURE_SIZE],
                               const uint8_t public_key[KEEL_ED25519_PUBLIC_KEY_SIZE],
                               const uint8_t* first, size_t first_len,
                               const uint8_t* second, size_t second_len);

#ifdef __cplusplus
}
#endif
