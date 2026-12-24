/* Compatibility entry points for native embedders and older std.crypto
 * callers. Current Kova HKDF and JWT use the shared pure-Kova HMAC. */
#include "kova/runtime/rt_os_crypto.h"
#include "kova/runtime/rt_collections.h"
#include "rt_crypto_provider.h"

#include <inttypes.h>
#include <limits.h>
#include <stdio.h>
#include <string.h>

#if defined(KEEL_HAS_STATIC_CRYPTO)
#define OPENSSL_SUPPRESS_DEPRECATED
#include <openssl/crypto.h>
#include <openssl/evp.h>
#include <openssl/hmac.h>
#include <openssl/sha.h>
#else
#include "rt_wasm_crypto/crypto_internal.h"

typedef struct {
    uint32_t state[8];
    uint64_t bytes;
    uint8_t block[64];
} Sha256;

typedef struct {
    const uint8_t* data;
    size_t len;
} HmacSpan;

static uint32_t rotr32(uint32_t x, unsigned n) {
    return (x >> n) | (x << (32 - n));
}

/* FIPS 180-4 SHA-256 compression, using a rolling message schedule. */
static void sha256_compress(Sha256* ctx) {
    static const uint32_t round_constant[64] = {
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
        0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
        0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
        0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
        0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
        0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
        0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
    };
    uint32_t w[16];
    for (size_t i = 0; i < 16; ++i) {
        const uint8_t* p = ctx->block + 4 * i;
        w[i] = (uint32_t)p[0] << 24 | (uint32_t)p[1] << 16 | (uint32_t)p[2] << 8 | p[3];
    }
    uint32_t a = ctx->state[0], b = ctx->state[1], c = ctx->state[2], d = ctx->state[3];
    uint32_t e = ctx->state[4], f = ctx->state[5], g = ctx->state[6], h = ctx->state[7];
    for (size_t i = 0; i < 64; ++i) {
        size_t slot = i % 16;
        if (i >= 16) {
            uint32_t x = w[(i - 15) % 16], y = w[(i - 2) % 16];
            uint32_t s0 = rotr32(x, 7) ^ rotr32(x, 18) ^ (x >> 3);
            uint32_t s1 = rotr32(y, 17) ^ rotr32(y, 19) ^ (y >> 10);
            w[slot] += s0 + s1 + w[(i - 7) % 16];
        }
        uint32_t sum1 = rotr32(e, 6) ^ rotr32(e, 11) ^ rotr32(e, 25);
        uint32_t choice = (e & f) ^ (~e & g);
        uint32_t t1 = h + sum1 + choice + round_constant[i] + w[slot];
        uint32_t sum0 = rotr32(a, 2) ^ rotr32(a, 13) ^ rotr32(a, 22);
        uint32_t majority = (a & b) ^ (a & c) ^ (b & c);
        uint32_t t2 = sum0 + majority;
        h = g; g = f; f = e; e = d + t1;
        d = c; c = b; b = a; a = t1 + t2;
    }
    ctx->state[0] += a; ctx->state[1] += b; ctx->state[2] += c; ctx->state[3] += d;
    ctx->state[4] += e; ctx->state[5] += f; ctx->state[6] += g; ctx->state[7] += h;
    keel_rt_crypto_zeroize((uint8_t*)w, sizeof(w));
}

static void sha256_reset(Sha256* ctx) {
    *ctx = (Sha256){.state = {
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
        0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
    }};
}

static void sha256_update(Sha256* ctx, const uint8_t* data, size_t len) {
    while (len) {
        size_t used = (size_t)(ctx->bytes % sizeof(ctx->block));
        size_t count = sizeof(ctx->block) - used;
        if (count > len) count = len;
        memcpy(ctx->block + used, data, count);
        ctx->bytes += count;
        if (used + count == sizeof(ctx->block)) sha256_compress(ctx);
        data += count;
        len -= count;
    }
}

static void sha256_final(Sha256* ctx, uint8_t out[KEEL_SHA256_SIZE]) {
    size_t used = (size_t)(ctx->bytes % sizeof(ctx->block));
    size_t length_offset = sizeof(ctx->block) - 8;
    ctx->block[used++] = 0x80;
    if (used > length_offset) {
        memset(ctx->block + used, 0, sizeof(ctx->block) - used);
        sha256_compress(ctx);
        used = 0;
    }
    memset(ctx->block + used, 0, length_offset - used);
    crypto_store64_be(ctx->block + length_offset, ctx->bytes << 3);
    sha256_compress(ctx);
    for (size_t i = 0; i < KEEL_SHA256_SIZE; ++i)
        out[i] = (uint8_t)(ctx->state[i / 4] >> (8 * (3 - i % 4)));
    keel_rt_crypto_zeroize((uint8_t*)ctx, sizeof(*ctx));
}

