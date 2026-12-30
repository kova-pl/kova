/* verify_cmd: python3 -B scripts/audit_stage1_boundaries.py && python3 -B scripts/audit_std_core_boundaries.py && python3 -B scripts/check_arch_ratchet.py && python3 -B -m unittest discover -s tests/tooling -p "*ratchet*.py" && git diff --check */
#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif

#include "rt_tls_sansio.h"
#include "rt_atomic.h"
#if defined(_WIN32)
#include "rt_tls_schannel.h"
#endif

#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
typedef HMODULE sansio_module_t;
typedef FARPROC sansio_symbol_t;
#define SANSIO_PATH_SEP "\\"
#define SANSIO_INET_PTON InetPtonA
#else
#include <arpa/inet.h>
#include <pthread.h>
#if !defined(KEEL_TLS_STATIC_OPENSSL) && !defined(KEEL_TLS_STATIC_AWS_LC)
#include <dlfcn.h>
typedef void* sansio_module_t;
typedef void* sansio_symbol_t;
#endif
#define SANSIO_PATH_SEP "/"
#define SANSIO_INET_PTON inet_pton
#endif

#if defined(KEEL_TLS_STATIC_AWS_LC)
#include <openssl/bio.h>
#include <openssl/err.h>
#include <openssl/evp.h>
#include <openssl/pem.h>
#include <openssl/ssl.h>
#include <openssl/x509.h>
#include <openssl/x509v3.h>
#define S_CALL(name) name
#else
#define S_CALL(name) sansio_tls.name

typedef struct ossl_init_settings_st OPENSSL_INIT_SETTINGS;
typedef struct ssl_st SSL;
typedef struct ssl_ctx_st SSL_CTX;
typedef struct ssl_method_st SSL_METHOD;
typedef struct x509_st X509;
typedef struct x509_store_st X509_STORE;
typedef struct x509_store_ctx_st X509_STORE_CTX;
typedef struct X509_VERIFY_PARAM_st X509_VERIFY_PARAM;
typedef struct evp_pkey_st EVP_PKEY;
typedef struct bio_st BIO;
typedef struct bio_method_st BIO_METHOD;

enum {
    S_SSL_VERIFY_NONE = 0,
    S_SSL_VERIFY_PEER = 1,
    S_SSL_VERIFY_FAIL_IF_NO_PEER_CERT = 2,
    S_SSL_ERROR_WANT_READ = 2,
    S_SSL_ERROR_WANT_WRITE = 3,
    S_SSL_ERROR_ZERO_RETURN = 6,
    S_SSL_FILETYPE_PEM = 1,
    S_SSL_CTRL_EXTRA_CHAIN_CERT = 14,
    S_SSL_CTRL_MODE = 33,
    S_SSL_CTRL_SET_TLSEXT_HOSTNAME = 55,
    S_SSL_CTRL_SET_VERIFY_CERT_STORE = 106,
    S_SSL_CTRL_SET_MIN_PROTO_VERSION = 123,
    S_SSL_MODE_ENABLE_PARTIAL_WRITE = 0x1,
    S_SSL_MODE_ACCEPT_MOVING_WRITE_BUFFER = 0x2,
    S_OPENSSL_NPN_NEGOTIATED = 1,
    S_SSL_TLSEXT_ERR_OK = 0,
    S_SSL_TLSEXT_ERR_ALERT_FATAL = 2,
    S_X509_V_OK = 0,
    S_X509_CHECK_FLAG_NO_PARTIAL_WILDCARDS = 4,
    S_BIO_CTRL_PENDING = 10,
    S_BIO_C_SET_BUF_MEM_EOF_RETURN = 130,
    S_ERR_LIB_SSL = 20, S_ERR_LIB_OFFSET = 23, S_ERR_LIB_MASK = 0xFF,
    S_ERR_REASON_MASK = 0x7FFFFF, S_SSL_R_CERTIFICATE_VERIFY_FAILED = 134,
    S_SSL_R_PEER_DID_NOT_RETURN_A_CERTIFICATE = 199,
};

#define SANSIO_SSL_SYMBOLS(X) \
    X(int, OPENSSL_init_ssl, (uint64_t, const OPENSSL_INIT_SETTINGS*)) \
    X(const SSL_METHOD*, TLS_client_method, (void)) \
    X(const SSL_METHOD*, TLS_server_method, (void)) \
    X(SSL_CTX*, SSL_CTX_new, (const SSL_METHOD*)) \
    X(void, SSL_CTX_free, (SSL_CTX*)) \
    X(long, SSL_CTX_ctrl, (SSL_CTX*, int, long, void*)) \
    X(void, SSL_CTX_set_verify, (SSL_CTX*, int, int (*)(int, X509_STORE_CTX*))) \
    X(int, SSL_CTX_set_default_verify_paths, (SSL_CTX*)) \
    X(int, SSL_CTX_load_verify_locations, (SSL_CTX*, const char*, const char*)) \
    X(int, SSL_CTX_use_certificate, (SSL_CTX*, X509*)) \
    X(int, SSL_CTX_use_certificate_chain_file, (SSL_CTX*, const char*)) \
    X(int, SSL_CTX_use_PrivateKey, (SSL_CTX*, EVP_PKEY*)) \
    X(int, SSL_CTX_use_PrivateKey_file, (SSL_CTX*, const char*, int)) \
    X(int, SSL_CTX_check_private_key, (const SSL_CTX*)) \
    X(void, SSL_CTX_set_default_passwd_cb, (SSL_CTX*, int (*)(char*, int, int, void*))) \
    X(X509_STORE*, SSL_CTX_get_cert_store, (const SSL_CTX*)) \
    X(int, SSL_CTX_set_alpn_protos, (SSL_CTX*, const unsigned char*, unsigned int)) \
    X(void, SSL_CTX_set_alpn_select_cb, (SSL_CTX*, int (*)(SSL*, const unsigned char**, unsigned char*, const unsigned char*, unsigned int, void*), void*)) \
    X(int, SSL_select_next_proto, (unsigned char**, unsigned char*, const unsigned char*, unsigned int, const unsigned char*, unsigned int)) \
    X(SSL*, SSL_new, (SSL_CTX*)) \
    X(void, SSL_free, (SSL*)) \
    X(void, SSL_set_bio, (SSL*, BIO*, BIO*)) \
    X(void, SSL_set_connect_state, (SSL*)) \
    X(void, SSL_set_accept_state, (SSL*)) \
    X(int, SSL_do_handshake, (SSL*)) \
    X(int, SSL_version, (const SSL*)) \
    X(void, SSL_get0_alpn_selected, (const SSL*, const unsigned char**, unsigned int*)) \
    X(long, SSL_ctrl, (SSL*, int, long, void*)) \
    X(X509_VERIFY_PARAM*, SSL_get0_param, (SSL*)) \
    X(long, SSL_get_verify_result, (const SSL*)) \
    X(X509*, SSL_get0_peer_certificate, (const SSL*)) \
    X(int, SSL_read_ex, (SSL*, void*, size_t, size_t*)) \
    X(int, SSL_write_ex, (SSL*, const void*, size_t, size_t*)) \
    X(int, SSL_shutdown, (SSL*)) \
    X(int, SSL_get_error, (const SSL*, int))

