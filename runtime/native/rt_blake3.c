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

#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#if defined(_WIN32)
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#else
#include <stdatomic.h>
#endif
#include "blake3/blake3_impl.h"

static void blake3_secure_zero(void* ptr, size_t len) {
    if (!ptr || len == 0) return;
#if defined(_WIN32)
    SecureZeroMemory(ptr, len);
#else
    volatile uint8_t* p = (volatile uint8_t*)ptr;
    while (len > 0 && (((uintptr_t)p) & (sizeof(uint64_t) - 1u)) != 0) {
        *p++ = 0;
        --len;
    }
    volatile uint64_t* p64 = (volatile uint64_t*)p;
    while (len >= sizeof(uint64_t)) {
        *p64++ = 0;
        len -= sizeof(uint64_t);
    }
    p = (volatile uint8_t*)p64;
    while (len > 0) {
        *p++ = 0;
        --len;
    }
    atomic_signal_fence(memory_order_seq_cst);
#endif
}

/* Single-chunk fast path for inputs <= BLAKE3_CHUNK_LEN (1024 B): avoids
 * allocating or wiping the 1,912 B blake3_hasher / 1,760 B cv_stack. */
static void blake3_hash_single_chunk(const uint32_t key_words[8], uint8_t flags,
    const uint8_t* data, size_t len, uint8_t out[32], bool zeroize_state) {
    uint32_t cv[8];
    uint8_t block[BLAKE3_BLOCK_LEN];
    uint8_t out_block[BLAKE3_BLOCK_LEN];
    memcpy(cv, key_words, sizeof(cv));

    if (len == 0) {
        memset(block, 0, sizeof(block));
        blake3_compress_xof(cv, block, 0, 0,
            (uint8_t)(flags | CHUNK_START | CHUNK_END | ROOT), out_block);
        memcpy(out, out_block, BLAKE3_OUT_LEN);
        if (zeroize_state) {
            blake3_secure_zero(cv, sizeof(cv));
            blake3_secure_zero(block, sizeof(block));
            blake3_secure_zero(out_block, sizeof(out_block));
        }
        return;
    }

    const uint8_t* p = data;
    size_t rem = len;
    uint8_t maybe_start = CHUNK_START;
    while (rem > BLAKE3_BLOCK_LEN) {
        blake3_compress_in_place(cv, p, BLAKE3_BLOCK_LEN, 0,
            (uint8_t)(flags | maybe_start));
        maybe_start = 0;
        p += BLAKE3_BLOCK_LEN;
        rem -= BLAKE3_BLOCK_LEN;
    }

    const uint8_t* final_block = p;
    if (rem < BLAKE3_BLOCK_LEN) {
        memset(block, 0, sizeof(block));
        memcpy(block, p, rem);
        final_block = block;
    }
    blake3_compress_xof(cv, final_block, (uint8_t)rem, 0,
        (uint8_t)(flags | maybe_start | CHUNK_END | ROOT), out_block);
    memcpy(out, out_block, BLAKE3_OUT_LEN);

    if (zeroize_state) {
        blake3_secure_zero(cv, sizeof(cv));
        blake3_secure_zero(block, sizeof(block));
        blake3_secure_zero(out_block, sizeof(out_block));
    }
}

int32_t kova_rt_blake3_hash(const uint8_t* data, size_t len, uint8_t out[32]) {
    if (!out || (len > 0 && !data)) return KOVA_BLAKE3_INVALID;
    if (len <= BLAKE3_CHUNK_LEN) {
        blake3_hash_single_chunk(IV, 0, data, len, out, false);
        return KOVA_BLAKE3_OK;
    }
    blake3_hasher hasher;
    blake3_hasher_init(&hasher);
    blake3_hasher_update(&hasher, data, len);
    blake3_hasher_finalize(&hasher, out, BLAKE3_OUT_LEN);
    return KOVA_BLAKE3_OK;
}

int32_t kova_rt_blake3_keyed(const uint8_t key[32], const uint8_t* data, size_t len,
    uint8_t out[32]) {
    if (!key || !out || (len > 0 && !data)) return KOVA_BLAKE3_INVALID;
    if (len <= BLAKE3_CHUNK_LEN) {
        uint32_t key_words[8];
        load_key_words(key, key_words);
        blake3_hash_single_chunk(key_words, KEYED_HASH, data, len, out, true);
        blake3_secure_zero(key_words, sizeof(key_words));
        return KOVA_BLAKE3_OK;
    }
    blake3_hasher hasher;
    blake3_hasher_init_keyed(&hasher, key);
    blake3_hasher_update(&hasher, data, len);
    blake3_hasher_finalize(&hasher, out, BLAKE3_OUT_LEN);
    blake3_secure_zero(&hasher, sizeof(hasher));
    return KOVA_BLAKE3_OK;
}

int32_t kova_rt_blake3_derive_key(const uint8_t* context, size_t context_len,
    const uint8_t* key_material, size_t key_material_len, uint8_t out[32]) {
    if (!out || (context_len > 0 && !context) || (key_material_len > 0 && !key_material)) {
        return KOVA_BLAKE3_INVALID;
    }
    uint8_t context_key[BLAKE3_KEY_LEN];
    if (context_len <= BLAKE3_CHUNK_LEN) {
        blake3_hash_single_chunk(IV, DERIVE_KEY_CONTEXT, context, context_len,
            context_key, false);
    } else {
        blake3_hasher ctx_hasher;
        blake3_hasher_init(&ctx_hasher);
        ctx_hasher.chunk.flags = DERIVE_KEY_CONTEXT;
        blake3_hasher_update(&ctx_hasher, context, context_len);
        blake3_hasher_finalize(&ctx_hasher, context_key, BLAKE3_KEY_LEN);
        blake3_secure_zero(&ctx_hasher, sizeof(ctx_hasher));
    }

    uint32_t context_key_words[8];
    load_key_words(context_key, context_key_words);
    if (key_material_len <= BLAKE3_CHUNK_LEN) {
        blake3_hash_single_chunk(context_key_words, DERIVE_KEY_MATERIAL,
            key_material, key_material_len, out, true);
    } else {
        blake3_hasher hasher;
        blake3_hasher_init_keyed(&hasher, context_key);
        hasher.chunk.flags = DERIVE_KEY_MATERIAL;
        blake3_hasher_update(&hasher, key_material, key_material_len);
        blake3_hasher_finalize(&hasher, out, BLAKE3_OUT_LEN);
        blake3_secure_zero(&hasher, sizeof(hasher));
    }

    blake3_secure_zero(context_key, sizeof(context_key));
    blake3_secure_zero(context_key_words, sizeof(context_key_words));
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
    if (hasher->chunk.chunk_counter > 0) {
        blake3_secure_zero(hasher->cv_stack, sizeof(hasher->cv_stack));
    }
    blake3_hasher_reset(hasher);
}

void kova_rt_blake3_free(uint64_t handle) {
    if (!handle) return;
    blake3_hasher* hasher = (blake3_hasher*)(uintptr_t)handle;
    blake3_secure_zero(hasher, sizeof(blake3_hasher));
    free(hasher);
}

#endif
