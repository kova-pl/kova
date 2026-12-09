#pragma once

#include "../rt_crypto_provider.h"

static inline bool crypto_aead_valid(int32_t seal, const uint8_t* key, const uint8_t* nonce,
    const uint8_t* aad, size_t aad_len, const uint8_t* input, size_t input_len,
    const uint8_t* output, size_t output_len, uint64_t max_payload) {
    if (!key || !nonce || (!aad && aad_len) || (!input && input_len) || (!output && output_len))
        return false;
    if (seal == 1)
        return output_len >= KEEL_CRYPTO_TAG_BYTES &&
               output_len - KEEL_CRYPTO_TAG_BYTES == input_len && input_len <= max_payload;
    return seal == 0 && input_len >= KEEL_CRYPTO_TAG_BYTES &&
           input_len - KEEL_CRYPTO_TAG_BYTES == output_len && output_len <= max_payload;
}

static inline bool crypto_tag_equal(const uint8_t a[16], const uint8_t b[16]) {
    uint32_t difference = 0;
    for (size_t i = 0; i < 16; ++i) difference |= a[i] ^ b[i];
    return difference == 0;
}

static inline uint32_t crypto_load32_le(const uint8_t* data) {
    return (uint32_t)data[0] | (uint32_t)data[1] << 8 |
           (uint32_t)data[2] << 16 | (uint32_t)data[3] << 24;
}

static inline void crypto_store32_le(uint8_t* data, uint32_t value) {
    for (unsigned i = 0; i < 4; ++i) data[i] = (uint8_t)(value >> (8 * i));
}

static inline void crypto_store64_le(uint8_t* data, uint64_t value) {
    for (unsigned i = 0; i < 8; ++i) data[i] = (uint8_t)(value >> (8 * i));
}

static inline uint64_t crypto_load64_be(const uint8_t* data) {
    uint64_t value = 0;
    for (unsigned i = 0; i < 8; ++i) value = (value << 8) | data[i];
    return value;
}

static inline void crypto_store64_be(uint8_t* data, uint64_t value) {
    for (unsigned i = 0; i < 8; ++i) data[7 - i] = (uint8_t)(value >> (8 * i));
}
