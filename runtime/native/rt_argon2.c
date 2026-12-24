#include "rt_argon2.h"

#if defined(_MSC_VER)
#include <intrin.h>
#else
#include <stdatomic.h>
#endif

void kova_rt_kdf_zeroize(uint8_t* data, size_t len) {
    if (!data || len == 0) return;
    volatile uint8_t* p = (volatile uint8_t*)data;
    while (len--) {
        *p++ = 0;
    }
#if defined(_MSC_VER)
    _ReadWriteBarrier();
#else
    atomic_signal_fence(memory_order_seq_cst);
#endif
}

int32_t kova_rt_kdf_ct_eq(const uint8_t* a, const uint8_t* b, size_t len) {
    if (len > 0 && (!a || !b)) return -1;
    uint32_t diff = 0;
    for (size_t i = 0; i < len; ++i) {
        diff |= (uint32_t)(a[i] ^ b[i]);
    }
    volatile uint32_t vdiff = diff;
    return (int32_t)(1u & ((vdiff - 1u) >> 31));
}

#if defined(__wasm__)

int32_t kova_rt_argon2_available(void) { return 0; }

/* Freestanding Wasm stub: zero native heap bloat, reports KOVA_ARGON2_UNAVAILABLE. */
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
    size_t out_len) {
    (void)variant;
    (void)memory_kib;
    (void)iterations;
    (void)parallelism;
    (void)password;
    (void)password_len;
    (void)salt;
    (void)salt_len;
    (void)secret;
    (void)secret_len;
    (void)ad;
    (void)ad_len;
    (void)out;
    (void)out_len;
    return KOVA_ARGON2_UNAVAILABLE;
}

#else /* Native host build: clean RFC 9106 C99 Argon2d / Argon2i / Argon2id */

int32_t kova_rt_argon2_available(void) { return 1; }

#include <stdbool.h>
#include <stdlib.h>
#include <string.h>

#define KOVA_ARGON2_VERSION        0x13u
#define KOVA_ARGON2_SYNC_POINTS    4u
#define KOVA_ARGON2_BLOCK_WORDS    128u
#define KOVA_ARGON2_BLOCK_BYTES    1024u
#define KOVA_ARGON2_PREHASH_DIGEST 64u
#define KOVA_ARGON2_MIN_SALT_LEN   8u
#define KOVA_ARGON2_MIN_OUT_LEN    4u
#define KOVA_ARGON2_MAX_LANES      0x00ffffffu

typedef struct {
    uint64_t v[KOVA_ARGON2_BLOCK_WORDS];
} kova_argon2_block_t;

static inline uint64_t rotr64(uint64_t x, unsigned n) {
    return (x >> n) | (x << (64u - n));
}

static inline uint64_t load_le64(const uint8_t* p) {
    return (uint64_t)p[0]
         | ((uint64_t)p[1] << 8)
         | ((uint64_t)p[2] << 16)
         | ((uint64_t)p[3] << 24)
         | ((uint64_t)p[4] << 32)
         | ((uint64_t)p[5] << 40)
         | ((uint64_t)p[6] << 48)
         | ((uint64_t)p[7] << 56);
}

static inline void store_le32(uint8_t* p, uint32_t v) {
    p[0] = (uint8_t)(v);
    p[1] = (uint8_t)(v >> 8);
    p[2] = (uint8_t)(v >> 16);
    p[3] = (uint8_t)(v >> 24);
}

static inline void store_le64(uint8_t* p, uint64_t v) {
    p[0] = (uint8_t)(v);
    p[1] = (uint8_t)(v >> 8);
    p[2] = (uint8_t)(v >> 16);
    p[3] = (uint8_t)(v >> 24);
    p[4] = (uint8_t)(v >> 32);
    p[5] = (uint8_t)(v >> 40);
    p[6] = (uint8_t)(v >> 48);
    p[7] = (uint8_t)(v >> 56);
}

/* ========================================================================== */
/* Self-contained RFC 7693 BLAKE2b (1..64 byte digests)                       */
/* ========================================================================== */

static const uint64_t BLAKE2B_IV[8] = {
    0x6a09e667f3bcc908ULL, 0xbb67ae8584caa73bULL,
    0x3c6ef372fe94f82bULL, 0xa54ff53a5f1d36f1ULL,
    0x510e527fade682d1ULL, 0x9b05688c2b3e6c1fULL,
    0x1f83d9abfb41bd6bULL, 0x5be0cd19137e2179ULL,
};

