#include "rt_crypto_provider.h"

#if defined(KEEL_HAS_STATIC_CRYPTO)
#define OPENSSL_SUPPRESS_DEPRECATED
#include <openssl/bn.h>
#include <openssl/ec.h>
#include <openssl/ecdsa.h>
#include <openssl/evp.h>
#include <openssl/obj_mac.h>

#if defined(_MSC_VER)
#pragma comment(lib, "crypt32.lib")
#endif

static int32_t p256_private(const uint8_t private_key[32], EC_KEY** result) {
    static const uint8_t order[32] = {
        0xff, 0xff, 0xff, 0xff, 0x00, 0x00, 0x00, 0x00,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xbc, 0xe6, 0xfa, 0xad, 0xa7, 0x17, 0x9e, 0x84,
        0xf3, 0xb9, 0xca, 0xc2, 0xfc, 0x63, 0x25, 0x51,
    };
    uint32_t nonzero = 0;
    uint32_t borrow = 0;
    for (size_t i = 32; i-- > 0;) {
        nonzero |= private_key[i];
        borrow = ((uint32_t)private_key[i] - order[i] - borrow) >> 31;
    }
    if ((nonzero == 0) | (borrow == 0)) return KEEL_PROVIDER_INVALID;

    EC_KEY* key = EC_KEY_new_by_curve_name(NID_X9_62_prime256v1);
    BIGNUM* scalar = BN_bin2bn(private_key, 32, NULL);
#ifdef BN_FLG_CONSTTIME
    // OpenSSL exposes this flag. AWS-LC handles timing in the operator.
    if (scalar) BN_set_flags(scalar, BN_FLG_CONSTTIME);
#endif
    bool ok = key && scalar && EC_KEY_set_private_key(key, scalar) == 1;
    BN_clear_free(scalar);
    if (!ok) {
        EC_KEY_free(key);
        return KEEL_PROVIDER_SYSTEM;
    }
    *result = key;
    return 0;
}
#endif

static int32_t crypto_result(int32_t status, uint8_t* output, size_t len) {
    if (status != 0 && output) keel_rt_crypto_zeroize(output, len);
    return status;
}

int32_t keel_rt_crypto_x25519_public(const uint8_t private_key[32], uint8_t output[32]) {
    if (!private_key || !output) return KEEL_PROVIDER_INVALID;
    int32_t status = KEEL_PROVIDER_UNAVAILABLE;
#if defined(KEEL_HAS_STATIC_CRYPTO)
    EVP_PKEY* key = EVP_PKEY_new_raw_private_key(EVP_PKEY_X25519, NULL, private_key, 32);
    size_t length = 32;
    if (key && EVP_PKEY_get_raw_public_key(key, output, &length) == 1 && length == 32)
        status = 0;
    EVP_PKEY_free(key);
#endif
    return crypto_result(status, output, 32);
}

int32_t keel_rt_crypto_x25519_shared(const uint8_t private_key[32],
    const uint8_t peer_public_key[32], uint8_t output[32]) {
    if (!private_key || !peer_public_key || !output) return KEEL_PROVIDER_INVALID;
    int32_t status = KEEL_PROVIDER_UNAVAILABLE;
#if defined(KEEL_HAS_STATIC_CRYPTO)
    EVP_PKEY* own = EVP_PKEY_new_raw_private_key(EVP_PKEY_X25519, NULL, private_key, 32);
    EVP_PKEY* peer = EVP_PKEY_new_raw_public_key(EVP_PKEY_X25519, NULL, peer_public_key, 32);
    EVP_PKEY_CTX* ctx = own ? EVP_PKEY_CTX_new(own, NULL) : NULL;
    if (ctx && peer && EVP_PKEY_derive_init(ctx) == 1) {
        size_t length = 32;
        status = KEEL_PROVIDER_AUTH;
        if (EVP_PKEY_derive_set_peer(ctx, peer) == 1 &&
            EVP_PKEY_derive(ctx, output, &length) == 1 && length == 32) {
            unsigned nonzero = 0;
            for (size_t i = 0; i < 32; ++i) nonzero |= output[i];
            if (nonzero) status = 0;
        }
    }
    EVP_PKEY_CTX_free(ctx);
    EVP_PKEY_free(peer);
    EVP_PKEY_free(own);
#endif
    return crypto_result(status, output, 32);
}