/* RFC 2104 HMAC. Streaming spans keeps HKDF scratch independent of info length. */
static void portable_hmac_sha256(const uint8_t* key, size_t key_len, const HmacSpan* spans,
                                 size_t count, uint8_t out[KEEL_SHA256_SIZE]) {
    Sha256 ctx;
    uint8_t pad[sizeof(ctx.block)] = {0};
    uint8_t inner[KEEL_SHA256_SIZE];
    sha256_reset(&ctx);
    if (key_len > sizeof(pad)) {
        sha256_update(&ctx, key, key_len);
        sha256_final(&ctx, pad);
        sha256_reset(&ctx);
    } else if (key_len) {
        memcpy(pad, key, key_len);
    }

    for (size_t i = 0; i < sizeof(pad); ++i) pad[i] ^= 0x36;
    sha256_update(&ctx, pad, sizeof(pad));
    for (size_t i = 0; i < count; ++i) sha256_update(&ctx, spans[i].data, spans[i].len);
    sha256_final(&ctx, inner);

    for (size_t i = 0; i < sizeof(pad); ++i) pad[i] ^= 0x36 ^ 0x5c;
    sha256_reset(&ctx);
    sha256_update(&ctx, pad, sizeof(pad));
    sha256_update(&ctx, inner, sizeof(inner));
    sha256_final(&ctx, out);
    keel_rt_crypto_zeroize(inner, sizeof(inner));
    keel_rt_crypto_zeroize(pad, sizeof(pad));
}
#endif

static int32_t crypto_hmac_sha256(const uint8_t* key, size_t key_len, const uint8_t* data,
                                  size_t len, uint8_t out[KEEL_SHA256_SIZE]) {
    if (key_len > INT_MAX) return KEEL_CRYPTO_INVALID;
#if defined(KEEL_HAS_STATIC_CRYPTO)
    const uint8_t empty = 0;
    unsigned int written = 0;
    if (HMAC(EVP_sha256(), key ? key : &empty, (int)key_len, data ? data : &empty,
             len, out, &written) && written == KEEL_SHA256_SIZE) return 0;
    keel_rt_crypto_zeroize(out, KEEL_SHA256_SIZE);
    return KEEL_CRYPTO_BACKEND;
#else
    const HmacSpan span = {data, len};
    portable_hmac_sha256(key, key_len, &span, 1, out);
    return 0;
#endif
}

int32_t keel_crypto_hkdf_sha256_extract(const uint8_t* salt, size_t salt_len,
                                      const uint8_t* ikm, size_t ikm_len, uint8_t prk[32]) {
    if ((!salt && salt_len) || (!ikm && ikm_len) || !prk) return KEEL_CRYPTO_INVALID;
    uint8_t zero_salt[KEEL_SHA256_SIZE] = {0};
    return crypto_hmac_sha256(salt_len ? salt : zero_salt, salt_len ? salt_len : sizeof(zero_salt),
                              ikm, ikm_len, prk);
}

int32_t keel_crypto_hkdf_sha256_expand(const uint8_t* prk, size_t prk_len,
                                     const uint8_t* info, size_t info_len, uint8_t* out, size_t len) {
    if (!prk || prk_len < KEEL_SHA256_SIZE || prk_len > INT_MAX ||
        (!info && info_len) || (!out && len) || len > KEEL_HKDF_SHA256_MAX)
        return KEEL_CRYPTO_INVALID;
    if (!len) return 0;
#if defined(KEEL_HAS_STATIC_CRYPTO)
    HMAC_CTX* ctx = HMAC_CTX_new();
#endif
    uint8_t block[KEEL_SHA256_SIZE];
    size_t offset = 0;
    uint8_t counter = 1;
    int32_t status = 0;
    while (offset < len) {
#if defined(KEEL_HAS_STATIC_CRYPTO)
        unsigned int written = 0;
        if (!ctx || HMAC_Init_ex(ctx, prk, (int)prk_len, EVP_sha256(), NULL) != 1 ||
            (offset && HMAC_Update(ctx, block, sizeof(block)) != 1) ||
            (info_len && HMAC_Update(ctx, info, info_len) != 1) ||
            HMAC_Update(ctx, &counter, 1) != 1 ||
            HMAC_Final(ctx, block, &written) != 1 || written != sizeof(block)) {
            status = KEEL_CRYPTO_BACKEND;
            break;
        }
#else
        const HmacSpan spans[] = {{block, offset ? sizeof(block) : 0}, {info, info_len}, {&counter, 1}};
        portable_hmac_sha256(prk, prk_len, spans, sizeof(spans) / sizeof(spans[0]), block);
#endif
        size_t count = len - offset < sizeof(block) ? len - offset : sizeof(block);
        for (size_t i = 0; i < count; ++i) out[offset + i] = block[i];
        offset += count;
        ++counter;
    }
#if defined(KEEL_HAS_STATIC_CRYPTO)
    HMAC_CTX_free(ctx);
#endif
    keel_rt_crypto_zeroize(block, sizeof(block));
    if (status != 0) keel_rt_crypto_zeroize(out, len);
    return status;
}

