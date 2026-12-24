#pragma once

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

enum {
    KOVA_BLAKE3_OK = 0,
    KOVA_BLAKE3_INVALID = -1,
    KOVA_BLAKE3_UNAVAILABLE = -3,
};

/* One-shot BLAKE3 operations. Return KOVA_BLAKE3_OK on native targets and
 * KOVA_BLAKE3_UNAVAILABLE on Wasm/freestanding builds (triggering pure-Kova fallback). */
int32_t kova_rt_blake3_hash(const uint8_t* data, size_t len, uint8_t out[32]);
int32_t kova_rt_blake3_keyed(const uint8_t key[32], const uint8_t* data, size_t len,
    uint8_t out[32]);
int32_t kova_rt_blake3_derive_key(const uint8_t* context, size_t context_len,
    const uint8_t* key_material, size_t key_material_len, uint8_t out[32]);

/* Streaming BLAKE3 opaque handle lifecycle.
 * Constructors return 0 when native backend is unavailable (Wasm) or allocation fails. */
uint64_t kova_rt_blake3_new(void);
uint64_t kova_rt_blake3_new_keyed(const uint8_t key[32]);
uint64_t kova_rt_blake3_new_derive_key(const uint8_t* context, size_t context_len);
void kova_rt_blake3_update(uint64_t handle, const uint8_t* data, size_t len);
void kova_rt_blake3_finalize(uint64_t handle, uint8_t out[32]);
void kova_rt_blake3_finalize_xof(uint64_t handle, uint64_t seek, uint8_t* out, size_t out_len);
void kova_rt_blake3_reset(uint64_t handle);
void kova_rt_blake3_free(uint64_t handle);

#ifdef __cplusplus
}
#endif
