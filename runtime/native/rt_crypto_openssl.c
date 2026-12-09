/* Compatibility entry points for native embedders and older std.crypto
 * callers. Current Kova HKDF and JWT use the shared pure-Kova HMAC. */
#include "keel/runtime/rt_os_crypto.h"
#include "keel/runtime/rt_collections.h"
#include "rt_crypto_provider.h"

#include <inttypes.h>
#include <limits.h>
#include <stdio.h>
#include <string.h>

#if defined(KEEL_HAS_STATIC_CRYPTO)
#define OPENSSL_SUPPRESS_DEPRECATED
#include <openssl/hmac.h>
#endif

static int32_t crypto_hmac_sha256(const uint8_t* key, size_t key_len, const uint8_t* data,
                                  size_t len, uint8_t out[KEEL_SHA256_SIZE]) {
#if defined(KEEL_HAS_STATIC_CRYPTO)
    if (key_len > INT_MAX) return KEEL_CRYPTO_INVALID;
    const uint8_t empty = 0;
    unsigned int written = 0;
    if (HMAC(EVP_sha256(), key ? key : &empty, (int)key_len, data ? data : &empty,
             len, out, &written) && written == KEEL_SHA256_SIZE) return 0;
#else
    (void)key;
    (void)key_len;
    (void)data;
    (void)len;
#endif
    keel_rt_crypto_zeroize(out, KEEL_SHA256_SIZE);
    return KEEL_CRYPTO_BACKEND;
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
    uint8_t block[KEEL_SHA256_SIZE];
    size_t offset = 0;
    uint8_t counter = 1;
    int32_t status = 0;
    while (offset < len) {
        unsigned int written = 0;
        if (!ctx || HMAC_Init_ex(ctx, prk, (int)prk_len, EVP_sha256(), NULL) != 1 ||
            (offset && HMAC_Update(ctx, block, sizeof(block)) != 1) ||
            (info_len && HMAC_Update(ctx, info, info_len) != 1) ||
            HMAC_Update(ctx, &counter, 1) != 1 ||
            HMAC_Final(ctx, block, &written) != 1 || written != sizeof(block)) {
            status = KEEL_CRYPTO_BACKEND;
            break;
        }
        size_t count = len - offset < sizeof(block) ? len - offset : sizeof(block);
        for (size_t i = 0; i < count; ++i) out[offset + i] = block[i];
        offset += count;
        ++counter;
    }
    HMAC_CTX_free(ctx);
    keel_rt_crypto_zeroize(block, sizeof(block));
    if (status != 0) keel_rt_crypto_zeroize(out, len);
    return status;
#else
    keel_rt_crypto_zeroize(out, len);
    return KEEL_CRYPTO_BACKEND;
#endif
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