int32_t keel_crypto_hkdf_sha256(const uint8_t* salt, size_t salt_len,
                              const uint8_t* ikm, size_t ikm_len, const uint8_t* info,
                              size_t info_len, uint8_t* out, size_t len) {
    uint8_t prk[KEEL_SHA256_SIZE];
    int32_t status = keel_crypto_hkdf_sha256_extract(salt, salt_len, ikm, ikm_len, prk);
    if (status == 0) status = keel_crypto_hkdf_sha256_expand(prk, sizeof(prk), info, info_len, out, len);
    keel_rt_crypto_zeroize(prk, sizeof(prk));
    return status;
}

int32_t keel_crypto_chacha20_poly1305_seal(const uint8_t key[32], const uint8_t nonce[12],
                                        const uint8_t* aad, size_t aad_len,
                                        const uint8_t* plain, size_t len, uint8_t* sealed) {
    if (!sealed || len > SIZE_MAX - KEEL_POLY1305_TAG_SIZE) return KEEL_CRYPTO_INVALID;
    return keel_rt_crypto_chacha20_poly1305(1, key, nonce, aad, aad_len, plain, len,
                                          sealed, len + KEEL_POLY1305_TAG_SIZE);
}

int32_t keel_crypto_chacha20_poly1305_open(const uint8_t key[32], const uint8_t nonce[12],
                                        const uint8_t* aad, size_t aad_len,
                                        const uint8_t* sealed, size_t len, uint8_t* plain) {
    if (!sealed || len < KEEL_POLY1305_TAG_SIZE) return KEEL_CRYPTO_INVALID;
    return keel_rt_crypto_chacha20_poly1305(0, key, nonce, aad, aad_len, sealed, len,
                                          plain, len - KEEL_POLY1305_TAG_SIZE);
}

static uint8_t* crypto_buffer(int64_t handle) { return (uint8_t*)keel_bytes_data(handle); }
static size_t crypto_size(int64_t handle) { return (size_t)keel_bytes_len(handle); }

static void crypto_wipe_buffer(int64_t out) {
    if (!out) return;
    keel_rt_crypto_zeroize(crypto_buffer(out), crypto_size(out));
    keel_bytes_commit(out, 0);
}

static int32_t crypto_commit(int64_t out, int32_t status, size_t size) {
    if (status == 0) keel_bytes_commit(out, (int64_t)size);
    return status;
}

int32_t keel_crypto_hkdf_extract_buffer(int64_t salt, int64_t ikm, int64_t out) {
    if (!out || !salt || !ikm || salt == out || ikm == out) return KEEL_CRYPTO_INVALID;
    crypto_wipe_buffer(out);
    if (keel_bytes_capacity(out) < KEEL_SHA256_SIZE) return KEEL_CRYPTO_INVALID;
    return crypto_commit(out, keel_crypto_hkdf_sha256_extract(crypto_buffer(salt), crypto_size(salt),
                         crypto_buffer(ikm), crypto_size(ikm), crypto_buffer(out)), KEEL_SHA256_SIZE);
}

int32_t keel_crypto_hkdf_expand_buffer(int64_t prk, int64_t info, int64_t out) {
    if (!out || !prk || !info || prk == out || info == out) return KEEL_CRYPTO_INVALID;
    crypto_wipe_buffer(out);
    size_t count = (size_t)keel_bytes_capacity(out);
    return crypto_commit(out, keel_crypto_hkdf_sha256_expand(crypto_buffer(prk), crypto_size(prk),
                         crypto_buffer(info), crypto_size(info), crypto_buffer(out), count), count);
}