#define SANSIO_CRYPTO_SYMBOLS(X) \
    X(unsigned int, OPENSSL_version_major, (void)) \
    X(void, ERR_clear_error, (void)) \
    X(unsigned long, ERR_peek_last_error, (void)) \
    X(const BIO_METHOD*, BIO_s_mem, (void)) \
    X(BIO*, BIO_new, (const BIO_METHOD*)) \
    X(BIO*, BIO_new_mem_buf, (const void*, int)) \
    X(int, BIO_free, (BIO*)) \
    X(int, BIO_read, (BIO*, void*, int)) \
    X(int, BIO_write, (BIO*, const void*, int)) \
    X(long, BIO_ctrl, (BIO*, int, long, void*)) \
    X(X509*, PEM_read_bio_X509, (BIO*, X509**, int (*)(char*, int, int, void*), void*)) \
    X(X509*, PEM_read_bio_X509_AUX, (BIO*, X509**, int (*)(char*, int, int, void*), void*)) \
    X(EVP_PKEY*, PEM_read_bio_PrivateKey, (BIO*, EVP_PKEY**, int (*)(char*, int, int, void*), void*)) \
    X(X509*, d2i_X509, (X509**, const unsigned char**, long)) \
    X(void, X509_free, (X509*)) \
    X(void, EVP_PKEY_free, (EVP_PKEY*)) \
    X(X509_STORE*, X509_STORE_new, (void)) \
    X(void, X509_STORE_free, (X509_STORE*)) \
    X(int, X509_STORE_add_cert, (X509_STORE*, X509*)) \
    X(int, X509_STORE_load_file, (X509_STORE*, const char*)) \
    X(int, X509_VERIFY_PARAM_set1_host, (X509_VERIFY_PARAM*, const char*, size_t)) \
    X(int, X509_VERIFY_PARAM_set1_ip_asc, (X509_VERIFY_PARAM*, const char*)) \
    X(void, X509_VERIFY_PARAM_set_hostflags, (X509_VERIFY_PARAM*, unsigned int))

static struct {
#define DECLARE_FIELD(ret, name, args) ret (*name) args;
    SANSIO_SSL_SYMBOLS(DECLARE_FIELD)
    SANSIO_CRYPTO_SYMBOLS(DECLARE_FIELD)
#undef DECLARE_FIELD
} sansio_tls;
#endif

static bool sansio_ready = false;
static const char* sansio_backend_id = "none";

#if !defined(KEEL_TLS_STATIC_OPENSSL) && !defined(KEEL_TLS_STATIC_AWS_LC)
static sansio_module_t sansio_open_in(const char* dir, const char* name) {
    char path[1024];
    int len = snprintf(path, sizeof(path), "%s" SANSIO_PATH_SEP "%s", dir, name);
    if (len <= 0 || (size_t)len >= sizeof(path)) return NULL;
#if defined(_WIN32)
    return LoadLibraryExA(path, NULL, LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_DEFAULT_DIRS);
#else
    return dlopen(path, RTLD_NOW | RTLD_LOCAL);
#endif
}

static sansio_symbol_t sansio_sym(sansio_module_t mod, const char* name) {
#if defined(_WIN32)
    return GetProcAddress(mod, name);
#else
    return dlsym(mod, name);
#endif
}

static void sansio_close_mod(sansio_module_t mod) {
#if defined(_WIN32)
    FreeLibrary(mod);
#else
    dlclose(mod);
#endif
}

static bool sansio_load_pair(const char* dir, const char* crypto_name, const char* ssl_name) {
    sansio_module_t crypto = sansio_open_in(dir, crypto_name);
    if (!crypto) return false;
    sansio_module_t ssl = sansio_open_in(dir, ssl_name);
    if (!ssl) goto fail;

#define LOAD_SYM(mod, name) do { \
    sansio_symbol_t sym = sansio_sym((mod), #name); \
    if (!sym) goto fail; \
    _Static_assert(sizeof(sansio_tls.name) == sizeof(sym), "sansio symbol ABI"); \
    memcpy(&sansio_tls.name, &sym, sizeof(sym)); \
} while (0);
#define LOAD_SSL(ret, name, args) LOAD_SYM(ssl, name)
#define LOAD_CRYPTO(ret, name, args) LOAD_SYM(crypto, name)
    SANSIO_SSL_SYMBOLS(LOAD_SSL)
    SANSIO_CRYPTO_SYMBOLS(LOAD_CRYPTO)
#undef LOAD_CRYPTO
#undef LOAD_SSL
#undef LOAD_SYM

    if (S_CALL(OPENSSL_version_major)() >= 3 && S_CALL(OPENSSL_init_ssl)(0, NULL) == 1) {
        sansio_ready = true;
        sansio_backend_id = "openssl3";
        return true;
    }

fail:
    memset(&sansio_tls, 0, sizeof(sansio_tls));
    if (ssl) sansio_close_mod(ssl);
    sansio_close_mod(crypto);
    return false;
}
#endif

static void sansio_initialize_impl(void) {
#if defined(KEEL_TLS_STATIC_AWS_LC)
    if (OPENSSL_init_ssl(0, NULL) == 1) {
        sansio_ready = true;
        sansio_backend_id = "aws-lc";
    }
#elif defined(KEEL_TLS_STATIC_OPENSSL)
#define DECLARE_EXT(ret, name, args) extern ret name args;
    SANSIO_SSL_SYMBOLS(DECLARE_EXT)
    SANSIO_CRYPTO_SYMBOLS(DECLARE_EXT)
#undef DECLARE_EXT
#define BIND_EXT(ret, name, args) sansio_tls.name = name;
    SANSIO_SSL_SYMBOLS(BIND_EXT)
    SANSIO_CRYPTO_SYMBOLS(BIND_EXT)
#undef BIND_EXT
    if (S_CALL(OPENSSL_version_major)() >= 3 && S_CALL(OPENSSL_init_ssl)(0, NULL) == 1) {
        sansio_ready = true;
        sansio_backend_id = "openssl3";
    }
#elif defined(_WIN32)
#if defined(_M_ARM64) || defined(__aarch64__)
#define SANSIO_WIN_ARCH "-arm64"
#elif defined(_WIN64)
#define SANSIO_WIN_ARCH "-x64"
#else
#define SANSIO_WIN_ARCH ""
#endif
    const char* requested = getenv("KEEL_TLS_PROVIDER");
    const bool want_openssl = requested && strcmp(requested, "openssl") == 0;
    const bool want_schannel = !requested || strcmp(requested, "schannel") == 0;
    if (want_openssl) {
        char app[MAX_PATH];
        char sys[MAX_PATH];
        const char* dirs[] = { NULL, NULL, "C:\\Program Files\\OpenSSL-Win64\\bin",
                               "C:\\Program Files\\OpenSSL-Win32\\bin" };
        DWORD app_len = GetModuleFileNameA(NULL, app, sizeof(app));
        if (app_len && app_len < sizeof(app)) {
            char* end = strrchr(app, '\\');
            if (end) { *end = '\0'; dirs[0] = app; }
        }
        UINT sys_len = GetSystemDirectoryA(sys, sizeof(sys));
        if (sys_len && sys_len < sizeof(sys)) dirs[1] = sys;
        for (size_t i = 0; i < sizeof(dirs) / sizeof(dirs[0]); ++i) {
            if (dirs[i] &&
                (sansio_load_pair(dirs[i], "libcrypto-3" SANSIO_WIN_ARCH ".dll", "libssl-3" SANSIO_WIN_ARCH ".dll") ||
                 sansio_load_pair(dirs[i], "libcrypto-3.dll", "libssl-3.dll"))) {
                return;
            }
        }
    }
    if (want_schannel && keel_tls_schannel_backend_available()) {
        sansio_ready = true;
        sansio_backend_id = keel_tls_schannel_backend_name();
    }
#undef SANSIO_WIN_ARCH
#elif defined(__APPLE__)
    const char* dirs[] = {
        "/opt/homebrew/opt/openssl@3/lib",
        "/usr/local/opt/openssl@3/lib",
        "/opt/local/libexec/openssl3/lib",
        "/opt/homebrew/opt/openssl@4/lib",
        "/usr/local/opt/openssl@4/lib",
        "/usr/lib",
        "/usr/local/lib",
    };
    for (size_t i = 0; i < sizeof(dirs) / sizeof(dirs[0]); ++i) {
        if (sansio_load_pair(dirs[i], "libcrypto.3.dylib", "libssl.3.dylib")) return;
    }
    for (size_t i = 0; i < sizeof(dirs) / sizeof(dirs[0]); ++i) {
        if (sansio_load_pair(dirs[i], "libcrypto.4.dylib", "libssl.4.dylib")) return;
    }
    for (size_t i = 0; i < sizeof(dirs) / sizeof(dirs[0]); ++i) {
        if (sansio_load_pair(dirs[i], "libcrypto.dylib", "libssl.dylib")) return;
    }
#else
    const char* dirs[] = {
#if defined(__x86_64__)
        "/usr/lib/x86_64-linux-gnu", "/lib/x86_64-linux-gnu",
#elif defined(__aarch64__)
        "/usr/lib/aarch64-linux-gnu", "/lib/aarch64-linux-gnu",
#endif
        "/usr/lib64", "/lib64", "/usr/lib", "/lib", "/usr/local/lib", "/usr/local/lib64",
    };
    for (size_t i = 0; i < sizeof(dirs) / sizeof(dirs[0]); ++i) {
        if (sansio_load_pair(dirs[i], "libcrypto.so.3", "libssl.so.3")) return;
    }
#endif
}