static const uint8_t BLAKE2B_SIGMA[12][16] = {
    {0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15},
    {14, 10, 4, 8, 9, 15, 13, 6, 1, 12, 0, 2, 11, 7, 5, 3},
    {11, 8, 12, 0, 5, 2, 15, 13, 10, 14, 3, 6, 7, 1, 9, 4},
    {7, 9, 3, 1, 13, 12, 11, 14, 2, 6, 5, 10, 4, 0, 15, 8},
    {9, 0, 5, 7, 2, 4, 10, 15, 14, 1, 11, 12, 6, 8, 3, 13},
    {2, 12, 6, 10, 0, 11, 8, 3, 4, 13, 7, 5, 15, 14, 1, 9},
    {12, 5, 1, 15, 14, 13, 4, 10, 0, 7, 6, 3, 9, 2, 8, 11},
    {13, 11, 7, 14, 12, 1, 3, 9, 5, 0, 15, 4, 8, 6, 2, 10},
    {6, 15, 14, 9, 11, 3, 0, 8, 12, 2, 13, 7, 1, 4, 10, 5},
    {10, 2, 8, 4, 7, 6, 1, 5, 15, 11, 9, 14, 3, 12, 13, 0},
    {0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15},
    {14, 10, 4, 8, 9, 15, 13, 6, 1, 12, 0, 2, 11, 7, 5, 3},
};

typedef struct {
    uint64_t h[8];
    uint64_t t[2];
    uint8_t buf[128];
    size_t buflen;
    size_t outlen;
} kova_blake2b_state_t;

#define B2B_G(r, i, a, b, c, d)                           \
    do {                                                  \
        (a) = (a) + (b) + m[BLAKE2B_SIGMA[(r)][2 * (i)]]; \
        (d) = rotr64((d) ^ (a), 32);                      \
        (c) = (c) + (d);                                  \
        (b) = rotr64((b) ^ (c), 24);                      \
        (a) = (a) + (b) + m[BLAKE2B_SIGMA[(r)][2 * (i) + 1]]; \
        (d) = rotr64((d) ^ (a), 16);                      \
        (c) = (c) + (d);                                  \
        (b) = rotr64((b) ^ (c), 63);                      \
    } while (0)

static void blake2b_compress(kova_blake2b_state_t* s, const uint8_t block[128], bool last) {
    uint64_t m[16];
    uint64_t v[16];
    for (int i = 0; i < 16; ++i) {
        m[i] = load_le64(block + (size_t)i * 8u);
    }
    for (int i = 0; i < 8; ++i) {
        v[i] = s->h[i];
        v[i + 8] = BLAKE2B_IV[i];
    }
    v[12] ^= s->t[0];
    v[13] ^= s->t[1];
    if (last) {
        v[14] = ~v[14];
    }
    for (int r = 0; r < 12; ++r) {
        B2B_G(r, 0, v[0], v[4], v[8], v[12]);
        B2B_G(r, 1, v[1], v[5], v[9], v[13]);
        B2B_G(r, 2, v[2], v[6], v[10], v[14]);
        B2B_G(r, 3, v[3], v[7], v[11], v[15]);
        B2B_G(r, 4, v[0], v[5], v[10], v[15]);
        B2B_G(r, 5, v[1], v[6], v[11], v[12]);
        B2B_G(r, 6, v[2], v[7], v[8], v[13]);
        B2B_G(r, 7, v[3], v[4], v[9], v[14]);
    }
    for (int i = 0; i < 8; ++i) {
        s->h[i] ^= v[i] ^ v[i + 8];
    }
    kova_rt_kdf_zeroize((uint8_t*)m, sizeof(m));
    kova_rt_kdf_zeroize((uint8_t*)v, sizeof(v));
}

static void blake2b_init(kova_blake2b_state_t* s, size_t outlen) {
    memset(s, 0, sizeof(*s));
    for (int i = 0; i < 8; ++i) {
        s->h[i] = BLAKE2B_IV[i];
    }
    s->h[0] ^= 0x01010000ULL ^ (uint64_t)outlen;
    s->outlen = outlen;
}

static void blake2b_inc_counter(kova_blake2b_state_t* s, uint64_t inc) {
    s->t[0] += inc;
    if (s->t[0] < inc) {
        s->t[1] += 1;
    }
}

