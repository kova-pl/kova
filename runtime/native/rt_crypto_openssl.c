#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif

#include "keel/runtime/rt_os_crypto.h"
#include "keel/runtime/rt_collections.h"
#include "keel/runtime/rt_internal.h"

#include <inttypes.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(KEEL_CRYPTO_STATIC_AWS_LC)
#include <openssl/crypto.h>
#include <openssl/evp.h>
#include <openssl/hmac.h>
#if !defined(OPENSSL_IS_AWSLC) || !defined(OPENSSL_THREADS)
#error "Static AWS-LC crypto requires thread-enabled AWS-LC headers"
#endif
#define CRYPTO_CALL(name) name
#elif defined(_WIN32)
#include <wchar.h>
#else
#if !defined(KEEL_CRYPTO_STATIC_OPENSSL)
#include <dlfcn.h>
#endif
#endif

static void crypto_wipe(uint8_t* bytes, size_t len) {
    volatile uint8_t* p = bytes;
    while (len > 0) {
        *p++ = 0;
        --len;
    }
}

#if !defined(KEEL_CRYPTO_STATIC_AWS_LC)
#define CRYPTO_CALL(name) crypto.name

/* OpenSSL 3 ABI shared by the dynamic and legacy static crypto bindings. */
typedef struct evp_cipher_st EVP_CIPHER;
typedef struct evp_cipher_ctx_st EVP_CIPHER_CTX;
typedef struct ossl_lib_ctx_st OSSL_LIB_CTX;
typedef struct ossl_param_st OSSL_PARAM;

#define CRYPTO_SYMBOLS(X) \
    X(unsigned int, OPENSSL_version_major, (void)) \
    X(int, CRYPTO_memcmp, (const void*, const void*, size_t)) \
    X(unsigned char*, EVP_Q_mac, (OSSL_LIB_CTX*, const char*, const char*, const char*, \
                                 const OSSL_PARAM*, const void*, size_t, const unsigned char*, \
                                 size_t, unsigned char*, size_t, size_t*)) \
    X(EVP_CIPHER*, EVP_CIPHER_fetch, (OSSL_LIB_CTX*, const char*, const char*)) \
    X(void, EVP_CIPHER_free, (EVP_CIPHER*)) \
    X(EVP_CIPHER_CTX*, EVP_CIPHER_CTX_new, (void)) \
    X(void, EVP_CIPHER_CTX_free, (EVP_CIPHER_CTX*)) \
    X(int, EVP_CipherInit_ex2, (EVP_CIPHER_CTX*, const EVP_CIPHER*, const unsigned char*, \
                               const unsigned char*, int, const OSSL_PARAM*)) \
    X(int, EVP_CipherUpdate, (EVP_CIPHER_CTX*, unsigned char*, int*, const unsigned char*, int)) \
    X(int, EVP_CipherFinal_ex, (EVP_CIPHER_CTX*, unsigned char*, int*)) \
    X(int, EVP_CIPHER_CTX_ctrl, (EVP_CIPHER_CTX*, int, int, void*))

static struct {
#define CRYPTO_DECLARE(result, name, args) result (*name) args;
    CRYPTO_SYMBOLS(CRYPTO_DECLARE)
#undef CRYPTO_DECLARE
    bool ready;
} crypto;

#if defined(KEEL_CRYPTO_STATIC_OPENSSL)
#define CRYPTO_DECLARE(result, name, args) extern result name args;
CRYPTO_SYMBOLS(CRYPTO_DECLARE)
#undef CRYPTO_DECLARE

static void crypto_initialize(void) {
#define CRYPTO_BIND(result, name, args) crypto.name = name;
    CRYPTO_SYMBOLS(CRYPTO_BIND)
#undef CRYPTO_BIND
    crypto.ready = crypto.OPENSSL_version_major() == 3;
}
#else
#if defined(_WIN32)
typedef HMODULE crypto_module_t;
typedef FARPROC crypto_symbol_t;
#define crypto_symbol GetProcAddress
#define crypto_unload FreeLibrary
#else
typedef void* crypto_module_t;
typedef void* crypto_symbol_t;
#define crypto_symbol dlsym
#define crypto_unload dlclose
#endif

