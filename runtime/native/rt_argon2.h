#pragma once

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

enum {
    KOVA_ARGON2_OK = 0,
    KOVA_ARGON2_INVALID_PARAMS = -1,
    KOVA_ARGON2_INVALID_SALT = -2,
    KOVA_ARGON2_UNAVAILABLE = -3,
    KOVA_ARGON2_INVALID_OUTLEN = -4,
    KOVA_ARGON2_OUT_OF_MEMORY = -5,
};

enum {
    KOVA_ARGON2_D = 0,
    KOVA_ARGON2_I = 1,
    KOVA_ARGON2_ID = 2,
};

/* Returns 1 when the native Argon2 backend is available, 0 on Wasm/freestanding. */
int32_t kova_rt_argon2_available(void);

/* Compute RFC 9106 Argon2 (v=0x13) derived key into caller-provided `out`.
 * Returns KOVA_ARGON2_OK on success, KOVA_ARGON2_UNAVAILABLE on Wasm, or a
 * specific negative KOVA_ARGON2_* error code on validation/allocation failure. */
int32_t kova_rt_argon2_hash(
    uint32_t variant,
    uint32_t memory_kib,
    uint32_t iterations,
    uint32_t parallelism,
    const uint8_t* password,
    size_t password_len,
    const uint8_t* salt,
    size_t salt_len,
    const uint8_t* secret,
    size_t secret_len,
    const uint8_t* ad,
    size_t ad_len,
    uint8_t* out,
    size_t out_len);

/* Constant-time byte comparison returning 1 if equal, 0 if unequal, -1 on invalid args. */
int32_t kova_rt_kdf_ct_eq(const uint8_t* a, const uint8_t* b, size_t len);

/* Explicit memory zeroization that will not be optimized away. */
void kova_rt_kdf_zeroize(uint8_t* data, size_t len);

#ifdef __cplusplus
}
#endif