int32_t keel_rt_crypto_p256_public(const uint8_t private_key[32], uint8_t output[65]) {
    if (!private_key || !output) return KEEL_PROVIDER_INVALID;
    int32_t status = KEEL_PROVIDER_UNAVAILABLE;
#if defined(KEEL_HAS_STATIC_CRYPTO)
    EC_KEY* key;
    status = p256_private(private_key, &key);
    if (status != 0) return crypto_result(status, output, 65);
    const EC_GROUP* group = EC_KEY_get0_group(key);
    EC_POINT* point = EC_POINT_new(group);
    status = KEEL_PROVIDER_SYSTEM;
    if (point && EC_POINT_mul(group, point, EC_KEY_get0_private_key(key), NULL, NULL, NULL) == 1 &&
        EC_POINT_point2oct(group, point, POINT_CONVERSION_UNCOMPRESSED, output, 65, NULL) == 65)
        status = 0;
    EC_POINT_free(point);
    EC_KEY_free(key);
#endif
    return crypto_result(status, output, 65);
}

int32_t keel_rt_crypto_p256_sign(const uint8_t private_key[32],
    const uint8_t digest[32], uint8_t output[64]) {
    if (!private_key || !digest || !output) return KEEL_PROVIDER_INVALID;
    int32_t status = KEEL_PROVIDER_UNAVAILABLE;
#if defined(KEEL_HAS_STATIC_CRYPTO)
    EC_KEY* key;
    status = p256_private(private_key, &key);
    if (status != 0) return crypto_result(status, output, 64);
    ECDSA_SIG* signature = ECDSA_do_sign(digest, 32, key);
    status = KEEL_PROVIDER_SYSTEM;
    if (signature) {
        const BIGNUM* r;
        const BIGNUM* s;
        ECDSA_SIG_get0(signature, &r, &s);
        if (BN_bn2binpad(r, output, 32) == 32 && BN_bn2binpad(s, output + 32, 32) == 32)
            status = 0;
    }
    ECDSA_SIG_free(signature);
    EC_KEY_free(key);
#endif
    return crypto_result(status, output, 64);
}

int32_t keel_rt_crypto_p256_verify(const uint8_t public_key[65],
    const uint8_t digest[32], const uint8_t signature[64]) {
    if (!public_key || !digest || !signature || public_key[0] != 4)
        return KEEL_PROVIDER_INVALID;
#if defined(KEEL_HAS_STATIC_CRYPTO)
    int32_t status = KEEL_PROVIDER_SYSTEM;
    EC_KEY* key = EC_KEY_new_by_curve_name(NID_X9_62_prime256v1);
    ECDSA_SIG* decoded = ECDSA_SIG_new();
    BIGNUM* r = BN_bin2bn(signature, 32, NULL);
    BIGNUM* s = BN_bin2bn(signature + 32, 32, NULL);
    if (key && decoded && r && s && ECDSA_SIG_set0(decoded, r, s) == 1) {
        r = NULL;
        s = NULL;
        const uint8_t* point = public_key;
        if (!o2i_ECPublicKey(&key, &point, 65)) {
            status = KEEL_PROVIDER_INVALID;
        } else {
            status = ECDSA_do_verify(digest, 32, decoded, key) == 1 ? 0 : KEEL_PROVIDER_AUTH;
        }
    }
    BN_free(r);
    BN_free(s);
    ECDSA_SIG_free(decoded);
    EC_KEY_free(key);
    return status;
#else
    return KEEL_PROVIDER_UNAVAILABLE;
#endif
}

#if !defined(KEEL_HAS_STATIC_CRYPTO)
int32_t keel_rt_crypto_provider_active(void) {
    return 0;
}