static bool crypto_load(crypto_module_t module) {
    if (!module) return false;
#define CRYPTO_LOAD(result, name, args) do { \
        crypto_symbol_t symbol = crypto_symbol(module, #name); \
        if (!symbol) goto fail; \
        _Static_assert(sizeof(crypto.name) == sizeof(symbol), "OpenSSL dynamic symbol ABI"); \
        memcpy(&crypto.name, &symbol, sizeof(symbol)); \
    } while (0);
    CRYPTO_SYMBOLS(CRYPTO_LOAD)
#undef CRYPTO_LOAD
    if (crypto.OPENSSL_version_major() == 3) {
        crypto.ready = true;
        return true;
    }
fail:
    memset(&crypto, 0, sizeof(crypto));
    crypto_unload(module);
    return false;
}

static void crypto_initialize(void) {
#if defined(_WIN32)
#if defined(_M_ARM64) || defined(__aarch64__)
    const wchar_t* arch_name = L"libcrypto-3-arm64.dll";
#elif defined(_WIN64)
    const wchar_t* arch_name = L"libcrypto-3-x64.dll";
#else
    const wchar_t* arch_name = L"libcrypto-3.dll";
#endif
    wchar_t app[MAX_PATH], system[MAX_PATH];
    const wchar_t* dirs[] = { NULL, NULL, L"C:\\Program Files\\OpenSSL\\bin",
                             L"C:\\Program Files\\OpenSSL-Win64\\bin",
                             L"C:\\Program Files\\OpenSSL-Win32\\bin" };
    DWORD count = GetModuleFileNameW(NULL, app, MAX_PATH);
    if (count && count < MAX_PATH) {
        wchar_t* end = wcsrchr(app, L'\\');
        if (end) {
            *end = L'\0';
            dirs[0] = app;
        }
    }
    count = GetSystemDirectoryW(system, MAX_PATH);
    if (count && count < MAX_PATH) dirs[1] = system;
    const wchar_t* names[] = {arch_name, L"libcrypto-3.dll"};
    for (size_t i = 0; i < sizeof(dirs) / sizeof(dirs[0]); ++i) {
        if (!dirs[i]) continue;
        for (size_t j = 0; j < sizeof(names) / sizeof(names[0]); ++j) {
            wchar_t path[2 * MAX_PATH];
            int size = swprintf(path, sizeof(path) / sizeof(path[0]), L"%ls\\%ls", dirs[i], names[j]);
            if (size > 0 && (size_t)size < sizeof(path) / sizeof(path[0]) &&
                crypto_load(LoadLibraryExW(path, NULL,
                             LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_SYSTEM32))) return;
        }
    }
#else
#if defined(__APPLE__)
    const char* name = "libcrypto.3.dylib";
    const char* dirs[] = { "/opt/homebrew/opt/openssl@3/lib", "/usr/local/opt/openssl@3/lib",
                           "/opt/local/libexec/openssl3/lib", "/usr/lib", "/usr/local/lib" };
#else
    const char* name = "libcrypto.so.3";
    const char* dirs[] = {
#if defined(__x86_64__)
        "/usr/lib/x86_64-linux-gnu", "/lib/x86_64-linux-gnu",
#elif defined(__aarch64__)
        "/usr/lib/aarch64-linux-gnu", "/lib/aarch64-linux-gnu",
#endif
        "/usr/lib64", "/lib64", "/usr/lib", "/lib", "/usr/local/lib", "/usr/local/lib64",
    };
#endif
    for (size_t i = 0; i < sizeof(dirs) / sizeof(dirs[0]); ++i) {
        char path[256];
        int size = snprintf(path, sizeof(path), "%s/%s", dirs[i], name);
        if (size > 0 && (size_t)size < sizeof(path) && crypto_load(dlopen(path, RTLD_NOW | RTLD_LOCAL))) return;
    }
#endif
}
#endif

#if defined(_WIN32)
static INIT_ONCE crypto_once = INIT_ONCE_STATIC_INIT;
static BOOL CALLBACK init_crypto_once(PINIT_ONCE once, PVOID arg, PVOID* context) {
    (void)once;
    (void)arg;
    (void)context;
    crypto_initialize();
    return TRUE;
}
#else
static pthread_once_t crypto_once = PTHREAD_ONCE_INIT;
#endif

static bool crypto_ready(void) {
#if defined(_WIN32)
    InitOnceExecuteOnce(&crypto_once, init_crypto_once, NULL, NULL);
#else
    pthread_once(&crypto_once, crypto_initialize);
#endif
    return crypto.ready;
}
#endif