#if defined(_WIN32)
static INIT_ONCE sansio_once = INIT_ONCE_STATIC_INIT;
static BOOL CALLBACK sansio_once_cb(PINIT_ONCE once, PVOID arg, PVOID* ctx) {
    (void)once; (void)arg; (void)ctx;
    sansio_initialize_impl();
    return TRUE;
}
#else
static pthread_once_t sansio_once = PTHREAD_ONCE_INIT;
#endif

static bool sansio_ensure_ready(void) {
    const char* disabled = getenv("KEEL_TLS_DISABLE");
    if (disabled && strcmp(disabled, "1") == 0) return false;
#if defined(_WIN32)
    if (!InitOnceExecuteOnce(&sansio_once, sansio_once_cb, NULL, NULL)) return false;
#else
    if (pthread_once(&sansio_once, sansio_initialize_impl) != 0) return false;
#endif
    return sansio_ready;
}

#if defined(_WIN32)
static bool sansio_using_schannel(void) {
    (void)sansio_ensure_ready();
    return strcmp(sansio_backend_id, "schannel") == 0;
}
#endif

const char* keel_tls_sansio_backend_name(void) {
    if (!sansio_ensure_ready()) return "none";
    return sansio_backend_id;
}

int32_t keel_tls_sansio_backend_available(void) {
    return sansio_ensure_ready() ? 1 : 0;
}

struct keel_tls_sansio_ctx {
    atomic_uint refs;
    SSL_CTX* ssl_ctx;
    bool is_server;
    bool verify_peer;
    unsigned int alpn_len;
    unsigned char alpn[];
};

struct keel_tls_sansio_session {
    keel_tls_sansio_ctx_t* ctx;
    SSL* ssl;
    BIO* rbio; /* owned by ssl */
    BIO* wbio; /* owned by ssl */
    bool handshake_done;
    bool failed;
};

static void set_out_err(int32_t* out_err, int32_t code) {
    if (out_err) *out_err = code;
}

static int sansio_no_password(char* buf, int size, int rwflag, void* u) {
    (void)buf; (void)size; (void)rwflag; (void)u;
    return 0;
}

static bool sansio_validate_alpn(const uint8_t* wire, size_t len) {
    if (len == 0) return true;
    if (!wire || len > UINT16_MAX) return false;
    for (size_t off = 0; off < len;) {
        uint8_t item_len = wire[off++];
        if (item_len == 0 || item_len > len - off) return false;
        off += item_len;
    }
    return true;
}
static int32_t sansio_state_after_backend(int32_t backend_result,
                                          bool handshake_done, bool failed) {
    (void)handshake_done;
    (void)failed;
    return backend_result;
}

static int sansio_alpn_select_cb(SSL* ssl, const unsigned char** out, unsigned char* outlen,
                                 const unsigned char* in, unsigned int inlen, void* arg) {
    (void)ssl;
    const keel_tls_sansio_ctx_t* ctx = (const keel_tls_sansio_ctx_t*)arg;
    unsigned char* selected = NULL;
    int negotiated = S_CALL(SSL_select_next_proto)(&selected, outlen,
                                                   ctx->alpn, ctx->alpn_len, in, inlen);
#if defined(KEEL_TLS_STATIC_AWS_LC)
    if (negotiated != OPENSSL_NPN_NEGOTIATED) return SSL_TLSEXT_ERR_ALERT_FATAL;
    *out = selected;
    return SSL_TLSEXT_ERR_OK;
#else
    if (negotiated != S_OPENSSL_NPN_NEGOTIATED) return S_SSL_TLSEXT_ERR_ALERT_FATAL;
    *out = selected;
    return S_SSL_TLSEXT_ERR_OK;
#endif
}

static bool sansio_load_ca_pem(X509_STORE* store, const uint8_t* pem, size_t len) {
    if (!store || !pem || len == 0 || len > INT_MAX) return false;
    BIO* bio = S_CALL(BIO_new_mem_buf)(pem, (int)len);
    if (!bio) return false;
    bool loaded_any = false;
    for (;;) {
        X509* cert = S_CALL(PEM_read_bio_X509_AUX)(bio, NULL, sansio_no_password, NULL);
        if (!cert) break;
        if (S_CALL(X509_STORE_add_cert)(store, cert) == 1) loaded_any = true;
        S_CALL(X509_free)(cert);
    }
    S_CALL(BIO_free)(bio);
    S_CALL(ERR_clear_error)();
    return loaded_any;
}

static bool sansio_load_cert_chain_and_key_pem(SSL_CTX* ssl_ctx,
                                               const uint8_t* cert_pem, size_t cert_len,
                                               const uint8_t* key_pem, size_t key_len) {
    if (!cert_pem || cert_len == 0 || cert_len > INT_MAX ||
        !key_pem || key_len == 0 || key_len > INT_MAX) {
        return false;
    }
    BIO* cert_bio = S_CALL(BIO_new_mem_buf)(cert_pem, (int)cert_len);
    if (!cert_bio) return false;
    X509* leaf = S_CALL(PEM_read_bio_X509_AUX)(cert_bio, NULL, sansio_no_password, NULL);
    if (!leaf) {
        S_CALL(BIO_free)(cert_bio);
        return false;
    }
    bool ok = S_CALL(SSL_CTX_use_certificate)(ssl_ctx, leaf) == 1;
    S_CALL(X509_free)(leaf);
    while (ok) {
        X509* extra = S_CALL(PEM_read_bio_X509)(cert_bio, NULL, sansio_no_password, NULL);
        if (!extra) break;
#if defined(KEEL_TLS_STATIC_AWS_LC)
        if (SSL_CTX_add_extra_chain_cert(ssl_ctx, extra) != 1) {
            X509_free(extra);
            ok = false;
        }
#else
        if (S_CALL(SSL_CTX_ctrl)(ssl_ctx, S_SSL_CTRL_EXTRA_CHAIN_CERT, 0, extra) != 1) {
            S_CALL(X509_free)(extra);
            ok = false;
        }
#endif
    }
    S_CALL(BIO_free)(cert_bio);
    S_CALL(ERR_clear_error)();
    if (!ok) return false;

    BIO* key_bio = S_CALL(BIO_new_mem_buf)(key_pem, (int)key_len);
    if (!key_bio) return false;
    EVP_PKEY* pkey = S_CALL(PEM_read_bio_PrivateKey)(key_bio, NULL, sansio_no_password, NULL);
    S_CALL(BIO_free)(key_bio);
    if (!pkey) return false;
    ok = S_CALL(SSL_CTX_use_PrivateKey)(ssl_ctx, pkey) == 1 &&
         S_CALL(SSL_CTX_check_private_key)(ssl_ctx) == 1;
    S_CALL(EVP_PKEY_free)(pkey);
    S_CALL(ERR_clear_error)();
    return ok;
}