int32_t keel_rt_crypto_sha1(const uint8_t* input, size_t len, uint8_t output[20]) {
    if (!output || (!input && len > 0)) return KEEL_PROVIDER_INVALID;
    return crypto_result(KEEL_PROVIDER_UNAVAILABLE, output, 20);
}

int32_t keel_rt_crypto_sha1_init(uint64_t state[KEEL_CRYPTO_SHA_CTX_WORDS]) {
    if (!state) return KEEL_PROVIDER_INVALID;
    return KEEL_PROVIDER_UNAVAILABLE;
}

int32_t keel_rt_crypto_sha1_update(uint64_t state[KEEL_CRYPTO_SHA_CTX_WORDS],
    const uint8_t* input, size_t len) {
    if (!state || (!input && len > 0)) return KEEL_PROVIDER_INVALID;
    return KEEL_PROVIDER_UNAVAILABLE;
}

int32_t keel_rt_crypto_sha1_final(const uint64_t state[KEEL_CRYPTO_SHA_CTX_WORDS],
    uint8_t output[20]) {
    if (!state || !output) return KEEL_PROVIDER_INVALID;
    return crypto_result(KEEL_PROVIDER_UNAVAILABLE, output, 20);
}

int32_t keel_rt_crypto_sha256(const uint8_t* input, size_t len, uint8_t output[32]) {
    if (!output || (!input && len > 0)) return KEEL_PROVIDER_INVALID;
    return crypto_result(KEEL_PROVIDER_UNAVAILABLE, output, 32);
}

int32_t keel_rt_crypto_sha256_init(uint64_t state[KEEL_CRYPTO_SHA_CTX_WORDS]) {
    if (!state) return KEEL_PROVIDER_INVALID;
    return KEEL_PROVIDER_UNAVAILABLE;
}

int32_t keel_rt_crypto_sha256_update(uint64_t state[KEEL_CRYPTO_SHA_CTX_WORDS],
    const uint8_t* input, size_t len) {
    if (!state || (!input && len > 0)) return KEEL_PROVIDER_INVALID;
    return KEEL_PROVIDER_UNAVAILABLE;
}

int32_t keel_rt_crypto_sha256_final(const uint64_t state[KEEL_CRYPTO_SHA_CTX_WORDS],
    uint8_t output[32]) {
    if (!state || !output) return KEEL_PROVIDER_INVALID;
    return crypto_result(KEEL_PROVIDER_UNAVAILABLE, output, 32);
}

int32_t keel_rt_crypto_hmac_sha256(const uint8_t* key, size_t key_len,
    const uint8_t* msg, size_t msg_len, uint8_t output[32]) {
    if (!output || (!key && key_len > 0) || (!msg && msg_len > 0)) return KEEL_PROVIDER_INVALID;
    return crypto_result(KEEL_PROVIDER_UNAVAILABLE, output, 32);
}

int32_t keel_rt_crypto_ed25519_public(const uint8_t seed[32], uint8_t public_key[32]) {
    if (!seed || !public_key) return KEEL_PROVIDER_INVALID;
    return crypto_result(KEEL_PROVIDER_UNAVAILABLE, public_key, 32);
}

int32_t keel_rt_crypto_ed25519_sign(const uint8_t seed[32],
    const uint8_t* msg, size_t msg_len, uint8_t signature[64]) {
    if (!seed || !signature || (!msg && msg_len > 0)) return KEEL_PROVIDER_INVALID;
    return crypto_result(KEEL_PROVIDER_UNAVAILABLE, signature, 64);
}

int32_t keel_rt_crypto_ed25519_verify(const uint8_t public_key[32],
    const uint8_t* msg, size_t msg_len, const uint8_t signature[64]) {
    if (!public_key || !signature || (!msg && msg_len > 0)) return KEEL_PROVIDER_INVALID;
    return KEEL_PROVIDER_UNAVAILABLE;
}

int32_t keel_rt_crypto_constant_time_eq(const uint8_t* a, const uint8_t* b, size_t len) {
    if ((!a || !b) && len > 0) return KEEL_PROVIDER_INVALID;
    return KEEL_PROVIDER_UNAVAILABLE;
}
#endif