static int32_t crypto_hmac_sha256(const uint8_t* key, size_t key_len, const uint8_t* data,
                                  size_t len, uint8_t out[KEEL_SHA256_SIZE]) {
    const uint8_t empty = 0;
#if defined(KEEL_CRYPTO_STATIC_AWS_LC)
    unsigned int written = 0;
    bool ok = HMAC(EVP_sha256(), key ? key : &empty, key_len, data ? data : &empty, len,
                   out, &written) && written == KEEL_SHA256_SIZE;
#else
    if (!crypto_ready()) return KEEL_CRYPTO_BACKEND;
    size_t written = 0;
    bool ok = crypto.EVP_Q_mac(NULL, "HMAC", "provider=default", "SHA256", NULL,
                               key ? key : &empty, key_len, data ? data : &empty, len,
                               out, KEEL_SHA256_SIZE, &written) && written == KEEL_SHA256_SIZE;
#endif
    if (ok) return 0;
    crypto_wipe(out, KEEL_SHA256_SIZE);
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
    if (!prk || prk_len < KEEL_SHA256_SIZE || (!info && info_len) || (!out && len) ||
        len > KEEL_HKDF_SHA256_MAX || info_len > SIZE_MAX - KEEL_SHA256_SIZE - 1) return KEEL_CRYPTO_INVALID;
    if (!len) return 0;
    uint8_t* input = malloc(KEEL_SHA256_SIZE + info_len + 1);
    if (!input) return KEEL_CRYPTO_SYSTEM;
    if (info_len) memcpy(input + KEEL_SHA256_SIZE, info, info_len);
    size_t start = KEEL_SHA256_SIZE;
    size_t at = 0;
    unsigned counter = 1;
    int32_t status = 0;
    uint8_t block[KEEL_SHA256_SIZE];
    while (at < len) {
        input[KEEL_SHA256_SIZE + info_len] = (uint8_t)counter++;
        status = crypto_hmac_sha256(prk, prk_len, input + start,
                                    KEEL_SHA256_SIZE - start + info_len + 1, block);
        if (status != 0) break;
        size_t count = len - at < sizeof(block) ? len - at : sizeof(block);
        memcpy(out + at, block, count);
        memcpy(input, block, sizeof(block));
        at += count;
        start = 0;
    }
    crypto_wipe(block, sizeof(block));
    if (status != 0) crypto_wipe(out, len);
    crypto_wipe(input, KEEL_SHA256_SIZE);
    free(input);
    return status;
}

int32_t keel_crypto_hkdf_sha256(const uint8_t* salt, size_t salt_len,
                              const uint8_t* ikm, size_t ikm_len, const uint8_t* info,
                              size_t info_len, uint8_t* out, size_t len) {
    uint8_t prk[KEEL_SHA256_SIZE];
    int32_t status = keel_crypto_hkdf_sha256_extract(salt, salt_len, ikm, ikm_len, prk);
    if (status == 0) status = keel_crypto_hkdf_sha256_expand(prk, sizeof(prk), info, info_len, out, len);
    crypto_wipe(prk, sizeof(prk));
    return status;
}

static bool crypto_cipher_update(EVP_CIPHER_CTX* ctx, uint8_t* out, const uint8_t* in, size_t len) {
    while (len > 0) {
        int chunk = len > INT_MAX / 2 ? INT_MAX / 2 : (int)len;
        int written = 0;
        if (CRYPTO_CALL(EVP_CipherUpdate)(ctx, out, &written, in, chunk) != 1) return false;
        if (out) {
            if (written != chunk) return false;
            out += written;
        }
        in += chunk;
        len -= (size_t)chunk;
    }
    return true;
}