int32_t keel_crypto_aead_buffer(int32_t seal, int64_t key, int64_t nonce, int64_t aad,
                               int64_t input, int64_t out) {
    if (!key || !nonce || !aad || !input || !out || out == key || out == nonce ||
        out == aad || out == input) return KEEL_CRYPTO_INVALID;
    crypto_wipe_buffer(out);
    if (crypto_size(key) != KEEL_CHACHA20_KEY_SIZE || crypto_size(nonce) != KEEL_CHACHA20_NONCE_SIZE)
        return KEEL_CRYPTO_INVALID;
    size_t in_len = crypto_size(input);
    if (seal ? in_len > SIZE_MAX - KEEL_POLY1305_TAG_SIZE : in_len < KEEL_POLY1305_TAG_SIZE)
        return KEEL_CRYPTO_INVALID;
    size_t out_len = seal ? in_len + KEEL_POLY1305_TAG_SIZE : in_len - KEEL_POLY1305_TAG_SIZE;
    if (out_len > (size_t)keel_bytes_capacity(out)) return KEEL_CRYPTO_INVALID;
    int32_t status = seal ? keel_crypto_chacha20_poly1305_seal(crypto_buffer(key), crypto_buffer(nonce),
                              crypto_buffer(aad), crypto_size(aad), crypto_buffer(input), in_len, crypto_buffer(out))
                          : keel_crypto_chacha20_poly1305_open(crypto_buffer(key), crypto_buffer(nonce),
                              crypto_buffer(aad), crypto_size(aad), crypto_buffer(input), in_len, crypto_buffer(out));
    return crypto_commit(out, status, out_len);
}

enum { JWT_HS256_SIGNATURE_LEN = 43 };