static bool sansio_configure_min_version(SSL_CTX* ssl_ctx, int32_t min_version) {
    int32_t ver = min_version == 0 ? KEEL_TLS_SANSIO_VER_1_2 : min_version;
    if (ver != KEEL_TLS_SANSIO_VER_1_2 && ver != KEEL_TLS_SANSIO_VER_1_3) return false;
#if defined(KEEL_TLS_STATIC_AWS_LC)
    if (SSL_CTX_set_min_proto_version(ssl_ctx, (uint16_t)ver) != 1) return false;
    SSL_CTX_set_mode(ssl_ctx, SSL_MODE_ENABLE_PARTIAL_WRITE | SSL_MODE_ACCEPT_MOVING_WRITE_BUFFER);
#else
    if (S_CALL(SSL_CTX_ctrl)(ssl_ctx, S_SSL_CTRL_SET_MIN_PROTO_VERSION, ver, NULL) != 1) return false;
    S_CALL(SSL_CTX_ctrl)(ssl_ctx, S_SSL_CTRL_MODE,
                         S_SSL_MODE_ENABLE_PARTIAL_WRITE | S_SSL_MODE_ACCEPT_MOVING_WRITE_BUFFER,
                         NULL);
#endif
    return true;
}

static keel_tls_sansio_ctx_t* sansio_ctx_alloc(bool is_server, bool verify_peer,
                                               const uint8_t* alpn_wire, size_t alpn_len,
                                               int32_t* out_err) {
    if (!sansio_ensure_ready()) {
        set_out_err(out_err, KEEL_TLS_SANSIO_ERR_UNAVAILABLE);
        return NULL;
    }
    if (!sansio_validate_alpn(alpn_wire, alpn_len)) {
        set_out_err(out_err, KEEL_TLS_SANSIO_ERR_INVALID_ARG);
        return NULL;
    }
    keel_tls_sansio_ctx_t* ctx = calloc(1, sizeof(*ctx) + alpn_len);
    if (!ctx) {
        set_out_err(out_err, KEEL_TLS_SANSIO_ERR_OOM);
        return NULL;
    }
    atomic_init(&ctx->refs, 1);
    ctx->is_server = is_server;
    ctx->verify_peer = verify_peer;
    ctx->alpn_len = (unsigned int)alpn_len;
    if (alpn_len > 0) memcpy(ctx->alpn, alpn_wire, alpn_len);

    S_CALL(ERR_clear_error)();
    ctx->ssl_ctx = S_CALL(SSL_CTX_new)(is_server ? S_CALL(TLS_server_method)()
                                                 : S_CALL(TLS_client_method)());
    if (!ctx->ssl_ctx) {
        free(ctx);
        set_out_err(out_err, KEEL_TLS_SANSIO_ERR_OOM);
        return NULL;
    }
    S_CALL(SSL_CTX_set_default_passwd_cb)(ctx->ssl_ctx, sansio_no_password);
    return ctx;
}

static bool sansio_finish_ctx(keel_tls_sansio_ctx_t* ctx, int32_t min_version) {
    if (!sansio_configure_min_version(ctx->ssl_ctx, min_version)) return false;
#if defined(KEEL_TLS_STATIC_AWS_LC)
    int verify_mode = ctx->verify_peer
        ? (SSL_VERIFY_PEER | (ctx->is_server ? SSL_VERIFY_FAIL_IF_NO_PEER_CERT : 0))
        : SSL_VERIFY_NONE;
#else
    int verify_mode = ctx->verify_peer
        ? (S_SSL_VERIFY_PEER | (ctx->is_server ? S_SSL_VERIFY_FAIL_IF_NO_PEER_CERT : 0))
        : S_SSL_VERIFY_NONE;
#endif
    S_CALL(SSL_CTX_set_verify)(ctx->ssl_ctx, verify_mode, NULL);

    if (ctx->alpn_len > 0) {
        if (ctx->is_server) {
            S_CALL(SSL_CTX_set_alpn_select_cb)(ctx->ssl_ctx, sansio_alpn_select_cb, ctx);
        } else {
            if (S_CALL(SSL_CTX_set_alpn_protos)(ctx->ssl_ctx, ctx->alpn, ctx->alpn_len) != 0) {
                return false;
            }
        }
    }
    S_CALL(ERR_clear_error)();
    return true;
}

extern bool keel_tls_os_roots_load(void* ctx,
    bool (*paths)(void*, const char*, const char*),
    bool (*add_der)(void*, const unsigned char*, size_t));

static bool sansio_load_paths(void* ctx, const char* file, const char* dir) {
    if (!file && !dir) return S_CALL(SSL_CTX_set_default_verify_paths)(ctx) == 1;
    return S_CALL(SSL_CTX_load_verify_locations)(ctx, file, dir) == 1;
}

static bool sansio_add_der(void* ctx, const unsigned char* der, size_t len) {
    if (!der || !len || len > LONG_MAX) return false;
    const unsigned char* cursor = der;
    X509* cert = S_CALL(d2i_X509)(NULL, &cursor, (long)len);
    if (!cert) return false;
    X509_STORE* store = S_CALL(SSL_CTX_get_cert_store)(ctx);
    bool added = cursor == der + len && store && S_CALL(X509_STORE_add_cert)(store, cert) == 1;
    S_CALL(X509_free)(cert);
    return added;
}

static bool sansio_load_default_trust(SSL_CTX* ssl_ctx) {
    bool loaded = keel_tls_os_roots_load(ssl_ctx, sansio_load_paths, sansio_add_der);
    S_CALL(ERR_clear_error)();
    return loaded;
}

keel_tls_sansio_ctx_t* keel_tls_sansio_client_ctx_create_pem(
    const uint8_t* ca_pem, size_t ca_pem_len,
    const uint8_t* client_cert_pem, size_t client_cert_pem_len,
    const uint8_t* client_key_pem, size_t client_key_pem_len,
    int32_t min_version,
    const uint8_t* alpn_wire, size_t alpn_wire_len,
    int32_t verify_peer,
    int32_t* out_err) {
#if defined(_WIN32)
    if (sansio_using_schannel()) {
        return (keel_tls_sansio_ctx_t*)keel_tls_schannel_client_ctx_create_pem(
            ca_pem, ca_pem_len, client_cert_pem, client_cert_pem_len,
            client_key_pem, client_key_pem_len, min_version,
            alpn_wire, alpn_wire_len, verify_peer, out_err);
    }
#endif
    if ((!ca_pem && ca_pem_len > 0) ||
        (!client_cert_pem && client_cert_pem_len > 0) ||
        (!client_key_pem && client_key_pem_len > 0) ||
        ((client_cert_pem_len > 0) != (client_key_pem_len > 0))) {
        set_out_err(out_err, KEEL_TLS_SANSIO_ERR_INVALID_ARG);
        return NULL;
    }
    keel_tls_sansio_ctx_t* ctx = sansio_ctx_alloc(false, verify_peer != 0,
                                                  alpn_wire, alpn_wire_len, out_err);
    if (!ctx) return NULL;

    if (ctx->verify_peer) {
        bool trust_ok = false;
        if (ca_pem && ca_pem_len > 0) {
            X509_STORE* store = S_CALL(SSL_CTX_get_cert_store)(ctx->ssl_ctx);
            trust_ok = sansio_load_ca_pem(store, ca_pem, ca_pem_len);
        } else {
            trust_ok = sansio_load_default_trust(ctx->ssl_ctx);
        }
        if (!trust_ok) goto fail;
    }

    if (client_cert_pem_len > 0) {
        if (!sansio_load_cert_chain_and_key_pem(ctx->ssl_ctx,
                client_cert_pem, client_cert_pem_len,
                client_key_pem, client_key_pem_len)) {
            goto fail;
        }
    }

    if (!sansio_finish_ctx(ctx, min_version)) goto fail;
    set_out_err(out_err, KEEL_TLS_SANSIO_OK);
    return ctx;

fail:
    keel_tls_sansio_ctx_destroy(ctx);
    S_CALL(ERR_clear_error)();
    set_out_err(out_err, KEEL_TLS_SANSIO_ERR_CONFIG);
    return NULL;
}