static int32_t crypto_aead(bool seal, const uint8_t key[32], const uint8_t nonce[12],
                           const uint8_t* aad, size_t aad_len, const uint8_t* in, size_t payload_len,
                           uint8_t* out) {
    if (!key || !nonce || (!aad && aad_len) || (!in && payload_len) || (!out && payload_len) ||
        payload_len > UINT64_C(0xffffffff) * 64) return KEEL_CRYPTO_INVALID;
    int32_t result = KEEL_CRYPTO_BACKEND;
#if defined(KEEL_CRYPTO_STATIC_AWS_LC)
    EVP_CIPHER_CTX* ctx = EVP_CIPHER_CTX_new();
    if (!ctx || EVP_CipherInit_ex(ctx, EVP_chacha20_poly1305(), NULL, key, nonce, seal) != 1) goto done;
#else
    enum { EVP_CTRL_AEAD_GET_TAG = 0x10, EVP_CTRL_AEAD_SET_TAG = 0x11 };
    if (!crypto_ready()) return KEEL_CRYPTO_BACKEND;
    EVP_CIPHER* cipher = crypto.EVP_CIPHER_fetch(NULL, "CHACHA20-POLY1305", "provider=default");
    EVP_CIPHER_CTX* ctx = cipher ? crypto.EVP_CIPHER_CTX_new() : NULL;
    if (!ctx || crypto.EVP_CipherInit_ex2(ctx, cipher, key, nonce, seal, NULL) != 1) goto done;
#endif
    uint8_t tag[KEEL_POLY1305_TAG_SIZE];
    if (!seal) {
        memcpy(tag, in + payload_len, sizeof(tag));
        if (CRYPTO_CALL(EVP_CIPHER_CTX_ctrl)(ctx, EVP_CTRL_AEAD_SET_TAG, sizeof(tag), tag) != 1) goto done;
    }
    if (!crypto_cipher_update(ctx, NULL, aad, aad_len) ||
        !crypto_cipher_update(ctx, out, in, payload_len)) goto done;

    uint8_t tail[KEEL_CHACHA20_KEY_SIZE];
    int written = 0;
    int ok = CRYPTO_CALL(EVP_CipherFinal_ex)(ctx, tail, &written);
    crypto_wipe(tail, sizeof(tail));
    if (!seal && ok != 1) {
        result = KEEL_CRYPTO_AUTH;
        goto done;
    }
    if (ok != 1 || written != 0) goto done;
    if (seal && CRYPTO_CALL(EVP_CIPHER_CTX_ctrl)(ctx, EVP_CTRL_AEAD_GET_TAG, sizeof(tag), out + payload_len) != 1)
        goto done;
    result = 0;

done:
    CRYPTO_CALL(EVP_CIPHER_CTX_free)(ctx);
#if !defined(KEEL_CRYPTO_STATIC_AWS_LC)
    crypto.EVP_CIPHER_free(cipher);
#endif
    if (result != 0) crypto_wipe(out, payload_len + (seal ? KEEL_POLY1305_TAG_SIZE : 0));
    return result;
}

int32_t keel_crypto_chacha20_poly1305_seal(const uint8_t key[32], const uint8_t nonce[12],
                                        const uint8_t* aad, size_t aad_len,
                                        const uint8_t* plain, size_t len, uint8_t* sealed) {
    if (!sealed || len > SIZE_MAX - KEEL_POLY1305_TAG_SIZE) return KEEL_CRYPTO_INVALID;
    return crypto_aead(true, key, nonce, aad, aad_len, plain, len, sealed);
}

int32_t keel_crypto_chacha20_poly1305_open(const uint8_t key[32], const uint8_t nonce[12],
                                        const uint8_t* aad, size_t aad_len,
                                        const uint8_t* sealed, size_t len, uint8_t* plain) {
    if (!sealed || len < KEEL_POLY1305_TAG_SIZE) return KEEL_CRYPTO_INVALID;
    return crypto_aead(false, key, nonce, aad, aad_len, sealed, len - KEEL_POLY1305_TAG_SIZE, plain);
}

static uint8_t* crypto_buffer(int64_t handle) { return (uint8_t*)keel_bytes_data(handle); }
static size_t crypto_size(int64_t handle) { return (size_t)keel_bytes_len(handle); }

static void crypto_wipe_buffer(int64_t out) {
    if (!out) return;
    crypto_wipe(crypto_buffer(out), crypto_size(out));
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
    crypto_wipe(digest, sizeof(digest));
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

int32_t keel_crypto_jwt_verify_signature(const char* token, int64_t token_len, int64_t input_len,
                                         const char* secret, int64_t secret_len) {
    if (!token || input_len <= 0 || token_len <= input_len || (uint64_t)token_len > SIZE_MAX ||
        token_len - input_len != JWT_HS256_SIGNATURE_LEN + 1 || token[input_len] != '.')
        return KEEL_CRYPTO_AUTH;
    uint8_t expected[JWT_HS256_SIGNATURE_LEN];
    int32_t status = jwt_signature(token, input_len, secret, secret_len, expected);
    if (status == 0 && CRYPTO_CALL(CRYPTO_memcmp)(expected, token + input_len + 1, sizeof(expected)) != 0)
        status = KEEL_CRYPTO_AUTH;
    crypto_wipe(expected, sizeof(expected));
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