static void blake2b_update(kova_blake2b_state_t* s, const uint8_t* in, size_t len) {
    if (len == 0) return;
    while (len > 0) {
        if (s->buflen == 128) {
            blake2b_inc_counter(s, 128);
            blake2b_compress(s, s->buf, false);
            s->buflen = 0;
        }
        size_t take = 128 - s->buflen;
        if (len < take) take = len;
        memcpy(s->buf + s->buflen, in, take);
        s->buflen += take;
        in += take;
        len -= take;
    }
}

static void blake2b_update_le32(kova_blake2b_state_t* s, uint32_t v) {
    uint8_t tmp[4];
    store_le32(tmp, v);
    blake2b_update(s, tmp, 4);
}

static void blake2b_final(kova_blake2b_state_t* s, uint8_t* out) {
    blake2b_inc_counter(s, (uint64_t)s->buflen);
    if (s->buflen < 128) {
        memset(s->buf + s->buflen, 0, 128 - s->buflen);
    }
    blake2b_compress(s, s->buf, true);
    uint8_t digest[64];
    for (int i = 0; i < 8; ++i) {
        store_le64(digest + (size_t)i * 8u, s->h[i]);
    }
    memcpy(out, digest, s->outlen);
    kova_rt_kdf_zeroize(digest, sizeof(digest));
    kova_rt_kdf_zeroize((uint8_t*)s, sizeof(*s));
}

static void blake2b_once(const uint8_t* in, size_t in_len, uint8_t* out, size_t out_len) {
    kova_blake2b_state_t st;
    blake2b_init(&st, out_len);
    blake2b_update(&st, in, in_len);
    blake2b_final(&st, out);
}

/* RFC 9106 Section 3.3 variable-length hash H'(X, out_len). */
static void blake2b_long(uint8_t* out, size_t out_len, const uint8_t* in, size_t in_len) {
    uint8_t len_le[4];
    store_le32(len_le, (uint32_t)out_len);
    if (out_len <= 64) {
        kova_blake2b_state_t st;
        blake2b_init(&st, out_len);
        blake2b_update(&st, len_le, 4);
        blake2b_update(&st, in, in_len);
        blake2b_final(&st, out);
        return;
    }

    uint8_t v_buf[64];
    kova_blake2b_state_t st;
    blake2b_init(&st, 64);
    blake2b_update(&st, len_le, 4);
    blake2b_update(&st, in, in_len);
    blake2b_final(&st, v_buf);

    memcpy(out, v_buf, 32);
    size_t produced = 32;
    size_t remaining = out_len - 32;

    while (remaining > 64) {
        uint8_t next_v[64];
        blake2b_once(v_buf, 64, next_v, 64);
        memcpy(v_buf, next_v, 64);
        kova_rt_kdf_zeroize(next_v, sizeof(next_v));
        memcpy(out + produced, v_buf, 32);
        produced += 32;
        remaining -= 32;
    }
    blake2b_once(v_buf, 64, out + produced, remaining);
    kova_rt_kdf_zeroize(v_buf, sizeof(v_buf));
}

/* ========================================================================== */
/* RFC 9106 Section 3.5 Compression Function G(X, Y)                          */
/* ========================================================================== */

static inline uint64_t fblamka(uint64_t x, uint64_t y) {
    const uint64_t m = 0xffffffffULL;
    const uint64_t xy = (x & m) * (y & m);
    return x + y + 2ULL * xy;
}

#define ARGON2_GB(a, b, c, d)          \
    do {                               \
        (a) = fblamka((a), (b));       \
        (d) = rotr64((d) ^ (a), 32);   \
        (c) = fblamka((c), (d));       \
        (b) = rotr64((b) ^ (c), 24);   \
        (a) = fblamka((a), (b));       \
        (d) = rotr64((d) ^ (a), 16);   \
        (c) = fblamka((c), (d));       \
        (b) = rotr64((b) ^ (c), 63);   \
    } while (0)

#define BLAKE2_ROUND_NOMSG(v0, v1, v2, v3, v4, v5, v6, v7, v8, v9, v10, v11, v12, v13, v14, v15) \
    do {                                                                                           \
        ARGON2_GB(v0, v4, v8, v12);                                                                \
        ARGON2_GB(v1, v5, v9, v13);                                                                \
        ARGON2_GB(v2, v6, v10, v14);                                                               \
        ARGON2_GB(v3, v7, v11, v15);                                                               \
        ARGON2_GB(v0, v5, v10, v15);                                                               \
        ARGON2_GB(v1, v6, v11, v12);                                                               \
        ARGON2_GB(v2, v7, v8, v13);                                                                \
        ARGON2_GB(v3, v4, v9, v14);                                                                \
    } while (0)

