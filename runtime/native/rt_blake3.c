#include "rt_blake3.h"

#if defined(__wasm__)

/* Freestanding Wasm stub: zero native bloat, delegates to pure-Kova fallback. */
int32_t kova_rt_blake3_hash(const uint8_t* data, size_t len, uint8_t out[32]) {
    (void)data;
    (void)len;
    (void)out;
    return KOVA_BLAKE3_UNAVAILABLE;
}

int32_t kova_rt_blake3_keyed(const uint8_t key[32], const uint8_t* data, size_t len,
    uint8_t out[32]) {
    (void)key;
    (void)data;
    (void)len;
    (void)out;
    return KOVA_BLAKE3_UNAVAILABLE;
}

int32_t kova_rt_blake3_derive_key(const uint8_t* context, size_t context_len,
    const uint8_t* key_material, size_t key_material_len, uint8_t out[32]) {
    (void)context;
    (void)context_len;
    (void)key_material;
    (void)key_material_len;
    (void)out;
    return KOVA_BLAKE3_UNAVAILABLE;
}

uint64_t kova_rt_blake3_new(void) { return 0; }

uint64_t kova_rt_blake3_new_keyed(const uint8_t key[32]) {
    (void)key;
    return 0;
}

uint64_t kova_rt_blake3_new_derive_key(const uint8_t* context, size_t context_len) {
    (void)context;
    (void)context_len;
    return 0;
}

void kova_rt_blake3_update(uint64_t handle, const uint8_t* data, size_t len) {
    (void)handle;
    (void)data;
    (void)len;
}

void kova_rt_blake3_finalize(uint64_t handle, uint8_t out[32]) {
    (void)handle;
    (void)out;
}

void kova_rt_blake3_finalize_xof(uint64_t handle, uint64_t seek, uint8_t* out, size_t out_len) {
    (void)handle;
    (void)seek;
    (void)out;
    (void)out_len;
}

void kova_rt_blake3_reset(uint64_t handle) { (void)handle; }

void kova_rt_blake3_free(uint64_t handle) { (void)handle; }

#else /* Native host build */

#include <stdlib.h>
#if defined(_MSC_VER)
#include <intrin.h>
#else
#include <stdatomic.h>
#endif
#include "blake3/blake3.h"

static void blake3_secure_zero(void* ptr, size_t len) {
    if (!ptr || len == 0) return;
    volatile uint8_t* p = (volatile uint8_t*)ptr;
    while (len--) {
        *p++ = 0;
    }
#if defined(_MSC_VER)
    _ReadWriteBarrier();
#else
    atomic_signal_fence(memory_order_seq_cst);
#endif
}

int32_t kova_rt_blake3_hash(const uint8_t* data, size_t len, uint8_t out[32]) {
    if (!out || (len > 0 && !data)) return KOVA_BLAKE3_INVALID;
    blake3_hasher hasher;
    blake3_hasher_init(&hasher);
    if (len > 0) {
        blake3_hasher_update(&hasher, data, len);
    }
    blake3_hasher_finalize(&hasher, out, BLAKE3_OUT_LEN);
    blake3_secure_zero(&hasher, sizeof(hasher));
    return KOVA_BLAKE3_OK;
}

int32_t kova_rt_blake3_keyed(const uint8_t key[32], const uint8_t* data, size_t len,
    uint8_t out[32]) {
    if (!key || !out || (len > 0 && !data)) return KOVA_BLAKE3_INVALID;
    blake3_hasher hasher;
    blake3_hasher_init_keyed(&hasher, key);
    if (len > 0) {
        blake3_hasher_update(&hasher, data, len);
    }
    blake3_hasher_finalize(&hasher, out, BLAKE3_OUT_LEN);
    blake3_secure_zero(&hasher, sizeof(hasher));
    return KOVA_BLAKE3_OK;
}

int32_t kova_rt_blake3_derive_key(const uint8_t* context, size_t context_len,
    const uint8_t* key_material, size_t key_material_len, uint8_t out[32]) {
    if (!out || (context_len > 0 && !context) || (key_material_len > 0 && !key_material)) {
        return KOVA_BLAKE3_INVALID;
    }
    blake3_hasher hasher;
    static const uint8_t empty = 0;
    blake3_hasher_init_derive_key_raw(&hasher, context ? context : &empty, context_len);
    if (key_material_len > 0) {
        blake3_hasher_update(&hasher, key_material, key_material_len);
    }
    blake3_hasher_finalize(&hasher, out, BLAKE3_OUT_LEN);
    blake3_secure_zero(&hasher, sizeof(hasher));
    return KOVA_BLAKE3_OK;
}

uint64_t kova_rt_blake3_new(void) {
    blake3_hasher* hasher = (blake3_hasher*)calloc(1, sizeof(blake3_hasher));
    if (!hasher) return 0;
    blake3_hasher_init(hasher);
    return (uint64_t)(uintptr_t)hasher;
}

uint64_t kova_rt_blake3_new_keyed(const uint8_t key[32]) {
    if (!key) return 0;
    blake3_hasher* hasher = (blake3_hasher*)calloc(1, sizeof(blake3_hasher));
    if (!hasher) return 0;
    blake3_hasher_init_keyed(hasher, key);
    return (uint64_t)(uintptr_t)hasher;
}

uint64_t kova_rt_blake3_new_derive_key(const uint8_t* context, size_t context_len) {
    if (context_len > 0 && !context) return 0;
    blake3_hasher* hasher = (blake3_hasher*)calloc(1, sizeof(blake3_hasher));
    if (!hasher) return 0;
    static const uint8_t empty = 0;
    blake3_hasher_init_derive_key_raw(hasher, context ? context : &empty, context_len);
    return (uint64_t)(uintptr_t)hasher;
}

void kova_rt_blake3_update(uint64_t handle, const uint8_t* data, size_t len) {
    if (!handle || len == 0 || !data) return;
    blake3_hasher* hasher = (blake3_hasher*)(uintptr_t)handle;
    blake3_hasher_update(hasher, data, len);
}

void kova_rt_blake3_finalize(uint64_t handle, uint8_t out[32]) {
    if (!handle || !out) return;
    const blake3_hasher* hasher = (const blake3_hasher*)(uintptr_t)handle;
    blake3_hasher_finalize(hasher, out, BLAKE3_OUT_LEN);
}

void kova_rt_blake3_finalize_xof(uint64_t handle, uint64_t seek, uint8_t* out, size_t out_len) {
    if (!handle || out_len == 0 || !out) return;
    const blake3_hasher* hasher = (const blake3_hasher*)(uintptr_t)handle;
    blake3_hasher_finalize_seek(hasher, seek, out, out_len);
}

void kova_rt_blake3_reset(uint64_t handle) {
    if (!handle) return;
    blake3_hasher* hasher = (blake3_hasher*)(uintptr_t)handle;
    blake3_secure_zero(hasher->chunk.buf, sizeof(hasher->chunk.buf));
    blake3_secure_zero(hasher->cv_stack, sizeof(hasher->cv_stack));
    blake3_hasher_reset(hasher);
}

void kova_rt_blake3_free(uint64_t handle) {
    if (!handle) return;
    blake3_hasher* hasher = (blake3_hasher*)(uintptr_t)handle;
    blake3_secure_zero(hasher, sizeof(blake3_hasher));
    free(hasher);
}

#endif