keel_tls_sansio_ctx_t* keel_tls_sansio_client_ctx_create_files(
    const char* ca_file,
    const char* client_cert_file,
    const char* client_key_file,
    int32_t min_version,
    const uint8_t* alpn_wire, size_t alpn_wire_len,
    int32_t verify_peer,
    int32_t* out_err) {
#if defined(_WIN32)
    if (sansio_using_schannel()) {
        return (keel_tls_sansio_ctx_t*)keel_tls_schannel_client_ctx_create_files(
            ca_file, client_cert_file, client_key_file, min_version,
            alpn_wire, alpn_wire_len, verify_peer, out_err);
    }
#endif
    bool has_cert = client_cert_file && client_cert_file[0] != '\0';
    bool has_key = client_key_file && client_key_file[0] != '\0';
    if (has_cert != has_key) {
        set_out_err(out_err, KEEL_TLS_SANSIO_ERR_INVALID_ARG);
        return NULL;
    }
    keel_tls_sansio_ctx_t* ctx = sansio_ctx_alloc(false, verify_peer != 0,
                                                  alpn_wire, alpn_wire_len, out_err);
    if (!ctx) return NULL;

    if (ctx->verify_peer) {
        bool trust_ok = false;
        if (ca_file && ca_file[0] != '\0') {
            trust_ok = S_CALL(SSL_CTX_load_verify_locations)(ctx->ssl_ctx, ca_file, NULL) == 1;
        } else {
            trust_ok = sansio_load_default_trust(ctx->ssl_ctx);
        }
        if (!trust_ok) goto fail;
    }

    if (has_cert) {
#if defined(KEEL_TLS_STATIC_AWS_LC)
        int pem_type = SSL_FILETYPE_PEM;
#else
        int pem_type = S_SSL_FILETYPE_PEM;
#endif
        if (S_CALL(SSL_CTX_use_certificate_chain_file)(ctx->ssl_ctx, client_cert_file) != 1 ||
            S_CALL(SSL_CTX_use_PrivateKey_file)(ctx->ssl_ctx, client_key_file, pem_type) != 1 ||
            S_CALL(SSL_CTX_check_private_key)(ctx->ssl_ctx) != 1) {
            goto fail;
        }
    }

    if (!sansio_finish_ctx(ctx, min_version)) goto fail;
    set_out_err(out_err, KEEL_TLS_SANSIO_OK);
    return ctx;

fail:
    keel_tls_sansio_ctx_destroy(ctx);
    S_CALL(ERR_clear_error)();
    set_out_err(out_err, KEEL_TLS_SANSIO_ERR_CONFIG);
    return NULL;
}

keel_tls_sansio_ctx_t* keel_tls_sansio_server_ctx_create_pem(
    const uint8_t* cert_chain_pem, size_t cert_chain_pem_len,
    const uint8_t* key_pem, size_t key_pem_len,
    const uint8_t* client_ca_pem, size_t client_ca_pem_len,
    int32_t min_version,
    const uint8_t* alpn_wire, size_t alpn_wire_len,
    int32_t verify_peer,
    int32_t* out_err) {
#if defined(_WIN32)
    if (sansio_using_schannel()) {
        return (keel_tls_sansio_ctx_t*)keel_tls_schannel_server_ctx_create_pem(
            cert_chain_pem, cert_chain_pem_len, key_pem, key_pem_len,
            client_ca_pem, client_ca_pem_len, min_version,
            alpn_wire, alpn_wire_len, verify_peer, out_err);
    }
#endif
    if (!cert_chain_pem || cert_chain_pem_len == 0 ||
        !key_pem || key_pem_len == 0 ||
        (!client_ca_pem && client_ca_pem_len > 0) ||
        (verify_peer != 0 && (!client_ca_pem || client_ca_pem_len == 0))) {
        set_out_err(out_err, KEEL_TLS_SANSIO_ERR_INVALID_ARG);
        return NULL;
    }
    keel_tls_sansio_ctx_t* ctx = sansio_ctx_alloc(true, verify_peer != 0,
                                                  alpn_wire, alpn_wire_len, out_err);
    if (!ctx) return NULL;

    if (!sansio_load_cert_chain_and_key_pem(ctx->ssl_ctx,
            cert_chain_pem, cert_chain_pem_len,
            key_pem, key_pem_len)) {
        goto fail;
    }

    if (ctx->verify_peer) {
        X509_STORE* store = S_CALL(X509_STORE_new)();
        if (!store) goto fail;
        bool ok = sansio_load_ca_pem(store, client_ca_pem, client_ca_pem_len);
#if defined(KEEL_TLS_STATIC_AWS_LC)
        if (ok && SSL_CTX_set0_verify_cert_store(ctx->ssl_ctx, store) == 1) {
            store = NULL;
        } else {
            ok = false;
        }
#else
        if (ok && S_CALL(SSL_CTX_ctrl)(ctx->ssl_ctx, S_SSL_CTRL_SET_VERIFY_CERT_STORE, 0, store) == 1) {
            store = NULL;
        } else {
            ok = false;
        }
#endif
        if (store) S_CALL(X509_STORE_free)(store);
        if (!ok) goto fail;
    }

    if (!sansio_finish_ctx(ctx, min_version)) goto fail;
    set_out_err(out_err, KEEL_TLS_SANSIO_OK);
    return ctx;

fail:
    keel_tls_sansio_ctx_destroy(ctx);
    S_CALL(ERR_clear_error)();
    set_out_err(out_err, KEEL_TLS_SANSIO_ERR_CONFIG);
    return NULL;
}

keel_tls_sansio_ctx_t* keel_tls_sansio_server_ctx_create_files(
    const char* cert_file,
    const char* key_file,
    const char* client_ca_file,
    int32_t min_version,
    const uint8_t* alpn_wire, size_t alpn_wire_len,
    int32_t verify_peer,
    int32_t* out_err) {
#if defined(_WIN32)
    if (sansio_using_schannel()) {
        return (keel_tls_sansio_ctx_t*)keel_tls_schannel_server_ctx_create_files(
            cert_file, key_file, client_ca_file, min_version,
            alpn_wire, alpn_wire_len, verify_peer, out_err);
    }
#endif
    if (!cert_file || !cert_file[0] || !key_file || !key_file[0] ||
        (verify_peer != 0 && (!client_ca_file || !client_ca_file[0]))) {
        set_out_err(out_err, KEEL_TLS_SANSIO_ERR_INVALID_ARG);
        return NULL;
    }
    keel_tls_sansio_ctx_t* ctx = sansio_ctx_alloc(true, verify_peer != 0,
                                                  alpn_wire, alpn_wire_len, out_err);
    if (!ctx) return NULL;

#if defined(KEEL_TLS_STATIC_AWS_LC)
    int pem_type = SSL_FILETYPE_PEM;
#else
    int pem_type = S_SSL_FILETYPE_PEM;
#endif
    if (S_CALL(SSL_CTX_use_certificate_chain_file)(ctx->ssl_ctx, cert_file) != 1 ||
        S_CALL(SSL_CTX_use_PrivateKey_file)(ctx->ssl_ctx, key_file, pem_type) != 1 ||
        S_CALL(SSL_CTX_check_private_key)(ctx->ssl_ctx) != 1) {
        goto fail;
    }

    if (ctx->verify_peer) {
        X509_STORE* store = S_CALL(X509_STORE_new)();
        if (!store) goto fail;
#if defined(KEEL_TLS_STATIC_AWS_LC)
        bool ok = X509_STORE_load_locations(store, client_ca_file, NULL) == 1 &&
                  SSL_CTX_set0_verify_cert_store(ctx->ssl_ctx, store) == 1;
#else
        bool ok = S_CALL(X509_STORE_load_file)(store, client_ca_file) == 1 &&
                  S_CALL(SSL_CTX_ctrl)(ctx->ssl_ctx, S_SSL_CTRL_SET_VERIFY_CERT_STORE, 0, store) == 1;
#endif
        if (!ok) {
            S_CALL(X509_STORE_free)(store);
            goto fail;
        }
    }

    if (!sansio_finish_ctx(ctx, min_version)) goto fail;
    set_out_err(out_err, KEEL_TLS_SANSIO_OK);
    return ctx;

fail:
    keel_tls_sansio_ctx_destroy(ctx);
    S_CALL(ERR_clear_error)();
    set_out_err(out_err, KEEL_TLS_SANSIO_ERR_CONFIG);
    return NULL;
}