static const char jwt_alphabet[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";

static void jwt_base64url_encode(const uint8_t* in, size_t len, uint8_t* out) {
    unsigned bits = 0, accumulator = 0;
    for (size_t i = 0; i < len; ++i) {
        accumulator = (accumulator << 8) | in[i];
        bits += 8;
        while (bits >= 6) {
            bits -= 6;
            *out++ = (uint8_t)jwt_alphabet[(accumulator >> bits) & 63];
        }
    }
    if (bits) *out = (uint8_t)jwt_alphabet[(accumulator << (6 - bits)) & 63];
}

static int jwt_base64url_value(unsigned char ch) {
    if (ch >= 'A' && ch <= 'Z') return ch - 'A';
    if (ch >= 'a' && ch <= 'z') return ch - 'a' + 26;
    if (ch >= '0' && ch <= '9') return ch - '0' + 52;
    if (ch == '-') return 62;
    if (ch == '_') return 63;
    return -1;
}

static bool jwt_base64url_decode(const uint8_t* in, size_t len, uint8_t* out) {
    unsigned accumulator = 0, bits = 0;
    for (size_t i = 0; i < len; ++i) {
        int digit = jwt_base64url_value(in[i]);
        if (digit < 0) return false;
        accumulator = (accumulator << 6) | (unsigned)digit;
        bits += 6;
        if (bits >= 8) {
            bits -= 8;
            *out++ = (uint8_t)(accumulator >> bits);
        }
    }
    return (accumulator & ((1U << bits) - 1)) == 0;
}

int32_t keel_crypto_jwt_base64url(int32_t encode, const char* text, int64_t len,
                                 int64_t start, int64_t end, int64_t out) {
    if (!text || !out || start < 0 || end < start || end > len || (uint64_t)len > SIZE_MAX)
        return KEEL_CRYPTO_INVALID;
    crypto_wipe_buffer(out);
    size_t input_len = (size_t)(end - start);
    const uint8_t* input = (const uint8_t*)text + start;
    size_t capacity = (size_t)keel_bytes_capacity(out);
    uint8_t* output = crypto_buffer(out);
    size_t size;
    if (encode) {
        size_t extra = (input_len % 3) ? input_len % 3 + 1 : 0;
        if (input_len / 3 > (SIZE_MAX - extra) / 4) return KEEL_CRYPTO_INVALID;
        size = input_len / 3 * 4 + extra;
        if (size > capacity) return KEEL_CRYPTO_INVALID;
        jwt_base64url_encode(input, input_len, output);
    } else {
        if (!input_len || input_len % 4 == 1) return KEEL_CRYPTO_INVALID;
        size = input_len / 4 * 3 + input_len % 4 * 3 / 4;
        if (size > capacity || !jwt_base64url_decode(input, input_len, output)) return KEEL_CRYPTO_INVALID;
    }
    return crypto_commit(out, 0, size);
}

int64_t keel_crypto_jwt_find_dot(const char* text, int64_t len, int64_t start) {
    if (!text || start < 0 || start >= len || (uint64_t)len > SIZE_MAX) return -1;
    const char* dot = memchr(text + start, '.', (size_t)(len - start));
    return dot ? dot - text : -1;
}

static int32_t jwt_signature(const char* input, int64_t input_len, const char* secret,
                              int64_t secret_len, uint8_t signature[JWT_HS256_SIGNATURE_LEN]) {
    if (!input || input_len <= 0 || (uint64_t)input_len > SIZE_MAX ||
        !secret || secret_len <= 0 || (uint64_t)secret_len > SIZE_MAX) return KEEL_CRYPTO_INVALID;
    uint8_t digest[KEEL_SHA256_SIZE];
    int32_t status = crypto_hmac_sha256((const uint8_t*)secret, (size_t)secret_len,
                                       (const uint8_t*)input, (size_t)input_len, digest);
    if (status != 0) return status;

    jwt_base64url_encode(digest, sizeof(digest), signature);
    keel_rt_crypto_zeroize(digest, sizeof(digest));
    return 0;
}

int32_t keel_crypto_jwt_signature(const char* signing_input, int64_t input_len,
                                  const char* secret, int64_t secret_len, int64_t out) {
    if (!out) return KEEL_CRYPTO_INVALID;
    crypto_wipe_buffer(out);
    if (keel_bytes_capacity(out) < JWT_HS256_SIGNATURE_LEN) return KEEL_CRYPTO_INVALID;
    return crypto_commit(out, jwt_signature(signing_input, input_len, secret, secret_len,
                         crypto_buffer(out)), JWT_HS256_SIGNATURE_LEN);
}

static bool jwt_signature_equal(const uint8_t* expected, const char* provided) {
    unsigned diff = 0;
    for (size_t i = 0; i < JWT_HS256_SIGNATURE_LEN; ++i)
        diff |= expected[i] ^ (unsigned char)provided[i];
    return diff == 0;
}

int32_t keel_crypto_jwt_verify_signature(const char* token, int64_t token_len, int64_t input_len,
                                         const char* secret, int64_t secret_len) {
    if (!token || input_len <= 0 || token_len <= input_len || (uint64_t)token_len > SIZE_MAX ||
        token_len - input_len != JWT_HS256_SIGNATURE_LEN + 1 || token[input_len] != '.')
        return KEEL_CRYPTO_AUTH;
    uint8_t expected[JWT_HS256_SIGNATURE_LEN];
    int32_t status = jwt_signature(token, input_len, secret, secret_len, expected);
    if (status == 0 && !jwt_signature_equal(expected, token + input_len + 1))
        status = KEEL_CRYPTO_AUTH;
    keel_rt_crypto_zeroize(expected, sizeof(expected));
    return status;
}

static bool jwt_digit(char ch) { return ch >= '0' && ch <= '9'; }

int32_t keel_crypto_jwt_compare_date(const char* text, int64_t len, int64_t now) {
    if (!text || len < 1 || (uint64_t)len > SIZE_MAX || now <= 0) return 2;
    int64_t at = 0;
    bool negative = text[at] == '-';
    if (negative) ++at;
    int64_t start = at;
    while (at < len && jwt_digit(text[at])) ++at;
    int64_t whole = at - start;
    if (whole == 0 || (whole > 1 && text[start] == '0')) return 2;
    if (at < len && text[at] == '.') {
        int64_t fraction = ++at;
        while (at < len && jwt_digit(text[at])) ++at;
        if (fraction == at) return 2;
    }
    int64_t mantissa_end = at;
    int64_t exponent = 0;
    if (at < len && (text[at] == 'e' || text[at] == 'E')) {
        ++at;
        bool down = at < len && text[at] == '-';
        if (at < len && (down || text[at] == '+')) ++at;
        if (at == len || !jwt_digit(text[at])) return 2;
        // Once the exponent exceeds the entire input length plus the maximum
        // number of Unix-second digits, its precise value cannot affect ordering.
        int64_t limit = len > INT64_MAX - 20 ? INT64_MAX : len + 20;
        while (at < len && jwt_digit(text[at])) {
            int digit = text[at++] - '0';
            exponent = exponent > (limit - digit) / 10 ? limit : exponent * 10 + digit;
        }
        if (down) exponent = -exponent;
    }
    if (at != len) return 2;
    if (negative) return -1;

    int64_t first = start;
    int64_t places = whole;
    while (first < mantissa_end && (text[first] == '0' || text[first] == '.')) {
        if (text[first++] != '.') --places;
    }
    if (first == mantissa_end) return -1; // zero
    if (exponent > 0 && places > INT64_MAX - exponent) return 1;
    if (exponent < 0 && places < INT64_MIN - exponent) return -1;
    places += exponent;

    char seconds[20];
    int digits = snprintf(seconds, sizeof(seconds), "%" PRId64, now);
    if (places != digits) return places < digits ? -1 : 1;

    for (int i = 0; i < digits; ++i) {
        if (first < mantissa_end && text[first] == '.') ++first;
        char digit = first < mantissa_end ? text[first++] : '0';
        if (digit != seconds[i]) return digit < seconds[i] ? -1 : 1;
    }
    while (first < mantissa_end) {
        if (text[first] != '0' && text[first] != '.') return 1;
        ++first;
    }
    return 0;
}

#if defined(KEEL_HAS_STATIC_CRYPTO)
int32_t keel_rt_crypto_provider_active(void) {
    return 1;
}

typedef union {
    SHA_CTX ctx;
    uint64_t raw[KEEL_CRYPTO_SHA_CTX_WORDS];
} KeelSha1Ctx;

typedef union {
    SHA256_CTX ctx;
    uint64_t raw[KEEL_CRYPTO_SHA_CTX_WORDS];
} KeelSha256Ctx;

typedef char keel_sha1_ctx_size_check[
    sizeof(SHA_CTX) <= sizeof(uint64_t) * KEEL_CRYPTO_SHA_CTX_WORDS ? 1 : -1];
typedef char keel_sha256_ctx_size_check[
    sizeof(SHA256_CTX) <= sizeof(uint64_t) * KEEL_CRYPTO_SHA_CTX_WORDS ? 1 : -1];

int32_t keel_rt_crypto_sha1(const uint8_t* input, size_t len, uint8_t output[20]) {
    if (!output || (!input && len > 0)) return KEEL_PROVIDER_INVALID;
    const uint8_t empty = 0;
    if (SHA1(input ? input : &empty, len, output) != NULL) {
        return 0;
    }
    OPENSSL_cleanse(output, 20);
    return KEEL_PROVIDER_SYSTEM;
}

int32_t keel_rt_crypto_sha1_init(uint64_t state[KEEL_CRYPTO_SHA_CTX_WORDS]) {
    if (!state) return KEEL_PROVIDER_INVALID;
    KeelSha1Ctx local;
    memset(&local, 0, sizeof(local));
    if (SHA1_Init(&local.ctx) == 1) {
        memcpy(state, local.raw, sizeof(local.raw));
        OPENSSL_cleanse(&local, sizeof(local));
        return 0;
    }
    OPENSSL_cleanse(&local, sizeof(local));
    memset(state, 0, sizeof(local.raw));
    return KEEL_PROVIDER_SYSTEM;
}

int32_t keel_rt_crypto_sha1_update(uint64_t state[KEEL_CRYPTO_SHA_CTX_WORDS],
    const uint8_t* input, size_t len) {
    if (!state || (!input && len > 0)) return KEEL_PROVIDER_INVALID;
    if (len == 0) return 0;
    KeelSha1Ctx local;
    memcpy(local.raw, state, sizeof(local.raw));
    int ok = SHA1_Update(&local.ctx, input, len);
    if (ok == 1) {
        memcpy(state, local.raw, sizeof(local.raw));
    }
    OPENSSL_cleanse(&local, sizeof(local));
    return ok == 1 ? 0 : KEEL_PROVIDER_SYSTEM;
}

int32_t keel_rt_crypto_sha1_final(const uint64_t state[KEEL_CRYPTO_SHA_CTX_WORDS],
    uint8_t output[20]) {
    if (!state || !output) return KEEL_PROVIDER_INVALID;
    KeelSha1Ctx local;
    memcpy(local.raw, state, sizeof(local.raw));
    int ok = SHA1_Final(output, &local.ctx);
    OPENSSL_cleanse(&local, sizeof(local));
    if (ok == 1) return 0;
    OPENSSL_cleanse(output, 20);
    return KEEL_PROVIDER_SYSTEM;
}

int32_t keel_rt_crypto_sha256(const uint8_t* input, size_t len, uint8_t output[32]) {
    if (!output || (!input && len > 0)) return KEEL_PROVIDER_INVALID;
    const uint8_t empty = 0;
    if (SHA256(input ? input : &empty, len, output) != NULL) {
        return 0;
    }
    OPENSSL_cleanse(output, 32);
    return KEEL_PROVIDER_SYSTEM;
}

int32_t keel_rt_crypto_sha256_init(uint64_t state[KEEL_CRYPTO_SHA_CTX_WORDS]) {
    if (!state) return KEEL_PROVIDER_INVALID;
    KeelSha256Ctx local;
    memset(&local, 0, sizeof(local));
    if (SHA256_Init(&local.ctx) == 1) {
        memcpy(state, local.raw, sizeof(local.raw));
        OPENSSL_cleanse(&local, sizeof(local));
        return 0;
    }
    OPENSSL_cleanse(&local, sizeof(local));
    memset(state, 0, sizeof(local.raw));
    return KEEL_PROVIDER_SYSTEM;
}

int32_t keel_rt_crypto_sha256_update(uint64_t state[KEEL_CRYPTO_SHA_CTX_WORDS],
    const uint8_t* input, size_t len) {
    if (!state || (!input && len > 0)) return KEEL_PROVIDER_INVALID;
    if (len == 0) return 0;
    KeelSha256Ctx local;
    memcpy(local.raw, state, sizeof(local.raw));
    int ok = SHA256_Update(&local.ctx, input, len);
    if (ok == 1) {
        memcpy(state, local.raw, sizeof(local.raw));
    }
    OPENSSL_cleanse(&local, sizeof(local));
    return ok == 1 ? 0 : KEEL_PROVIDER_SYSTEM;
}

int32_t keel_rt_crypto_sha256_final(const uint64_t state[KEEL_CRYPTO_SHA_CTX_WORDS],
    uint8_t output[32]) {
    if (!state || !output) return KEEL_PROVIDER_INVALID;
    KeelSha256Ctx local;
    memcpy(local.raw, state, sizeof(local.raw));
    int ok = SHA256_Final(output, &local.ctx);
    OPENSSL_cleanse(&local, sizeof(local));
    if (ok == 1) return 0;
    OPENSSL_cleanse(output, 32);
    return KEEL_PROVIDER_SYSTEM;
}

int32_t keel_rt_crypto_hmac_sha256(const uint8_t* key, size_t key_len,
    const uint8_t* msg, size_t msg_len, uint8_t output[32]) {
    if (!output || (!key && key_len > 0) || (!msg && msg_len > 0) || key_len > INT_MAX) {
        return KEEL_PROVIDER_INVALID;
    }
    const uint8_t empty = 0;
    unsigned int written = 0;
    if (HMAC(EVP_sha256(), key ? key : &empty, (int)key_len,
             msg ? msg : &empty, msg_len, output, &written) != NULL &&
        written == 32) {
        return 0;
    }
    OPENSSL_cleanse(output, 32);
    return KEEL_PROVIDER_SYSTEM;
}

int32_t keel_rt_crypto_constant_time_eq(const uint8_t* a, const uint8_t* b, size_t len) {
    if ((!a || !b) && len > 0) return KEEL_PROVIDER_INVALID;
    if (len == 0) return 1;
    return CRYPTO_memcmp(a, b, len) == 0 ? 1 : 0;
}

int32_t keel_rt_crypto_ed25519_public(const uint8_t seed[32], uint8_t public_key[32]) {
    if (!seed || !public_key) return KEEL_PROVIDER_INVALID;
    uint8_t local_seed[32];
    memcpy(local_seed, seed, sizeof(local_seed));
    EVP_PKEY* pkey = EVP_PKEY_new_raw_private_key(EVP_PKEY_ED25519, NULL, local_seed, sizeof(local_seed));
    OPENSSL_cleanse(local_seed, sizeof(local_seed));
    if (!pkey) {
        OPENSSL_cleanse(public_key, 32);
        return KEEL_PROVIDER_SYSTEM;
    }
    size_t pk_len = 32;
    int32_t status = (EVP_PKEY_get_raw_public_key(pkey, public_key, &pk_len) == 1 && pk_len == 32)
        ? 0 : KEEL_PROVIDER_SYSTEM;
    EVP_PKEY_free(pkey);
    if (status != 0) OPENSSL_cleanse(public_key, 32);
    return status;
}

int32_t keel_rt_crypto_ed25519_sign(const uint8_t seed[32],
    const uint8_t* msg, size_t msg_len, uint8_t signature[64]) {
    if (!seed || !signature || (!msg && msg_len > 0)) return KEEL_PROVIDER_INVALID;
    uint8_t local_seed[32];
    memcpy(local_seed, seed, sizeof(local_seed));
    EVP_PKEY* pkey = EVP_PKEY_new_raw_private_key(EVP_PKEY_ED25519, NULL, local_seed, sizeof(local_seed));
    OPENSSL_cleanse(local_seed, sizeof(local_seed));
    if (!pkey) {
        OPENSSL_cleanse(signature, 64);
        return KEEL_PROVIDER_SYSTEM;
    }
    EVP_MD_CTX* mctx = EVP_MD_CTX_new();
    int32_t status = KEEL_PROVIDER_SYSTEM;
    if (mctx) {
        const uint8_t empty = 0;
        size_t sig_len = 64;
        if (EVP_DigestSignInit(mctx, NULL, NULL, NULL, pkey) == 1 &&
            EVP_DigestSign(mctx, signature, &sig_len, msg ? msg : &empty, msg_len) == 1 &&
            sig_len == 64) {
            status = 0;
        }
        EVP_MD_CTX_free(mctx);
    }
    EVP_PKEY_free(pkey);
    if (status != 0) OPENSSL_cleanse(signature, 64);
    return status;
}

/* Reject non-canonical y >= 2^255-19, negative zero, and all 8 small-order points
 * (order 1, 2, 4, 8) for strict RFC 8032 / cofactor-safe verification across
 * OpenSSL 3, OpenSSL 4, and AWS-LC. */
static bool ed25519_point_strict_ok(const uint8_t pt[32]) {
    uint8_t y[32];
    memcpy(y, pt, 32);
    y[31] &= 0x7f;

    /* Check canonical y < p = 2^255 - 19 (LE: ed ff .. ff 7f). */
    if (y[31] == 0x7f) {
        bool all_ff = true;
        for (size_t i = 1; i < 31; ++i) {
            if (y[i] != 0xff) {
                all_ff = false;
                break;
            }
        }
        if (all_ff && y[0] >= 0xed) return false;
    }

    /* Small-order y-coordinates (ignoring sign bit also rejects negative-zero encodings
     * for (0, 1) and (0, p - 1)). */
    static const uint8_t small_order_y[5][32] = {
        /* y = 1: identity (0, 1) and negative zero */
        { 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
          0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
          0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
          0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00 },
        /* y = p - 1: order-2 (0, -1) and negative zero */
        { 0xec, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
          0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
          0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
          0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0x7f },
        /* y = 0: order-4 (+-sqrt(-1), 0) */
        { 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
          0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
          0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
          0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00 },
        /* Order-8 torsion points (pair 1) */
        { 0xc7, 0x17, 0x6a, 0x70, 0x3d, 0x4d, 0xd8, 0x4f,
          0xba, 0x3c, 0x0b, 0x76, 0x0d, 0x10, 0x67, 0x0f,
          0x2a, 0x20, 0x53, 0xfa, 0x2c, 0x39, 0xcc, 0xc6,
          0x4e, 0xc7, 0xfd, 0x77, 0x92, 0xac, 0x03, 0x7a },
        /* Order-8 torsion points (pair 2) */
        { 0x26, 0xe8, 0x95, 0x8f, 0xc2, 0xb2, 0x27, 0xb0,
          0x45, 0xc3, 0xf4, 0x89, 0xf2, 0xef, 0x98, 0xf0,
          0xd5, 0xdf, 0xac, 0x05, 0xd3, 0xc6, 0x33, 0x39,
          0xb1, 0x38, 0x02, 0x88, 0x6d, 0x53, 0xfc, 0x05 },
    };
    for (size_t i = 0; i < 5; ++i) {
        if (CRYPTO_memcmp(y, small_order_y[i], 32) == 0) return false;
    }
    return true;
}

static bool ed25519_scalar_canonical(const uint8_t s[32]) {
    /* L = 2^252 + 27742317777372353535851937790883648493 (little-endian). */
    static const uint8_t order[32] = {
        0xed, 0xd3, 0xf5, 0x5c, 0x1a, 0x63, 0x12, 0x58,
        0xd6, 0x9c, 0xf7, 0xa2, 0xde, 0xf9, 0xde, 0x14,
        0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
        0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x10,
    };
    for (size_t i = 32; i-- > 0;) {
        if (s[i] < order[i]) return true;
        if (s[i] > order[i]) return false;
    }
    return false; /* s == L */
}

int32_t keel_rt_crypto_ed25519_verify(const uint8_t public_key[32],
    const uint8_t* msg, size_t msg_len, const uint8_t signature[64]) {
    if (!public_key || !signature || (!msg && msg_len > 0)) return KEEL_PROVIDER_INVALID;
    if (!ed25519_scalar_canonical(signature + 32) ||
        !ed25519_point_strict_ok(public_key) ||
        !ed25519_point_strict_ok(signature)) {
        return KEEL_PROVIDER_AUTH;
    }
    EVP_PKEY* pkey = EVP_PKEY_new_raw_public_key(EVP_PKEY_ED25519, NULL, public_key, 32);
    if (!pkey) return KEEL_PROVIDER_AUTH;
    EVP_MD_CTX* mctx = EVP_MD_CTX_new();
    int32_t status = KEEL_PROVIDER_AUTH;
    if (mctx) {
        const uint8_t empty = 0;
        if (EVP_DigestVerifyInit(mctx, NULL, NULL, NULL, pkey) == 1 &&
            EVP_DigestVerify(mctx, signature, 64, msg ? msg : &empty, msg_len) == 1) {
            status = 0;
        }
        EVP_MD_CTX_free(mctx);
    }
    EVP_PKEY_free(pkey);
    return status;
}
#endif
