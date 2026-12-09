/* RFC 8439, with the IETF 96-bit nonce and 32-bit block counter. */
#include "crypto_internal.h"

static uint32_t rotl32(uint32_t value, unsigned count) {
    return (value << count) | (value >> (32 - count));
}

static void quarter_round(uint32_t* a, uint32_t* b, uint32_t* c, uint32_t* d) {
    *a += *b; *d = rotl32(*d ^ *a, 16);
    *c += *d; *b = rotl32(*b ^ *c, 12);
    *a += *b; *d = rotl32(*d ^ *a, 8);
    *c += *d; *b = rotl32(*b ^ *c, 7);
}

static void chacha_block(uint8_t block[64], const uint8_t* key, const uint8_t* nonce, uint32_t counter) {
    uint32_t initial[16] = {0x61707865, 0x3320646e, 0x79622d32, 0x6b206574};
    for (size_t i = 0; i < 8; ++i) initial[4 + i] = crypto_load32_le(key + 4 * i);
    initial[12] = counter;
    for (size_t i = 0; i < 3; ++i) initial[13 + i] = crypto_load32_le(nonce + 4 * i);
    uint32_t x[16];
    for (size_t i = 0; i < 16; ++i) x[i] = initial[i];

    for (unsigned i = 0; i < 10; ++i) {
        quarter_round(&x[0], &x[4], &x[8], &x[12]);
        quarter_round(&x[1], &x[5], &x[9], &x[13]);
        quarter_round(&x[2], &x[6], &x[10], &x[14]);
        quarter_round(&x[3], &x[7], &x[11], &x[15]);
        quarter_round(&x[0], &x[5], &x[10], &x[15]);
        quarter_round(&x[1], &x[6], &x[11], &x[12]);
        quarter_round(&x[2], &x[7], &x[8], &x[13]);
        quarter_round(&x[3], &x[4], &x[9], &x[14]);
    }
    for (size_t i = 0; i < 16; ++i) crypto_store32_le(block + 4 * i, x[i] + initial[i]);
    keel_rt_crypto_zeroize((uint8_t*)x, sizeof(x));
    keel_rt_crypto_zeroize((uint8_t*)initial, sizeof(initial));
}

static void chacha_xor(const uint8_t* key, const uint8_t* nonce, const uint8_t* in,
                       uint8_t* out, size_t len) {
    uint8_t block[64];
    uint32_t counter = 1;
    while (len) {
        chacha_block(block, key, nonce, counter++);
        size_t count = len < sizeof(block) ? len : sizeof(block);
        for (size_t i = 0; i < count; ++i) out[i] = in[i] ^ block[i];
        in += count;
        out += count;
        len -= count;
    }
    keel_rt_crypto_zeroize(block, sizeof(block));
}

/* Five radix-2^26 limbs. Intermediates fit in 64 bits with the clamped r.
 * Reduce inline by folding carries out of bit 130 back in as multiples of 5. */
enum { POLY_MASK = 0x3ffffff };
typedef struct {
    uint32_t r[5];
    uint32_t h[5];
} poly1305;

static void poly_block(poly1305* ctx, const uint8_t block[16]) {
    const uint32_t r0 = ctx->r[0], r1 = ctx->r[1], r2 = ctx->r[2], r3 = ctx->r[3], r4 = ctx->r[4];
    const uint32_t s1 = r1 * 5, s2 = r2 * 5, s3 = r3 * 5, s4 = r4 * 5;
    const uint64_t h0 = ctx->h[0] + (crypto_load32_le(block) & POLY_MASK);
    const uint64_t h1 = ctx->h[1] + ((crypto_load32_le(block + 3) >> 2) & POLY_MASK);
    const uint64_t h2 = ctx->h[2] + ((crypto_load32_le(block + 6) >> 4) & POLY_MASK);
    const uint64_t h3 = ctx->h[3] + ((crypto_load32_le(block + 9) >> 6) & POLY_MASK);
    const uint64_t h4 = ctx->h[4] + (crypto_load32_le(block + 12) >> 8) + (1u << 24);

    uint64_t d0 = h0*r0 + h1*s4 + h2*s3 + h3*s2 + h4*s1;
    uint64_t d1 = h0*r1 + h1*r0 + h2*s4 + h3*s3 + h4*s2;
    uint64_t d2 = h0*r2 + h1*r1 + h2*r0 + h3*s4 + h4*s3;
    uint64_t d3 = h0*r3 + h1*r2 + h2*r1 + h3*r0 + h4*s4;
    uint64_t d4 = h0*r4 + h1*r3 + h2*r2 + h3*r1 + h4*r0;

    d1 += d0 >> 26;
    d2 += d1 >> 26;
    d3 += d2 >> 26;
    d4 += d3 >> 26;
    d0 = (d0 & POLY_MASK) + 5 * (d4 >> 26);
    ctx->h[0] = (uint32_t)d0 & POLY_MASK;
    ctx->h[1] = ((uint32_t)d1 & POLY_MASK) + (uint32_t)(d0 >> 26);
    ctx->h[2] = (uint32_t)d2 & POLY_MASK;
    ctx->h[3] = (uint32_t)d3 & POLY_MASK;
    ctx->h[4] = (uint32_t)d4 & POLY_MASK;
}