void keel_tls_sansio_ctx_retain(keel_tls_sansio_ctx_t* ctx) {
#if defined(_WIN32)
    if (sansio_using_schannel()) {
        keel_tls_schannel_ctx_retain((keel_tls_schannel_ctx_t*)ctx);
        return;
    }
#endif
    if (!ctx) return;
    atomic_fetch_add_explicit(&ctx->refs, 1, memory_order_relaxed);
}

void keel_tls_sansio_ctx_destroy(keel_tls_sansio_ctx_t* ctx) {
#if defined(_WIN32)
    if (sansio_using_schannel()) {
        keel_tls_schannel_ctx_destroy((keel_tls_schannel_ctx_t*)ctx);
        return;
    }
#endif
    if (!ctx) return;
    if (atomic_fetch_sub_explicit(&ctx->refs, 1, memory_order_acq_rel) != 1) return;
    if (ctx->ssl_ctx) S_CALL(SSL_CTX_free)(ctx->ssl_ctx);
    free(ctx);
}

/* Project-level client hostname / SNI input budget (255 bytes):
 * Aligns with RFC 6066 TLS SNI HostName (TLSEXT_MAXLEN_host_name = 255) and
 * RFC 1035 DNS presentation length ceiling while covering IPv4/IPv6 text literals.
 * Enforced before scanning, allocating, or copying caller bytes. */
#define KEEL_TLS_SANSIO_MAX_HOSTNAME_LEN ((size_t)255)

static bool sansio_apply_sni(SSL* ssl, bool verify_peer, const char* sni, size_t sni_len) {
    if (!sni || sni_len == 0) return !verify_peer;
    if (sni_len > KEEL_TLS_SANSIO_MAX_HOSTNAME_LEN) return false;
    if (memchr(sni, '\0', sni_len) != NULL) return false;
    char host[KEEL_TLS_SANSIO_MAX_HOSTNAME_LEN + 1];
    memcpy(host, sni, sni_len);
    host[sni_len] = '\0';

    unsigned char ip_addr[16];
    bool is_ip = SANSIO_INET_PTON(AF_INET, host, ip_addr) == 1 ||
                 SANSIO_INET_PTON(AF_INET6, host, ip_addr) == 1;
    bool ok = true;
    if (verify_peer) {
        X509_VERIFY_PARAM* param = S_CALL(SSL_get0_param)(ssl);
        if (!param) {
            ok = false;
        } else if (is_ip) {
            ok = S_CALL(X509_VERIFY_PARAM_set1_ip_asc)(param, host) == 1;
        } else {
#if defined(KEEL_TLS_STATIC_AWS_LC)
            X509_VERIFY_PARAM_set_hostflags(param, X509_CHECK_FLAG_NO_PARTIAL_WILDCARDS);
#else
            S_CALL(X509_VERIFY_PARAM_set_hostflags)(param, S_X509_CHECK_FLAG_NO_PARTIAL_WILDCARDS);
#endif
            ok = S_CALL(X509_VERIFY_PARAM_set1_host)(param, host, sni_len) == 1;
        }
    }
    if (ok && !is_ip) {
#if defined(KEEL_TLS_STATIC_AWS_LC)
        ok = SSL_set_tlsext_host_name(ssl, host) == 1;
#else
        ok = S_CALL(SSL_ctrl)(ssl, S_SSL_CTRL_SET_TLSEXT_HOSTNAME, 0, host) == 1;
#endif
    }
    return ok;
}

keel_tls_sansio_session_t* keel_tls_sansio_session_create(
    keel_tls_sansio_ctx_t* ctx,
    const char* sni_hostname, size_t sni_len,
    int32_t* out_err) {
#if defined(_WIN32)
    if (sansio_using_schannel()) {
        return (keel_tls_sansio_session_t*)keel_tls_schannel_session_create(
            (keel_tls_schannel_ctx_t*)ctx, sni_hostname, sni_len, out_err);
    }
#endif
    if (!ctx || (!sni_hostname && sni_len > 0)) {
        set_out_err(out_err, KEEL_TLS_SANSIO_ERR_INVALID_ARG);
        return NULL;
    }
    if (!ctx->is_server) {
        if (ctx->verify_peer && (!sni_hostname || sni_len == 0)) {
            set_out_err(out_err, KEEL_TLS_SANSIO_ERR_INVALID_ARG); /* missing peer identity */
            return NULL;
        }
        if (sni_len > KEEL_TLS_SANSIO_MAX_HOSTNAME_LEN) {
            set_out_err(out_err, KEEL_TLS_SANSIO_ERR_INVALID_ARG);
            return NULL;
        }
    }
    if (!sansio_ensure_ready()) {
        set_out_err(out_err, KEEL_TLS_SANSIO_ERR_UNAVAILABLE);
        return NULL;
    }

    keel_tls_sansio_session_t* session = calloc(1, sizeof(*session));
    if (!session) {
        set_out_err(out_err, KEEL_TLS_SANSIO_ERR_OOM);
        return NULL;
    }
    keel_tls_sansio_ctx_retain(ctx);
    session->ctx = ctx;

    S_CALL(ERR_clear_error)();
    session->ssl = S_CALL(SSL_new)(ctx->ssl_ctx);
    if (!session->ssl) goto fail_oom;

    BIO* rbio = S_CALL(BIO_new)(S_CALL(BIO_s_mem)());
    BIO* wbio = S_CALL(BIO_new)(S_CALL(BIO_s_mem)());
    if (!rbio || !wbio) {
        if (rbio) S_CALL(BIO_free)(rbio);
        if (wbio) S_CALL(BIO_free)(wbio);
        goto fail_oom;
    }
#if defined(KEEL_TLS_STATIC_AWS_LC)
    BIO_set_mem_eof_return(rbio, -1);
    BIO_set_mem_eof_return(wbio, -1);
#else
    S_CALL(BIO_ctrl)(rbio, S_BIO_C_SET_BUF_MEM_EOF_RETURN, -1, NULL);
    S_CALL(BIO_ctrl)(wbio, S_BIO_C_SET_BUF_MEM_EOF_RETURN, -1, NULL);
#endif
    S_CALL(SSL_set_bio)(session->ssl, rbio, wbio);
    session->rbio = rbio;
    session->wbio = wbio;

    if (ctx->is_server) {
        S_CALL(SSL_set_accept_state)(session->ssl);
    } else {
        S_CALL(SSL_set_connect_state)(session->ssl);
        if (sni_hostname && sni_len > 0) {
            if (!sansio_apply_sni(session->ssl, ctx->verify_peer, sni_hostname, sni_len)) {
                keel_tls_sansio_session_destroy(session);
                set_out_err(out_err, KEEL_TLS_SANSIO_ERR_CONFIG);
                return NULL;
            }
        }
    }

    S_CALL(ERR_clear_error)();
    set_out_err(out_err, KEEL_TLS_SANSIO_OK);
    return session;

fail_oom:
    keel_tls_sansio_session_destroy(session);
    S_CALL(ERR_clear_error)();
    set_out_err(out_err, KEEL_TLS_SANSIO_ERR_OOM);
    return NULL;
}