static void fill_block(
    const kova_argon2_block_t* prev_block,
    const kova_argon2_block_t* ref_block,
    kova_argon2_block_t* next_block,
    bool with_xor) {
    kova_argon2_block_t block_r;
    kova_argon2_block_t block_tmp;

    for (unsigned i = 0; i < KOVA_ARGON2_BLOCK_WORDS; ++i) {
        block_r.v[i] = ref_block->v[i] ^ prev_block->v[i];
        block_tmp.v[i] = block_r.v[i];
    }
    if (with_xor) {
        for (unsigned i = 0; i < KOVA_ARGON2_BLOCK_WORDS; ++i) {
            block_tmp.v[i] ^= next_block->v[i];
        }
    }

    /* Apply P row-wise (8 rows of 16 u64s). */
    for (unsigned i = 0; i < 8; ++i) {
        uint64_t* r = &block_r.v[16u * i];
        BLAKE2_ROUND_NOMSG(
            r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7],
            r[8], r[9], r[10], r[11], r[12], r[13], r[14], r[15]);
    }

    /* Apply P column-wise (8 columns of 8 pairs of u64s). */
    for (unsigned i = 0; i < 8; ++i) {
        unsigned c = 2u * i;
        BLAKE2_ROUND_NOMSG(
            block_r.v[c + 0], block_r.v[c + 1],
            block_r.v[c + 16], block_r.v[c + 17],
            block_r.v[c + 32], block_r.v[c + 33],
            block_r.v[c + 48], block_r.v[c + 49],
            block_r.v[c + 64], block_r.v[c + 65],
            block_r.v[c + 80], block_r.v[c + 81],
            block_r.v[c + 96], block_r.v[c + 97],
            block_r.v[c + 112], block_r.v[c + 113]);
    }

    for (unsigned i = 0; i < KOVA_ARGON2_BLOCK_WORDS; ++i) {
        next_block->v[i] = block_tmp.v[i] ^ block_r.v[i];
    }
    kova_rt_kdf_zeroize((uint8_t*)&block_r, sizeof(block_r));
    kova_rt_kdf_zeroize((uint8_t*)&block_tmp, sizeof(block_tmp));
}

static void next_addresses(
    kova_argon2_block_t* address_block,
    kova_argon2_block_t* input_block,
    const kova_argon2_block_t* zero_block) {
    input_block->v[6] += 1;
    fill_block(zero_block, input_block, address_block, false);
    fill_block(zero_block, address_block, address_block, false);
}

static uint32_t index_alpha(
    uint32_t pass,
    uint32_t slice,
    uint32_t index,
    uint32_t lane_length,
    uint32_t segment_length,
    uint32_t pseudo_rand,
    bool same_lane) {
    uint32_t ref_area_size;
    if (pass == 0) {
        if (slice == 0) {
            ref_area_size = index - 1u;
        } else if (same_lane) {
            ref_area_size = slice * segment_length + index - 1u;
        } else {
            ref_area_size = slice * segment_length - ((index == 0) ? 1u : 0u);
        }
    } else {
        if (same_lane) {
            ref_area_size = lane_length - segment_length + index - 1u;
        } else {
            ref_area_size = lane_length - segment_length - ((index == 0) ? 1u : 0u);
        }
    }

    uint64_t rel_pos = (uint64_t)pseudo_rand;
    rel_pos = (rel_pos * rel_pos) >> 32;
    rel_pos = (uint64_t)ref_area_size - 1ULL - (((uint64_t)ref_area_size * rel_pos) >> 32);

    uint32_t start_pos = 0;
    if (pass != 0 && slice != KOVA_ARGON2_SYNC_POINTS - 1u) {
        start_pos = (slice + 1u) * segment_length;
    }
    return (uint32_t)(((uint64_t)start_pos + rel_pos) % (uint64_t)lane_length);
}

static void load_block_from_bytes(kova_argon2_block_t* dst, const uint8_t src[KOVA_ARGON2_BLOCK_BYTES]) {
    for (unsigned i = 0; i < KOVA_ARGON2_BLOCK_WORDS; ++i) {
        dst->v[i] = load_le64(src + (size_t)i * 8u);
    }
}