static void poly_padded(poly1305* ctx, const uint8_t* data, size_t len) {
    while (len >= 16) {
        poly_block(ctx, data);
        data += 16;
        len -= 16;
    }
    if (len) {
        uint8_t tail[16] = {0};
        for (size_t i = 0; i < len; ++i) tail[i] = data[i];
        poly_block(ctx, tail);
        keel_rt_crypto_zeroize(tail, sizeof(tail));
    }
}

static void poly_finish(poly1305* ctx, const uint8_t pad[16], uint8_t tag[16]) {
    uint32_t* h = ctx->h;
    for (size_t i = 1; i < 4; ++i) {
        h[i + 1] += h[i] >> 26;
        h[i] &= POLY_MASK;
    }
    h[0] += 5 * (h[4] >> 26);
    h[4] &= POLY_MASK;
    h[1] += h[0] >> 26;
    h[0] &= POLY_MASK;

    // h + 5 - 2^130 is h - p. Select it only if the subtraction did not borrow.
    uint32_t g[5];
    g[0] = h[0] + 5;
    for (size_t i = 1; i < 5; ++i) {
        g[i] = h[i] + (g[i - 1] >> 26);
        g[i - 1] &= POLY_MASK;
    }
    g[4] -= 1u << 26;
    const uint32_t mask = (g[4] >> 31) - 1u;
    for (size_t i = 0; i < 5; ++i) h[i] = (h[i] & ~mask) | (g[i] & mask);

    uint64_t sum = (uint32_t)(h[0] | h[1] << 26) + (uint64_t)crypto_load32_le(pad);
    crypto_store32_le(tag, (uint32_t)sum);
    sum = (uint32_t)(h[1] >> 6 | h[2] << 20) + (uint64_t)crypto_load32_le(pad + 4) + (sum >> 32);
    crypto_store32_le(tag + 4, (uint32_t)sum);
    sum = (uint32_t)(h[2] >> 12 | h[3] << 14) + (uint64_t)crypto_load32_le(pad + 8) + (sum >> 32);
    crypto_store32_le(tag + 8, (uint32_t)sum);
    sum = (uint32_t)(h[3] >> 18 | h[4] << 8) + (uint64_t)crypto_load32_le(pad + 12) + (sum >> 32);
    crypto_store32_le(tag + 12, (uint32_t)sum);
    keel_rt_crypto_zeroize((uint8_t*)g, sizeof(g));
}

static void chacha_tag(const uint8_t* key, const uint8_t* nonce, const uint8_t* aad,
                       size_t aad_len, const uint8_t* ciphertext, size_t len, uint8_t tag[16]) {
    uint8_t block[64];
    chacha_block(block, key, nonce, 0);
    poly1305 poly = {.r = {
        crypto_load32_le(block) & POLY_MASK,
        (crypto_load32_le(block + 3) >> 2) & 0x3ffff03,
        (crypto_load32_le(block + 6) >> 4) & 0x3ffc0ff,
        (crypto_load32_le(block + 9) >> 6) & 0x3f03fff,
        (crypto_load32_le(block + 12) >> 8) & 0x00fffff,
    }, .h = {0}};
    poly_padded(&poly, aad, aad_len);
    poly_padded(&poly, ciphertext, len);
    uint8_t lengths[16];
    crypto_store64_le(lengths, aad_len);
    crypto_store64_le(lengths + 8, len);
    poly_block(&poly, lengths);
    poly_finish(&poly, block + 16, tag);
    keel_rt_crypto_zeroize((uint8_t*)&poly, sizeof(poly));
    keel_rt_crypto_zeroize(block, sizeof(block));
}

int32_t keel_rt_crypto_chacha20_poly1305(int32_t seal, const uint8_t* key,
    const uint8_t* nonce, const uint8_t* aad, size_t aad_len,
    const uint8_t* input, size_t input_len, uint8_t* output, size_t output_len) {
    if (!crypto_aead_valid(seal, key, nonce, aad, aad_len, input, input_len, output, output_len,
                           UINT64_C(64) * UINT32_MAX))
        return KEEL_PROVIDER_INVALID;

    if (seal) {
        chacha_xor(key, nonce, input, output, input_len);
        chacha_tag(key, nonce, aad, aad_len, output, input_len, output + input_len);
    } else {
        uint8_t tag[16];
        chacha_tag(key, nonce, aad, aad_len, input, output_len, tag);
        const bool valid = crypto_tag_equal(tag, input + output_len);
        keel_rt_crypto_zeroize(tag, sizeof(tag));
        if (!valid) {
            keel_rt_crypto_zeroize(output, output_len);
            return KEEL_PROVIDER_AUTH;
        }
        chacha_xor(key, nonce, input, output, output_len);
    }
    return 0;
}