void keel_tls_sansio_session_destroy(keel_tls_sansio_session_t* session) {
#if defined(_WIN32)
    if (sansio_using_schannel()) {
        keel_tls_schannel_session_destroy(
            (keel_tls_schannel_session_t*)session);
        return;
    }
#endif
    if (!session) return;
    if (session->ssl) S_CALL(SSL_free)(session->ssl);
    keel_tls_sansio_ctx_destroy(session->ctx);
    free(session);
}

int64_t keel_tls_sansio_feed_ciphertext(
    keel_tls_sansio_session_t* session,
    const uint8_t* data, size_t len) {
#if defined(_WIN32)
    if (sansio_using_schannel()) {
        return keel_tls_schannel_feed_ciphertext(
            (keel_tls_schannel_session_t*)session, data, len);
    }
#endif
    if (!session || (!data && len > 0)) return KEEL_TLS_SANSIO_ERR_INVALID_ARG;
    if (len == 0) return 0;
    size_t total = 0;
    while (total < len) {
        size_t rem = len - total;
        int chunk = rem > (size_t)INT_MAX ? INT_MAX : (int)rem;
        int written = S_CALL(BIO_write)(session->rbio, data + total, chunk);
        if (written <= 0) {
            return total > 0 ? (int64_t)total : KEEL_TLS_SANSIO_ERR_OOM;
        }
        total += (size_t)written;
    }
    return (int64_t)total;
}

int64_t keel_tls_sansio_drain_ciphertext(
    keel_tls_sansio_session_t* session,
    uint8_t* out, size_t cap) {
#if defined(_WIN32)
    if (sansio_using_schannel()) {
        return keel_tls_schannel_drain_ciphertext(
            (keel_tls_schannel_session_t*)session, out, cap);
    }
#endif
    if (!session || (!out && cap > 0)) return KEEL_TLS_SANSIO_ERR_INVALID_ARG;
#if defined(KEEL_TLS_STATIC_AWS_LC)
    size_t pending = BIO_pending(session->wbio);
#else
    long raw_pending = S_CALL(BIO_ctrl)(session->wbio, S_BIO_CTRL_PENDING, 0, NULL);
    size_t pending = raw_pending > 0 ? (size_t)raw_pending : 0;
#endif
    if (!out && cap == 0) return (int64_t)pending;
    if (pending == 0 || cap == 0) return 0;
    size_t target = pending < cap ? pending : cap;
    size_t total = 0;
    while (total < target) {
        size_t rem = target - total;
        int chunk = rem > (size_t)INT_MAX ? INT_MAX : (int)rem;
        int n = S_CALL(BIO_read)(session->wbio, out + total, chunk);
        if (n <= 0) break;
        total += (size_t)n;
    }
    return (int64_t)total;
}

static bool sansio_verify_failed(const keel_tls_sansio_session_t* session) {
    if (!session->ctx->verify_peer) return false;
#if defined(KEEL_TLS_STATIC_AWS_LC)
    uint32_t err = ERR_peek_last_error();
    int reason = ERR_GET_REASON(err);
    if (ERR_GET_LIB(err) == ERR_LIB_SSL &&
        (reason == SSL_R_CERTIFICATE_VERIFY_FAILED ||
         (session->ctx->is_server && reason == SSL_R_PEER_DID_NOT_RETURN_A_CERTIFICATE))) {
        return true;
    }
    return SSL_get_verify_result(session->ssl) != X509_V_OK;
#else
    unsigned long err = S_CALL(ERR_peek_last_error)();
    if ((err & 0x80000000UL) == 0 && ((err >> S_ERR_LIB_OFFSET) & S_ERR_LIB_MASK) == S_ERR_LIB_SSL) {
        unsigned long reason = err & S_ERR_REASON_MASK;
        if (reason == S_SSL_R_CERTIFICATE_VERIFY_FAILED ||
            (session->ctx->is_server && reason == S_SSL_R_PEER_DID_NOT_RETURN_A_CERTIFICATE))
            return true;
    }
    return S_CALL(SSL_get_verify_result)(session->ssl) != S_X509_V_OK;
#endif
}

int32_t keel_tls_sansio_step_handshake(keel_tls_sansio_session_t* session) {
#if defined(_WIN32)
    if (sansio_using_schannel()) {
        return keel_tls_schannel_step_handshake(
            (keel_tls_schannel_session_t*)session);
    }
#endif
    if (!session) return KEEL_TLS_SANSIO_ERR_INVALID_ARG;
    if (session->failed) return KEEL_TLS_SANSIO_ERR_STATE;
    if (session->handshake_done) return KEEL_TLS_SANSIO_COMPLETE;

    S_CALL(ERR_clear_error)();
    int ret = S_CALL(SSL_do_handshake)(session->ssl);
    if (ret == 1) {
        if (session->ctx->verify_peer) {
            X509* peer = S_CALL(SSL_get0_peer_certificate)(session->ssl);
            long vr = S_CALL(SSL_get_verify_result)(session->ssl);
#if defined(KEEL_TLS_STATIC_AWS_LC)
            bool ok = (peer != NULL && vr == X509_V_OK);
#else
            bool ok = (peer != NULL && vr == S_X509_V_OK);
#endif
            if (!ok) {
                session->failed = true;
                return KEEL_TLS_SANSIO_ERR_VERIFY;
            }
        }
        session->handshake_done = true;
        return sansio_state_after_backend(KEEL_TLS_SANSIO_COMPLETE, true, false);
    }

    int err = S_CALL(SSL_get_error)(session->ssl, ret);
#if defined(KEEL_TLS_STATIC_AWS_LC)
    if (err == SSL_ERROR_WANT_READ) return KEEL_TLS_SANSIO_WANT_READ;
    if (err == SSL_ERROR_WANT_WRITE) return KEEL_TLS_SANSIO_WANT_WRITE;
#else
    if (err == S_SSL_ERROR_WANT_READ) return sansio_state_after_backend(KEEL_TLS_SANSIO_WANT_READ, false, false);
    if (err == S_SSL_ERROR_WANT_WRITE) return sansio_state_after_backend(KEEL_TLS_SANSIO_WANT_WRITE, false, false);
#endif
    session->failed = true;
    int32_t status = sansio_verify_failed(session)
        ? KEEL_TLS_SANSIO_ERR_VERIFY : KEEL_TLS_SANSIO_ERR_HANDSHAKE;
    S_CALL(ERR_clear_error)();
    return sansio_state_after_backend(status, false, true);
}