static void store_block_to_bytes(uint8_t dst[KOVA_ARGON2_BLOCK_BYTES], const kova_argon2_block_t* src) {
    for (unsigned i = 0; i < KOVA_ARGON2_BLOCK_WORDS; ++i) {
        store_le64(dst + (size_t)i * 8u, src->v[i]);
    }
}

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
    size_t out_len) {
    if (variant > KOVA_ARGON2_ID) return KOVA_ARGON2_INVALID_PARAMS;
    if (parallelism == 0 || parallelism > KOVA_ARGON2_MAX_LANES) return KOVA_ARGON2_INVALID_PARAMS;
    if (iterations == 0) return KOVA_ARGON2_INVALID_PARAMS;
    if ((uint64_t)memory_kib < 8ULL * (uint64_t)parallelism) return KOVA_ARGON2_INVALID_PARAMS;
    if (salt_len < KOVA_ARGON2_MIN_SALT_LEN || salt_len > 0xffffffffULL || !salt) {
        return KOVA_ARGON2_INVALID_SALT;
    }
    if (out_len < KOVA_ARGON2_MIN_OUT_LEN || out_len > 0xffffffffULL || !out) {
        return KOVA_ARGON2_INVALID_OUTLEN;
    }
    if ((password_len > 0 && !password) || password_len > 0xffffffffULL) {
        return KOVA_ARGON2_INVALID_PARAMS;
    }
    if ((secret_len > 0 && !secret) || secret_len > 0xffffffffULL) {
        return KOVA_ARGON2_INVALID_PARAMS;
    }
    if ((ad_len > 0 && !ad) || ad_len > 0xffffffffULL) {
        return KOVA_ARGON2_INVALID_PARAMS;
    }

    /* Compute memory layout: m' = 4 * p * floor(m / (4 * p)). */
    uint32_t segment_length = memory_kib / (KOVA_ARGON2_SYNC_POINTS * parallelism);
    if (segment_length < 2u) return KOVA_ARGON2_INVALID_PARAMS;
    uint32_t lane_length = segment_length * KOVA_ARGON2_SYNC_POINTS;
    uint64_t total_blocks_64 = (uint64_t)lane_length * (uint64_t)parallelism;
    if (total_blocks_64 > (uint64_t)(SIZE_MAX / sizeof(kova_argon2_block_t))) {
        return KOVA_ARGON2_OUT_OF_MEMORY;
    }
    uint32_t memory_blocks = (uint32_t)total_blocks_64;

    kova_argon2_block_t* memory = (kova_argon2_block_t*)calloc(
        (size_t)memory_blocks, sizeof(kova_argon2_block_t));
    if (!memory) {
        return KOVA_ARGON2_OUT_OF_MEMORY;
    }

    /* Compute H_0 (RFC 9106 Section 3.2). */
    uint8_t h0_seed[KOVA_ARGON2_PREHASH_DIGEST + 8];
    kova_blake2b_state_t b2;
    blake2b_init(&b2, KOVA_ARGON2_PREHASH_DIGEST);
    blake2b_update_le32(&b2, parallelism);
    blake2b_update_le32(&b2, (uint32_t)out_len);
    blake2b_update_le32(&b2, memory_kib);
    blake2b_update_le32(&b2, iterations);
    blake2b_update_le32(&b2, KOVA_ARGON2_VERSION);
    blake2b_update_le32(&b2, variant);
    blake2b_update_le32(&b2, (uint32_t)password_len);
    if (password_len > 0) blake2b_update(&b2, password, password_len);
    blake2b_update_le32(&b2, (uint32_t)salt_len);
    blake2b_update(&b2, salt, salt_len);
    blake2b_update_le32(&b2, (uint32_t)secret_len);
    if (secret_len > 0) blake2b_update(&b2, secret, secret_len);
    blake2b_update_le32(&b2, (uint32_t)ad_len);
    if (ad_len > 0) blake2b_update(&b2, ad, ad_len);
    blake2b_final(&b2, h0_seed);

    /* Fill first two blocks of every lane. */
    uint8_t block_bytes[KOVA_ARGON2_BLOCK_BYTES];
    for (uint32_t lane = 0; lane < parallelism; ++lane) {
        store_le32(h0_seed + KOVA_ARGON2_PREHASH_DIGEST + 4, lane);

        store_le32(h0_seed + KOVA_ARGON2_PREHASH_DIGEST, 0u);
        blake2b_long(block_bytes, KOVA_ARGON2_BLOCK_BYTES, h0_seed, sizeof(h0_seed));
        load_block_from_bytes(&memory[(size_t)lane * lane_length + 0u], block_bytes);

        store_le32(h0_seed + KOVA_ARGON2_PREHASH_DIGEST, 1u);
        blake2b_long(block_bytes, KOVA_ARGON2_BLOCK_BYTES, h0_seed, sizeof(h0_seed));
        load_block_from_bytes(&memory[(size_t)lane * lane_length + 1u], block_bytes);
    }
    kova_rt_kdf_zeroize(h0_seed, sizeof(h0_seed));

    /* Fill all slices across all passes and lanes. */
    kova_argon2_block_t zero_block;
    kova_argon2_block_t input_block;
    kova_argon2_block_t address_block;
    memset(&zero_block, 0, sizeof(zero_block));

    for (uint32_t pass = 0; pass < iterations; ++pass) {
        for (uint32_t slice = 0; slice < KOVA_ARGON2_SYNC_POINTS; ++slice) {
            for (uint32_t lane = 0; lane < parallelism; ++lane) {
                bool data_independent = (variant == KOVA_ARGON2_I) ||
                    (variant == KOVA_ARGON2_ID && pass == 0 && slice < KOVA_ARGON2_SYNC_POINTS / 2u);
                if (data_independent) {
                    memset(&input_block, 0, sizeof(input_block));
                    input_block.v[0] = pass;
                    input_block.v[1] = lane;
                    input_block.v[2] = slice;
                    input_block.v[3] = memory_blocks;
                    input_block.v[4] = iterations;
                    input_block.v[5] = variant;
                    if (pass == 0 && slice == 0) {
                        next_addresses(&address_block, &input_block, &zero_block);
                    }
                }

                uint32_t start_idx = (pass == 0 && slice == 0) ? 2u : 0u;
                size_t curr_offset = (size_t)lane * lane_length + (size_t)slice * segment_length + start_idx;
                size_t prev_offset = (curr_offset % lane_length == 0)
                    ? (curr_offset + lane_length - 1u)
                    : (curr_offset - 1u);

                for (uint32_t i = start_idx; i < segment_length; ++i) {
                    if (curr_offset % lane_length == 1u) {
                        prev_offset = curr_offset - 1u;
                    }
                    uint64_t pseudo_rand;
                    if (data_independent) {
                        if (i % KOVA_ARGON2_BLOCK_WORDS == 0) {
                            next_addresses(&address_block, &input_block, &zero_block);
                        }
                        pseudo_rand = address_block.v[i % KOVA_ARGON2_BLOCK_WORDS];
                    } else {
                        pseudo_rand = memory[prev_offset].v[0];
                    }

                    uint32_t ref_lane = (uint32_t)((pseudo_rand >> 32) % (uint64_t)parallelism);
                    if (pass == 0 && slice == 0) {
                        ref_lane = lane;
                    }
                    uint32_t ref_index = index_alpha(
                        pass, slice, i, lane_length, segment_length,
                        (uint32_t)(pseudo_rand & 0xffffffffULL),
                        ref_lane == lane);
                    size_t ref_offset = (size_t)ref_lane * lane_length + ref_index;

                    fill_block(&memory[prev_offset], &memory[ref_offset], &memory[curr_offset], pass > 0);
                    prev_offset = curr_offset;
                    curr_offset += 1;
                }
            }
        }
    }

    /* Finalize: XOR last block of every lane and compute H'(C, out_len). */
    kova_argon2_block_t final_block = memory[lane_length - 1u];
    for (uint32_t lane = 1; lane < parallelism; ++lane) {
        const kova_argon2_block_t* last = &memory[(size_t)lane * lane_length + (lane_length - 1u)];
        for (unsigned i = 0; i < KOVA_ARGON2_BLOCK_WORDS; ++i) {
            final_block.v[i] ^= last->v[i];
        }
    }

    store_block_to_bytes(block_bytes, &final_block);
    blake2b_long(out, out_len, block_bytes, KOVA_ARGON2_BLOCK_BYTES);

    /* Zeroize all sensitive state before releasing memory. */
    kova_rt_kdf_zeroize(block_bytes, sizeof(block_bytes));
    kova_rt_kdf_zeroize((uint8_t*)&final_block, sizeof(final_block));
    kova_rt_kdf_zeroize((uint8_t*)&input_block, sizeof(input_block));
    kova_rt_kdf_zeroize((uint8_t*)&address_block, sizeof(address_block));
    kova_rt_kdf_zeroize((uint8_t*)memory, (size_t)memory_blocks * sizeof(kova_argon2_block_t));
    free(memory);
    return KOVA_ARGON2_OK;
}

#endif