int64_t keel_tls_sansio_read_plaintext(
    keel_tls_sansio_session_t* session,
    uint8_t* out, size_t cap,
    int32_t* out_status) {
#if defined(_WIN32)
    if (sansio_using_schannel()) {
        return keel_tls_schannel_read_plaintext(
            (keel_tls_schannel_session_t*)session, out, cap, out_status);
    }
#endif
    if (!session || (!out && cap > 0)) {
        set_out_err(out_status, KEEL_TLS_SANSIO_ERR_INVALID_ARG);
        return KEEL_TLS_SANSIO_ERR_INVALID_ARG;
    }
    if (session->failed) {
        set_out_err(out_status, KEEL_TLS_SANSIO_ERR_STATE);
        return KEEL_TLS_SANSIO_ERR_STATE;
    }
    if (cap == 0) {
        set_out_err(out_status, KEEL_TLS_SANSIO_OK);
        return 0;
    }
    if (!session->handshake_done) {
        set_out_err(out_status, KEEL_TLS_SANSIO_ERR_STATE);
        return KEEL_TLS_SANSIO_ERR_STATE;
    }

    size_t req = cap;
#if defined(KEEL_TLS_STATIC_AWS_LC)
    if (req > (size_t)INT_MAX) req = (size_t)INT_MAX;
#endif
    S_CALL(ERR_clear_error)();
    size_t read_bytes = 0;
    int ret = S_CALL(SSL_read_ex)(session->ssl, out, req, &read_bytes);
    if (ret == 1) {
        set_out_err(out_status, KEEL_TLS_SANSIO_OK);
        return (int64_t)read_bytes;
    }

    int err = S_CALL(SSL_get_error)(session->ssl, ret);
#if defined(KEEL_TLS_STATIC_AWS_LC)
    if (err == SSL_ERROR_WANT_READ) {
        set_out_err(out_status, KEEL_TLS_SANSIO_WANT_READ);
        return 0;
    }
    if (err == SSL_ERROR_WANT_WRITE) {
        set_out_err(out_status, KEEL_TLS_SANSIO_WANT_WRITE);
        return 0;
    }
    if (err == SSL_ERROR_ZERO_RETURN) {
        set_out_err(out_status, KEEL_TLS_SANSIO_EOF);
        return 0;
    }
#else
    if (err == S_SSL_ERROR_WANT_READ) {
        set_out_err(out_status, KEEL_TLS_SANSIO_WANT_READ);
        return 0;
    }
    if (err == S_SSL_ERROR_WANT_WRITE) {
        set_out_err(out_status, KEEL_TLS_SANSIO_WANT_WRITE);
        return 0;
    }
    if (err == S_SSL_ERROR_ZERO_RETURN) {
        set_out_err(out_status, KEEL_TLS_SANSIO_EOF);
        return 0;
    }
#endif
    session->failed = true;
    S_CALL(ERR_clear_error)();
    set_out_err(out_status, KEEL_TLS_SANSIO_ERR_PROTOCOL);
    return KEEL_TLS_SANSIO_ERR_PROTOCOL;
}

int64_t keel_tls_sansio_write_plaintext(
    keel_tls_sansio_session_t* session,
    const uint8_t* data, size_t len,
    int32_t* out_status) {
#if defined(_WIN32)
    if (sansio_using_schannel()) {
        return keel_tls_schannel_write_plaintext(
            (keel_tls_schannel_session_t*)session, data, len, out_status);
    }
#endif
    if (!session || (!data && len > 0)) {
        set_out_err(out_status, KEEL_TLS_SANSIO_ERR_INVALID_ARG);
        return KEEL_TLS_SANSIO_ERR_INVALID_ARG;
    }
    if (session->failed) {
        set_out_err(out_status, KEEL_TLS_SANSIO_ERR_STATE);
        return KEEL_TLS_SANSIO_ERR_STATE;
    }
    if (len == 0) {
        set_out_err(out_status, KEEL_TLS_SANSIO_OK);
        return 0;
    }
    if (!session->handshake_done) {
        set_out_err(out_status, KEEL_TLS_SANSIO_ERR_STATE);
        return KEEL_TLS_SANSIO_ERR_STATE;
    }

    size_t req = len;
#if defined(KEEL_TLS_STATIC_AWS_LC)
    if (req > (size_t)INT_MAX) req = (size_t)INT_MAX;
#endif
    S_CALL(ERR_clear_error)();
    size_t written = 0;
    int ret = S_CALL(SSL_write_ex)(session->ssl, data, req, &written);
    if (ret == 1) {
        set_out_err(out_status, KEEL_TLS_SANSIO_OK);
        return (int64_t)written;
    }

    int err = S_CALL(SSL_get_error)(session->ssl, ret);
#if defined(KEEL_TLS_STATIC_AWS_LC)
    if (err == SSL_ERROR_WANT_READ) {
        set_out_err(out_status, KEEL_TLS_SANSIO_WANT_READ);
        return 0;
    }
    if (err == SSL_ERROR_WANT_WRITE) {
        set_out_err(out_status, KEEL_TLS_SANSIO_WANT_WRITE);
        return 0;
    }
#else
    if (err == S_SSL_ERROR_WANT_READ) {
        set_out_err(out_status, KEEL_TLS_SANSIO_WANT_READ);
        return 0;
    }
    if (err == S_SSL_ERROR_WANT_WRITE) {
        set_out_err(out_status, KEEL_TLS_SANSIO_WANT_WRITE);
        return 0;
    }
#endif
    session->failed = true;
    S_CALL(ERR_clear_error)();
    set_out_err(out_status, KEEL_TLS_SANSIO_ERR_PROTOCOL);
    return KEEL_TLS_SANSIO_ERR_PROTOCOL;
}

int32_t keel_tls_sansio_shutdown(keel_tls_sansio_session_t* session) {
#if defined(_WIN32)
    if (sansio_using_schannel()) {
        return keel_tls_schannel_shutdown(
            (keel_tls_schannel_session_t*)session);
    }
#endif
    if (!session) return KEEL_TLS_SANSIO_ERR_INVALID_ARG;
    if (session->failed || !session->handshake_done) return KEEL_TLS_SANSIO_ERR_STATE;

    S_CALL(ERR_clear_error)();
    int ret = S_CALL(SSL_shutdown)(session->ssl);
    if (ret == 1) return KEEL_TLS_SANSIO_COMPLETE;
    if (ret == 0) return KEEL_TLS_SANSIO_WANT_READ;

    int err = S_CALL(SSL_get_error)(session->ssl, ret);
#if defined(KEEL_TLS_STATIC_AWS_LC)
    if (err == SSL_ERROR_WANT_READ) return KEEL_TLS_SANSIO_WANT_READ;
    if (err == SSL_ERROR_WANT_WRITE) return KEEL_TLS_SANSIO_WANT_WRITE;
#else
    if (err == S_SSL_ERROR_WANT_READ) return KEEL_TLS_SANSIO_WANT_READ;
    if (err == S_SSL_ERROR_WANT_WRITE) return KEEL_TLS_SANSIO_WANT_WRITE;
#endif
    session->failed = true;
    S_CALL(ERR_clear_error)();
    return KEEL_TLS_SANSIO_ERR_PROTOCOL;
}

int32_t keel_tls_sansio_is_handshake_complete(const keel_tls_sansio_session_t* session) {
#if defined(_WIN32)
    if (sansio_using_schannel()) {
        return keel_tls_schannel_is_handshake_complete(
            (const keel_tls_schannel_session_t*)session);
    }
#endif
    if (!session) return KEEL_TLS_SANSIO_ERR_INVALID_ARG;
    return session->handshake_done ? 1 : 0;
}

int32_t keel_tls_sansio_protocol_version(const keel_tls_sansio_session_t* session) {
#if defined(_WIN32)
    if (sansio_using_schannel()) {
        return keel_tls_schannel_protocol_version(
            (const keel_tls_schannel_session_t*)session);
    }
#endif
    if (!session) return KEEL_TLS_SANSIO_ERR_INVALID_ARG;
    int ver = S_CALL(SSL_version)(session->ssl);
    if (ver == KEEL_TLS_SANSIO_VER_1_2) return KEEL_TLS_SANSIO_VER_1_2;
    if (ver == KEEL_TLS_SANSIO_VER_1_3) return KEEL_TLS_SANSIO_VER_1_3;
    return KEEL_TLS_SANSIO_VER_UNKNOWN;
}

int64_t keel_tls_sansio_selected_alpn(
    const keel_tls_sansio_session_t* session,
    uint8_t* out, size_t cap) {
#if defined(_WIN32)
    if (sansio_using_schannel()) {
        return keel_tls_schannel_selected_alpn(
            (const keel_tls_schannel_session_t*)session, out, cap);
    }
#endif
    if (!session || (!out && cap > 0)) return KEEL_TLS_SANSIO_ERR_INVALID_ARG;
    const unsigned char* proto = NULL;
    unsigned int len = 0;
    S_CALL(SSL_get0_alpn_selected)(session->ssl, &proto, &len);
    if (!out && cap == 0) return (int64_t)len;
    if (cap < (size_t)len) return KEEL_TLS_SANSIO_ERR_INVALID_ARG;
    if (len > 0 && proto) memcpy(out, proto, len);
    return (int64_t)len;
}
