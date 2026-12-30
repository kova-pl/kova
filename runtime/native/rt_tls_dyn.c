#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif

#include "kova/runtime/rt_tls_dyn.h"
#include "kova/runtime/rt_collections.h"
#include "kova/runtime/rt_internal.h"
#include "rt_socket_internal.h"
#include "rt_tls_config.h"
#if defined(_WIN32)
#include "rt_tls_schannel.h"
#endif

#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(KEEL_TLS_STATIC_AWS_LC)
#include <openssl/bio.h>
#include <openssl/err.h>
#include <openssl/mem.h>
#include <openssl/ssl.h>
#include <openssl/x509.h>
#if !defined(OPENSSL_IS_AWSLC) || !defined(OPENSSL_THREADS)
#error "Static AWS-LC TLS requires thread-enabled AWS-LC headers"
#endif
#if defined(__linux__)
#include <sys/auxv.h>
#elif !defined(_WIN32)
#include <unistd.h>
#endif
#endif

#if defined(_WIN32)
#include <wincrypt.h>
#include <ws2tcpip.h>
typedef HMODULE tls_module_t;
typedef FARPROC tls_symbol_t;
#define TLS_PATH_SEPARATOR "\\"
#define TLS_CA_DIR_SEPARATOR ';'
#define TLS_INET_PTON InetPtonA
#else
#include <arpa/inet.h>
#include <dirent.h>
#define TLS_PATH_SEPARATOR "/"
#define TLS_CA_DIR_SEPARATOR ':'
#if !defined(KEEL_TLS_STATIC_OPENSSL) && !defined(KEEL_TLS_STATIC_AWS_LC)
#include <dlfcn.h>
typedef void* tls_module_t;
typedef void* tls_symbol_t;
#endif
#define TLS_INET_PTON inet_pton
#endif

#if defined(KEEL_TLS_STATIC_AWS_LC)
#define TLS_CALL(name) name
typedef X509_NAME tls_x509_name_t;
enum { BIO_RETRY_MASK = BIO_FLAGS_READ | BIO_FLAGS_WRITE | BIO_FLAGS_IO_SPECIAL | BIO_FLAGS_SHOULD_RETRY };
#else
#define TLS_CALL(name) tls.name

/* Explicit OpenSSL 3 ABI shared by the dynamic and legacy static bindings. */
typedef struct ossl_init_settings_st OPENSSL_INIT_SETTINGS;
typedef struct ssl_st SSL;
typedef struct ssl_ctx_st SSL_CTX;
typedef struct ssl_session_st SSL_SESSION;
typedef struct ssl_method_st SSL_METHOD;
typedef struct x509_st X509;
typedef struct X509_name_st tls_x509_name_t;
typedef struct X509_name_entry_st X509_NAME_ENTRY;
typedef struct asn1_string_st ASN1_STRING;
typedef struct x509_store_st X509_STORE;
typedef struct x509_store_ctx_st X509_STORE_CTX;
typedef struct X509_VERIFY_PARAM_st X509_VERIFY_PARAM;
typedef struct bio_st BIO;
typedef struct bio_method_st BIO_METHOD;

enum {
    SSL_VERIFY_PEER = 1,
    SSL_VERIFY_FAIL_IF_NO_PEER_CERT = 2,
    SSL_ERROR_WANT_READ = 2,
    SSL_ERROR_WANT_WRITE = 3,
    SSL_ERROR_ZERO_RETURN = 6,
    SSL_FILETYPE_PEM = 1,
    SSL_CTRL_MODE = 33,
    SSL_CTRL_SET_SESS_CACHE_MODE = 44,
    SSL_CTRL_SET_TLSEXT_HOSTNAME = 55,
    SSL_CTRL_SET_VERIFY_CERT_STORE = 106,
    SSL_CTRL_SET_MIN_PROTO_VERSION = 123,
    SSL_MODE_ENABLE_PARTIAL_WRITE = 1,
    SSL_MODE_ACCEPT_MOVING_WRITE_BUFFER = 0x2,
    SSL_SESS_CACHE_CLIENT = 1,
    SSL_SESS_CACHE_SERVER = 2,
    SSL_SESS_CACHE_NO_INTERNAL_STORE = 0x200,
    OPENSSL_NPN_NEGOTIATED = 1,
    SSL_TLSEXT_ERR_OK = 0,
    SSL_TLSEXT_ERR_ALERT_FATAL = 2,
    /* ERR_PACK(ERR_LIB_SSL, 0, SSL_R_PEER_DID_NOT_RETURN_A_CERTIFICATE). */
    SSL_MISSING_PEER_CERT_ERROR = (20 << 23) | 199,
    X509_V_OK = 0,
    NID_commonName = 13,
    X509_CHECK_FLAG_NO_PARTIAL_WILDCARDS = 4,
    BIO_TYPE_SOURCE_SINK = 0x0400,
    BIO_CTRL_FLUSH = 11,
    BIO_FLAGS_READ = 1,
    BIO_FLAGS_WRITE = 2,
    BIO_FLAGS_SHOULD_RETRY = 8,
    BIO_RETRY_MASK = 15,
};

#define TLS_SSL_SYMBOLS(X) \
    X(int, OPENSSL_init_ssl, (uint64_t, const OPENSSL_INIT_SETTINGS*)) \
    X(const SSL_METHOD*, TLS_client_method, (void)) \
    X(const SSL_METHOD*, TLS_server_method, (void)) \
    X(SSL_CTX*, SSL_CTX_new, (const SSL_METHOD*)) \
    X(void, SSL_CTX_free, (SSL_CTX*)) \
    X(long, SSL_CTX_ctrl, (SSL_CTX*, int, long, void*)) \
    X(void, SSL_CTX_set_verify, (SSL_CTX*, int, int (*)(int, X509_STORE_CTX*))) \
    X(int, SSL_CTX_load_verify_locations, (SSL_CTX*, const char*, const char*)) \
    X(int, SSL_CTX_use_certificate_chain_file, (SSL_CTX*, const char*)) \
    X(int, SSL_CTX_use_PrivateKey_file, (SSL_CTX*, const char*, int)) \
    X(int, SSL_CTX_check_private_key, (const SSL_CTX*)) \
    X(void, SSL_CTX_set_default_passwd_cb, (SSL_CTX*, int (*)(char*, int, int, void*))) \
    X(X509_STORE*, SSL_CTX_get_cert_store, (const SSL_CTX*)) \
    X(int, SSL_CTX_set_session_id_context, (SSL_CTX*, const unsigned char*, unsigned int)) \
    X(void, SSL_CTX_sess_set_new_cb, (SSL_CTX*, int (*)(SSL*, SSL_SESSION*))) \
    X(int, SSL_CTX_set_alpn_protos, (SSL_CTX*, const unsigned char*, unsigned int)) \
    X(void, SSL_CTX_set_alpn_select_cb, (SSL_CTX*, int (*)(SSL*, const unsigned char**, unsigned char*, const unsigned char*, unsigned int, void*), void*)) \
    X(int, SSL_select_next_proto, (unsigned char**, unsigned char*, const unsigned char*, unsigned int, const unsigned char*, unsigned int)) \
    X(SSL*, SSL_new, (SSL_CTX*)) \
    X(void, SSL_free, (SSL*)) \
    X(void, SSL_set_bio, (SSL*, BIO*, BIO*)) \
    X(BIO*, SSL_get_rbio, (const SSL*)) \
    X(int, SSL_set_session, (SSL*, SSL_SESSION*)) \
    X(int, SSL_session_reused, (const SSL*)) \
    X(SSL_SESSION*, SSL_SESSION_dup, (const SSL_SESSION*)) \
    X(int, SSL_SESSION_is_resumable, (const SSL_SESSION*)) \
    X(void, SSL_SESSION_free, (SSL_SESSION*)) \
    X(void, SSL_get0_alpn_selected, (const SSL*, const unsigned char**, unsigned int*)) \
    X(long, SSL_ctrl, (SSL*, int, long, void*)) \
    X(X509_VERIFY_PARAM*, SSL_get0_param, (SSL*)) \
    X(long, SSL_get_verify_result, (const SSL*)) \
    X(X509*, SSL_get0_peer_certificate, (const SSL*)) \
    X(int, SSL_connect, (SSL*)) \
    X(int, SSL_accept, (SSL*)) \
    X(int, SSL_read_ex, (SSL*, void*, size_t, size_t*)) \
    X(int, SSL_write_ex, (SSL*, const void*, size_t, size_t*)) \
    X(int, SSL_shutdown, (SSL*)) \
    X(int, SSL_get_error, (const SSL*, int))

#define TLS_CRYPTO_SYMBOLS(X) \
    X(unsigned int, OPENSSL_version_major, (void)) \
    X(int, OPENSSL_issetugid, (void)) \
    X(void, ERR_clear_error, (void)) \
    X(unsigned long, ERR_peek_last_error, (void)) \
    X(void, CRYPTO_free, (void*, const char*, int)) \
    X(tls_x509_name_t*, X509_get_subject_name, (const X509*)) \
    X(int, X509_NAME_get_index_by_NID, (const tls_x509_name_t*, int, int)) \
    X(X509_NAME_ENTRY*, X509_NAME_get_entry, (const tls_x509_name_t*, int)) \
    X(ASN1_STRING*, X509_NAME_ENTRY_get_data, (const X509_NAME_ENTRY*)) \
    X(int, ASN1_STRING_to_UTF8, (unsigned char**, const ASN1_STRING*)) \
    X(int, X509_VERIFY_PARAM_set1_host, (X509_VERIFY_PARAM*, const char*, size_t)) \
    X(int, X509_VERIFY_PARAM_set1_ip_asc, (X509_VERIFY_PARAM*, const char*)) \
    X(void, X509_VERIFY_PARAM_set_hostflags, (X509_VERIFY_PARAM*, unsigned int)) \
    X(X509*, d2i_X509, (X509**, const unsigned char**, long)) \
    X(void, X509_free, (X509*)) \
    X(unsigned long, X509_subject_name_hash, (X509*)) \
    X(X509*, PEM_read_bio_X509_AUX, (BIO*, X509**, int (*)(char*, int, int, void*), void*)) \
    X(X509_STORE*, X509_STORE_new, (void)) \
    X(void, X509_STORE_free, (X509_STORE*)) \
    X(int, X509_STORE_up_ref, (X509_STORE*)) \
    X(const char*, X509_get_default_cert_file, (void)) \
    X(const char*, X509_get_default_cert_file_env, (void)) \
    X(const char*, X509_get_default_cert_dir, (void)) \
    X(const char*, X509_get_default_cert_dir_env, (void)) \
    X(int, X509_STORE_load_file, (X509_STORE*, const char*)) \
    X(int, X509_STORE_add_cert, (X509_STORE*, X509*)) \
    X(int, BIO_get_new_index, (void)) \
    X(BIO_METHOD*, BIO_meth_new, (int, const char*)) \
    X(void, BIO_meth_free, (BIO_METHOD*)) \
    X(int, BIO_meth_set_read, (BIO_METHOD*, int (*)(BIO*, char*, int))) \
    X(int, BIO_meth_set_write, (BIO_METHOD*, int (*)(BIO*, const char*, int))) \
    X(int, BIO_meth_set_ctrl, (BIO_METHOD*, long (*)(BIO*, int, long, void*))) \
    X(BIO*, BIO_new, (const BIO_METHOD*)) \
    X(BIO*, BIO_new_file, (const char*, const char*)) \
    X(int, BIO_free, (BIO*)) \
    X(void, BIO_set_init, (BIO*, int)) \
    X(void, BIO_set_data, (BIO*, void*)) \
    X(void*, BIO_get_data, (BIO*)) \
    X(void, BIO_clear_flags, (BIO*, int)) \
    X(void, BIO_set_flags, (BIO*, int))

static struct {
#define DECLARE(result, name, args) result (*name) args;
    TLS_SSL_SYMBOLS(DECLARE)
    TLS_CRYPTO_SYMBOLS(DECLARE)
#undef DECLARE
} tls;
#endif

static BIO_METHOD* socket_method;

typedef struct {
    const char* hostname;
    const char* ca_file;
    const char* cert_file;
    const char* key_file;
    const char* default_ca_file;
    const char* default_ca_dirs;
    int32_t minimum_version;
    bool server;
    bool explicit_default_trust;
} tls_settings_t;

typedef struct {
    atomic_uint refs;
    SSL_CTX* ctx;
#if defined(_WIN32)
    keel_tls_schannel_ctx_t* schannel_ctx;
    bool schannel;
#endif
    tls_settings_t settings;
    bool verify_peer;
    unsigned int alpn_length;
    keel_os_mutex_t session_gate;
    SSL_SESSION* session;
    uint16_t session_port;
    unsigned char alpn[];
} tls_config_t;

typedef struct {
    size_t wait_iterations;
    size_t bio_eagain_count;
    size_t bio_partial_count;
    int last_ssl_error;
} tls_transfer_debug_t;

typedef struct {
    int64_t fd;
    SSL* ssl;
#if defined(_WIN32)
    keel_tls_schannel_session_t* schannel_session;
    uint8_t* tx_buf;
    size_t tx_off;
    size_t tx_len;
    size_t tx_cap;
    int64_t schannel_pending_write;
    bool schannel_write_pending;
    bool schannel;
#endif
    tls_config_t* config;
    uint16_t peer_port;
    bool peer_verified;
    bool failed;
    tls_transfer_debug_t* transfer_debug;
} tls_stream_t;

enum { TLS_CACHE_CAPACITY = 16 };
static const uint64_t tls_cache_ttl_ns = UINT64_C(60) * 1000000000;
static struct {
    tls_config_t* config;
    uint64_t expires;
} tls_cache[TLS_CACHE_CAPACITY];
static keel_os_mutex_t tls_cache_gate;
static bool tls_cache_available;
static bool tls_cache_closed;
static struct {
    X509_STORE* store;
    char* default_ca_file;
    char* default_ca_dirs;
    bool explicit_default_trust;
    uint64_t expires;
} tls_trust_cache;
#if defined(_WIN32)
typedef enum {
    TLS_PROVIDER_NONE = 0,
    TLS_PROVIDER_OPENSSL,
    TLS_PROVIDER_SCHANNEL,
} tls_provider_t;
static tls_provider_t tls_provider;
#endif
static void tls_cache_clear(void);
static bool tls_same_text(const char* left, const char* right);
static bool tls_path_cacheable(const char* path, size_t length);

#if !defined(KEEL_TLS_STATIC_OPENSSL) && !defined(KEEL_TLS_STATIC_AWS_LC)
static tls_module_t tls_open_in(const char* directory, const char* name) {
    char path[1024];
    int length = snprintf(path, sizeof(path), "%s" TLS_PATH_SEPARATOR "%s", directory, name);
    if (length <= 0 || (size_t)length >= sizeof(path)) return NULL;
#if defined(_WIN32)
    return LoadLibraryExA(path, NULL, LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_DEFAULT_DIRS);
#else
    return dlopen(path, RTLD_NOW | RTLD_LOCAL);
#endif
}

static tls_symbol_t tls_symbol(tls_module_t module, const char* name) {
#if defined(_WIN32)
    return GetProcAddress(module, name);
#else
    return dlsym(module, name);
#endif
}

static void tls_unload(tls_module_t module) {
#if defined(_WIN32)
    FreeLibrary(module);
#else
    dlclose(module);
#endif
}
#endif

/* A custom BIO keeps Winsock SOCKET width and suppresses SIGPIPE on POSIX. */
static int tls_bio_transfer(BIO* bio, char* output, const char* input, int length) {
    TLS_CALL(BIO_clear_flags)(bio, BIO_RETRY_MASK);
    if ((!output && !input) || length <= 0) return 0;
    const tls_stream_t* stream = TLS_CALL(BIO_get_data)(bio);
    keel_socket_t fd = (keel_socket_t)stream->fd;
    for (;;) {
        int count = input ? (int)send(fd, input, length, KEEL_SEND_FLAGS)
                          : (int)recv(fd, output, length, 0);
        if (count >= 0) {
            if (stream->transfer_debug && count > 0 && count < length) {
                stream->transfer_debug->bio_partial_count++;
            }
            return count;
        }
        int error = socket_error();
        if (socket_interrupted(error)) continue;
        if (socket_would_block(error)) {
            if (stream->transfer_debug) stream->transfer_debug->bio_eagain_count++;
            TLS_CALL(BIO_set_flags)(bio, (input ? BIO_FLAGS_WRITE : BIO_FLAGS_READ) | BIO_FLAGS_SHOULD_RETRY);
        }
        return -1;
    }
}

static int tls_bio_read(BIO* bio, char* data, int length) {
    return tls_bio_transfer(bio, data, NULL, length);
}

static int tls_bio_write(BIO* bio, const char* data, int length) {
    return tls_bio_transfer(bio, NULL, data, length);
}

static long tls_bio_ctrl(BIO* bio, int command, long arg, void* ptr) {
    (void)bio; (void)arg; (void)ptr;
    return command == BIO_CTRL_FLUSH;
}

static bool tls_initialize_socket_method(void) {
#if !defined(KEEL_TLS_STATIC_AWS_LC)
    if (TLS_CALL(OPENSSL_version_major)() != 3) return false;
#endif
    if (TLS_CALL(OPENSSL_init_ssl)(0, NULL) != 1) return false;
    int bio_index = TLS_CALL(BIO_get_new_index)();
    if (bio_index < 0) return false;
    socket_method = TLS_CALL(BIO_meth_new)(bio_index | BIO_TYPE_SOURCE_SINK, "Keel TCP socket");
    if (socket_method &&
        TLS_CALL(BIO_meth_set_read)(socket_method, tls_bio_read) &&
        TLS_CALL(BIO_meth_set_write)(socket_method, tls_bio_write) &&
        TLS_CALL(BIO_meth_set_ctrl)(socket_method, tls_bio_ctrl)) return true;
    if (socket_method) TLS_CALL(BIO_meth_free)(socket_method);
    socket_method = NULL;
    return false;
}

#if defined(KEEL_TLS_STATIC_AWS_LC)
static void tls_initialize(void) {
    (void)tls_initialize_socket_method();
}
#elif defined(KEEL_TLS_STATIC_OPENSSL)
#define DECLARE(result, name, args) extern result name args;
TLS_SSL_SYMBOLS(DECLARE)
TLS_CRYPTO_SYMBOLS(DECLARE)
#undef DECLARE

static void tls_initialize(void) {
#define BIND(result, name, args) tls.name = name;
    TLS_SSL_SYMBOLS(BIND)
    TLS_CRYPTO_SYMBOLS(BIND)
#undef BIND
    (void)tls_initialize_socket_method();
}
#else
static bool tls_load_pair(const char* directory, const char* crypto_name, const char* ssl_name) {
    tls_module_t crypto = tls_open_in(directory, crypto_name);
    if (!crypto) return false;
    tls_module_t ssl = tls_open_in(directory, ssl_name);
    if (!ssl) goto fail;

#define LOAD_FROM(module, name) do { \
    tls_symbol_t symbol = tls_symbol(module, #name); \
    if (!symbol) goto fail; \
    _Static_assert(sizeof(tls.name) == sizeof(symbol), "dynamic symbol ABI"); \
    memcpy(&tls.name, &symbol, sizeof(symbol)); \
} while (0);
#define LOAD_SSL(result, name, args) LOAD_FROM(ssl, name)
#define LOAD_CRYPTO(result, name, args) LOAD_FROM(crypto, name)
    TLS_SSL_SYMBOLS(LOAD_SSL)
    TLS_CRYPTO_SYMBOLS(LOAD_CRYPTO)
#undef LOAD_CRYPTO
#undef LOAD_SSL
#undef LOAD_FROM

    if (tls_initialize_socket_method()) return true;
fail:
    memset(&tls, 0, sizeof(tls));
    if (ssl) tls_unload(ssl);
    tls_unload(crypto);
    return false;
}

static void tls_initialize(void) {
#if defined(_WIN32)
#if defined(_M_ARM64) || defined(__aarch64__)
#define TLS_WINDOWS_ARCH "-arm64"
#elif defined(_WIN64)
#define TLS_WINDOWS_ARCH "-x64"
#else
#define TLS_WINDOWS_ARCH ""
#endif
    char app[MAX_PATH];
    char system[MAX_PATH];
    const char* dirs[] = { NULL, NULL, "C:\\Program Files\\OpenSSL-Win64\\bin",
                           "C:\\Program Files\\OpenSSL-Win32\\bin" };
    DWORD length = GetModuleFileNameA(NULL, app, sizeof(app));
    if (length && length < sizeof(app)) {
        char* end = strrchr(app, '\\');
        if (end) {
            *end = '\0';
            dirs[0] = app;
        }
    }
    UINT system_length = GetSystemDirectoryA(system, sizeof(system));
    if (system_length && system_length < sizeof(system)) dirs[1] = system;
    for (size_t i = 0; i < sizeof(dirs) / sizeof(dirs[0]); ++i) {
        if (dirs[i] &&
            (tls_load_pair(dirs[i], "libcrypto-3" TLS_WINDOWS_ARCH ".dll", "libssl-3" TLS_WINDOWS_ARCH ".dll") ||
             tls_load_pair(dirs[i], "libcrypto-3.dll", "libssl-3.dll"))) return;
    }
#undef TLS_WINDOWS_ARCH
#else
#if defined(__APPLE__)
    const char* dirs[] = { "/opt/homebrew/opt/openssl@3/lib", "/usr/local/opt/openssl@3/lib",
                           "/opt/local/libexec/openssl3/lib", "/usr/lib", "/usr/local/lib" };
    const char* crypto = "libcrypto.3.dylib";
    const char* ssl = "libssl.3.dylib";
#else
    const char* dirs[] = {
#if defined(__x86_64__)
        "/usr/lib/x86_64-linux-gnu", "/lib/x86_64-linux-gnu",
#elif defined(__aarch64__)
        "/usr/lib/aarch64-linux-gnu", "/lib/aarch64-linux-gnu",
#endif
        "/usr/lib64", "/lib64", "/usr/lib", "/lib", "/usr/local/lib", "/usr/local/lib64",
    };
    const char* crypto = "libcrypto.so.3";
    const char* ssl = "libssl.so.3";
#endif
    for (size_t i = 0; i < sizeof(dirs) / sizeof(dirs[0]); ++i) {
        if (tls_load_pair(dirs[i], crypto, ssl)) return;
    }
#if defined(__APPLE__)
    for (size_t i = 0; i < sizeof(dirs) / sizeof(dirs[0]); ++i) {
        if (tls_load_pair(dirs[i], "libcrypto.dylib", "libssl.dylib")) return;
    }
#endif
#endif
}
#endif

static void tls_initialize_backend(void) {
#if defined(_WIN32)
#if defined(KEEL_TLS_STATIC_OPENSSL) || defined(KEEL_TLS_STATIC_AWS_LC)
    tls_initialize();
    tls_provider = socket_method ? TLS_PROVIDER_OPENSSL : TLS_PROVIDER_NONE;
#else
    const char* requested = getenv("KEEL_TLS_PROVIDER");
    const bool want_openssl = requested && strcmp(requested, "openssl") == 0;
    const bool want_schannel = !requested || strcmp(requested, "schannel") == 0;
    if (want_openssl) tls_initialize();
    if (want_openssl && socket_method) tls_provider = TLS_PROVIDER_OPENSSL;
    else if (want_schannel && keel_tls_schannel_backend_available()) tls_provider = TLS_PROVIDER_SCHANNEL;
    else tls_provider = TLS_PROVIDER_NONE;
#endif
    if (tls_provider == TLS_PROVIDER_NONE) return;
#else
    tls_initialize();
    if (!socket_method) return;
#endif
    if (!keel_os_mutex_init(&tls_cache_gate)) return;
    tls_cache_available = atexit(tls_cache_clear) == 0;
    if (!tls_cache_available) keel_os_mutex_destroy(&tls_cache_gate);
}

#if defined(_WIN32)
static INIT_ONCE tls_once = INIT_ONCE_STATIC_INIT;
static BOOL CALLBACK tls_init_once(PINIT_ONCE once, PVOID arg, PVOID* ctx) {
    (void)once; (void)arg; (void)ctx;
    tls_initialize_backend();
    return TRUE;
}
#else
static pthread_once_t tls_once = PTHREAD_ONCE_INIT;
#endif

int32_t keel_tls_backend_status(void) {
    const char* disabled = getenv("KEEL_TLS_DISABLE");
    if (disabled && strcmp(disabled, "1") == 0) return KEEL_TLS_BACKEND_UNAVAILABLE;
#if defined(_WIN32)
    if (!InitOnceExecuteOnce(&tls_once, tls_init_once, NULL, NULL)) return KEEL_TLS_BACKEND_UNAVAILABLE;
#else
    if (pthread_once(&tls_once, tls_initialize_backend) != 0) return KEEL_TLS_BACKEND_UNAVAILABLE;
#endif
#if defined(_WIN32)
    return tls_provider != TLS_PROVIDER_NONE ? KEEL_TLS_OK : KEEL_TLS_BACKEND_UNAVAILABLE;
#else
    return socket_method ? KEEL_TLS_OK : KEEL_TLS_BACKEND_UNAVAILABLE;
#endif
}

#if defined(_WIN32)
/* OpenSSL's file defaults do not consult the Windows ROOT store. */
static bool tls_windows_roots(X509_STORE* roots) {
    HMODULE crypto_api = LoadLibraryExA("crypt32.dll", NULL, LOAD_LIBRARY_SEARCH_SYSTEM32);
    if (!crypto_api) return false;
    HCERTSTORE (WINAPI *open_store)(HCRYPTPROV_LEGACY, LPCSTR);
    PCCERT_CONTEXT (WINAPI *next_cert)(HCERTSTORE, PCCERT_CONTEXT);
    BOOL (WINAPI *close_store)(HCERTSTORE, DWORD);
    FARPROC open_fn = GetProcAddress(crypto_api, "CertOpenSystemStoreA");
    FARPROC next_fn = GetProcAddress(crypto_api, "CertEnumCertificatesInStore");
    FARPROC close_fn = GetProcAddress(crypto_api, "CertCloseStore");
    bool loaded = false;
    if (open_fn && next_fn && close_fn) {
        memcpy(&open_store, &open_fn, sizeof(open_store));
        memcpy(&next_cert, &next_fn, sizeof(next_cert));
        memcpy(&close_store, &close_fn, sizeof(close_store));
        HCERTSTORE store = open_store(0, "ROOT");
        if (store) {
            PCCERT_CONTEXT cert = NULL;
            while ((cert = next_cert(store, cert)) != NULL) {
                if (cert->cbCertEncoded > LONG_MAX) continue;
                const unsigned char* der = cert->pbCertEncoded;
                X509* root = TLS_CALL(d2i_X509)(NULL, &der, (long)cert->cbCertEncoded);
                if (!root) continue;
                if (TLS_CALL(X509_STORE_add_cert)(roots, root) == 1) loaded = true;
                TLS_CALL(X509_free)(root);
            }
            close_store(store, 0);
        }
    }
    FreeLibrary(crypto_api);
    return loaded;
}
#endif

static bool tls_hash_cert_name(const char* name) {
    if (strspn(name, "0123456789abcdef") != 8 || name[8] != '.') return false;
    size_t digits = strspn(name + 9, "0123456789");
    return digits && name[9 + digits] == '\0';
}

static int tls_no_password(char* buffer, int size, int writing, void* userdata) {
    (void)buffer; (void)size; (void)writing; (void)userdata;
    return 0; /* Keys are unencrypted PEM; never prompt on a carrier. */
}

static bool tls_load_ca_dir(X509_STORE* store, const char* dir, size_t length) {
    /* Default CA directories contain OpenSSL subject-hash links. Load them
     * now, since registering a directory lookup opens files during verify. */
    char path[4096];
    if (!length || length >= sizeof(path) - 2) return false;
    memcpy(path, dir, length);
    path[length++] = TLS_PATH_SEPARATOR[0];
    char* filename = path + length;
    bool loaded = false;
#if defined(_WIN32)
    strcpy(filename, "*");
    WIN32_FIND_DATAA entry;
    HANDLE search = FindFirstFileA(path, &entry);
    if (search == INVALID_HANDLE_VALUE) return false;
    do {
        const char* name = entry.cFileName;
#else
    path[length - 1] = '\0';
    DIR* search = opendir(path);
    if (!search) return false;
    path[length - 1] = TLS_PATH_SEPARATOR[0];
    struct dirent* entry;
    while ((entry = readdir(search)) != NULL) {
        const char* name = entry->d_name;
#endif
        size_t size = strlen(name);
        if (size >= sizeof(path) - length || !tls_hash_cert_name(name)) continue;
        memcpy(filename, name, size + 1);
        BIO* pem = TLS_CALL(BIO_new_file)(path, "r");
        if (!pem) continue;
        X509* cert = TLS_CALL(PEM_read_bio_X509_AUX)(pem, NULL, tls_no_password, NULL);
        TLS_CALL(BIO_free)(pem);
        if (!cert) continue;
        if (TLS_CALL(X509_subject_name_hash)(cert) == strtoul(name, NULL, 16) &&
            TLS_CALL(X509_STORE_add_cert)(store, cert) == 1) loaded = true;
        TLS_CALL(X509_free)(cert);
#if defined(_WIN32)
    } while (FindNextFileA(search, &entry));
    FindClose(search);
#else
    }
    closedir(search);
#endif
    return loaded;
}

static void tls_default_trust_paths(tls_settings_t* settings) {
    settings->default_ca_file = NULL;
    settings->default_ca_dirs = NULL;
    settings->explicit_default_trust = false;
    if (settings->server || settings->ca_file) return;
#if defined(KEEL_TLS_STATIC_AWS_LC) && defined(__linux__)
    const bool privileged = getauxval(AT_SECURE) != 0;
#elif defined(KEEL_TLS_STATIC_AWS_LC) && !defined(_WIN32)
    const bool privileged = issetugid() != 0;
#elif defined(KEEL_TLS_STATIC_AWS_LC)
    const bool privileged = false;
#else
    const bool privileged = TLS_CALL(OPENSSL_issetugid)() != 0;
#endif
    const char* file_env = privileged ? NULL : TLS_CALL(X509_get_default_cert_file_env)();
    const char* dirs_env = privileged ? NULL : TLS_CALL(X509_get_default_cert_dir_env)();
    const char* file = file_env ? getenv(file_env) : NULL;
    const char* dirs = dirs_env ? getenv(dirs_env) : NULL;
    /* An explicit trust boundary must not be broadened by default or platform roots. */
    if (file || dirs) {
        settings->explicit_default_trust = true;
        settings->default_ca_file = (file && file[0]) ? file : NULL;
        settings->default_ca_dirs = (dirs && dirs[0]) ? dirs : NULL;
        return;
    }
    const char* default_file = TLS_CALL(X509_get_default_cert_file)();
    const char* default_dirs = TLS_CALL(X509_get_default_cert_dir)();
    settings->default_ca_file = (default_file && default_file[0]) ? default_file : NULL;
    settings->default_ca_dirs = (default_dirs && default_dirs[0]) ? default_dirs : NULL;
}

static char* tls_dup_text(const char* text) {
    if (!text) return NULL;
    size_t size = strlen(text) + 1;
    char* copy = malloc(size);
    if (copy) memcpy(copy, text, size);
    return copy;
}

static bool tls_store_load_file(X509_STORE* store, const char* path) {
#if defined(KEEL_TLS_STATIC_AWS_LC)
    return X509_STORE_load_locations(store, path, NULL) == 1;
#else
    return TLS_CALL(X509_STORE_load_file)(store, path) == 1;
#endif
}

static bool tls_ctx_set1_verify_store(SSL_CTX* ctx, X509_STORE* store) {
#if defined(KEEL_TLS_STATIC_AWS_LC)
    return SSL_CTX_set1_verify_cert_store(ctx, store) == 1;
#else
    return TLS_CALL(SSL_CTX_ctrl)(ctx, SSL_CTRL_SET_VERIFY_CERT_STORE, 1, store) == 1;
#endif
}

static bool tls_default_trust_cacheable(const tls_settings_t* settings) {
    if (settings->default_ca_file &&
        !tls_path_cacheable(settings->default_ca_file, strlen(settings->default_ca_file))) {
        return false;
    }
    const char* dir = settings->default_ca_dirs;
    while (dir && *dir) {
        const char* end = strchr(dir, TLS_CA_DIR_SEPARATOR);
        if (!tls_path_cacheable(dir, end ? (size_t)(end - dir) : strlen(dir))) return false;
        dir = end ? end + 1 : NULL;
    }
    return true;
}

static X509_STORE* tls_trust_cache_get(const tls_settings_t* settings, X509_STORE* candidate) {
    X509_STORE* chosen = NULL;
    X509_STORE* evicted_store = NULL;
    char* evicted_file = NULL;
    char* evicted_dirs = NULL;
    const uint64_t now = keel_monotonic_now_ns();
    keel_os_mutex_lock(&tls_cache_gate);
    if (!tls_cache_closed) {
        if (tls_trust_cache.store && tls_trust_cache.expires > now &&
            tls_trust_cache.explicit_default_trust == settings->explicit_default_trust &&
            tls_same_text(tls_trust_cache.default_ca_file, settings->default_ca_file) &&
            tls_same_text(tls_trust_cache.default_ca_dirs, settings->default_ca_dirs)) {
            if (TLS_CALL(X509_STORE_up_ref)(tls_trust_cache.store) == 1) {
                chosen = tls_trust_cache.store;
            }
        } else if (candidate) {
            char* file_copy = tls_dup_text(settings->default_ca_file);
            char* dirs_copy = tls_dup_text(settings->default_ca_dirs);
            bool dup_ok = (!settings->default_ca_file || file_copy) &&
                          (!settings->default_ca_dirs || dirs_copy);
            if (dup_ok && TLS_CALL(X509_STORE_up_ref)(candidate) == 1) {
                evicted_store = tls_trust_cache.store;
                evicted_file = tls_trust_cache.default_ca_file;
                evicted_dirs = tls_trust_cache.default_ca_dirs;
                tls_trust_cache.store = candidate;
                tls_trust_cache.default_ca_file = file_copy;
                tls_trust_cache.default_ca_dirs = dirs_copy;
                tls_trust_cache.explicit_default_trust = settings->explicit_default_trust;
                tls_trust_cache.expires = now + tls_cache_ttl_ns;
            } else {
                free(file_copy);
                free(dirs_copy);
            }
        }
    }
    keel_os_mutex_unlock(&tls_cache_gate);
    if (evicted_store) TLS_CALL(X509_STORE_free)(evicted_store);
    free(evicted_file);
    free(evicted_dirs);
    return chosen;
}

static X509_STORE* tls_build_default_trust_store(const tls_settings_t* settings) {
    X509_STORE* store = TLS_CALL(X509_STORE_new)();
    if (!store) return NULL;
    bool loaded = false;
    if (settings->default_ca_file && settings->default_ca_file[0]) {
        loaded = tls_store_load_file(store, settings->default_ca_file);
    }
    const char* dirs = settings->default_ca_dirs;
    if (dirs && dirs[0]) {
        for (const char* end; *dirs; dirs = end + 1) {
            end = strchr(dirs, TLS_CA_DIR_SEPARATOR);
            size_t length = end ? (size_t)(end - dirs) : strlen(dirs);
            if (length && tls_load_ca_dir(store, dirs, length)) loaded = true;
            if (!end) break;
        }
    }
    if (!settings->explicit_default_trust) {
#if defined(__APPLE__)
        if (tls_store_load_file(store, "/etc/ssl/cert.pem")) loaded = true;
#elif defined(_WIN32)
        if (tls_windows_roots(store)) loaded = true;
#endif
    }
    if (!loaded) {
        TLS_CALL(X509_STORE_free)(store);
        return NULL;
    }
    return store;
}

static bool tls_trust(SSL_CTX* ctx, const tls_settings_t* settings) {
    if (settings->ca_file) {
        return settings->ca_file[0] &&
               TLS_CALL(SSL_CTX_load_verify_locations)(ctx, settings->ca_file, NULL) == 1;
    }
    const bool cacheable = tls_cache_available && tls_default_trust_cacheable(settings);
    X509_STORE* store = cacheable ? tls_trust_cache_get(settings, NULL) : NULL;
    if (!store) {
        store = tls_build_default_trust_store(settings);
        if (!store) return false;
        if (cacheable) {
            X509_STORE* existing = tls_trust_cache_get(settings, store);
            if (existing) {
                TLS_CALL(X509_STORE_free)(store);
                store = existing;
            }
        }
    }
    bool ok = tls_ctx_set1_verify_store(ctx, store);
    TLS_CALL(X509_STORE_free)(store);
    return ok;
}

static bool tls_trust_client_certificates(SSL_CTX* ctx, const char* ca_file) {
    X509_STORE* store = TLS_CALL(X509_STORE_new)();
    if (!store) return false;
    /* SSL_CTX_set0_verify_cert_store replaces any peer verification store
     * and transfers ownership to ctx on success. */
#if defined(KEEL_TLS_STATIC_AWS_LC)
    if (X509_STORE_load_locations(store, ca_file, NULL) == 1 &&
        SSL_CTX_set0_verify_cert_store(ctx, store) == 1) return true;
#else
    if (TLS_CALL(X509_STORE_load_file)(store, ca_file) == 1 &&
        TLS_CALL(SSL_CTX_ctrl)(ctx, SSL_CTRL_SET_VERIFY_CERT_STORE, 0, store) == 1) return true;
#endif
    TLS_CALL(X509_STORE_free)(store);
    return false;
}

static bool tls_verify_hostname(SSL* ssl, const char* hostname) {
    unsigned char address[16];
    X509_VERIFY_PARAM* param = TLS_CALL(SSL_get0_param)(ssl);
    if (TLS_INET_PTON(AF_INET, hostname, address) == 1 || TLS_INET_PTON(AF_INET6, hostname, address) == 1) {
        return TLS_CALL(X509_VERIFY_PARAM_set1_ip_asc)(param, hostname) == 1;
    }
    TLS_CALL(X509_VERIFY_PARAM_set_hostflags)(param, X509_CHECK_FLAG_NO_PARTIAL_WILDCARDS);
    if (TLS_CALL(X509_VERIFY_PARAM_set1_host)(param, hostname, 0) != 1) return false;
#if defined(KEEL_TLS_STATIC_AWS_LC)
    return SSL_set_tlsext_host_name(ssl, hostname) == 1;
#else
    return TLS_CALL(SSL_ctrl)(ssl, SSL_CTRL_SET_TLSEXT_HOSTNAME, 0, (void*)hostname) == 1;
#endif
}

static bool tls_peer_verification_failed(const SSL* ssl, bool server) {
#if defined(KEEL_TLS_STATIC_AWS_LC)
    /* Until a session exists, SSL_get_verify_result reports INVALID_CALL. */
    (void)ssl;
    uint32_t error = ERR_peek_last_error();
    int reason = ERR_GET_REASON(error);
    return ERR_GET_LIB(error) == ERR_LIB_SSL &&
           (reason == SSL_R_CERTIFICATE_VERIFY_FAILED ||
            (server && reason == SSL_R_PEER_DID_NOT_RETURN_A_CERTIFICATE));
#else
    return TLS_CALL(SSL_get_verify_result)(ssl) != X509_V_OK ||
           (server && TLS_CALL(ERR_peek_last_error)() == SSL_MISSING_PEER_CERT_ERROR);
#endif
}

static keel_tls_status_t tls_ready(uint64_t deadline) {
    keel_cancel_state_t* cancel = keel_cancel_current();
    if (keel_cancel_is_canceled(cancel)) return KEEL_TLS_CANCELED;
    if (cancel && cancel->deadline_ns > 0 &&
        (!deadline || (uint64_t)cancel->deadline_ns < deadline)) {
        deadline = (uint64_t)cancel->deadline_ns;
    }
    return deadline && keel_monotonic_now_ns() >= deadline ? KEEL_TLS_TIMED_OUT : KEEL_TLS_OK;
}

static keel_tls_status_t tls_wait_events(
        const tls_stream_t* stream, unsigned events, uint64_t deadline) {
    keel_tls_status_t ready = tls_ready(deadline);
    if (ready != KEEL_TLS_OK) return ready;
    keel_io_err_t status = keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)stream->fd, events,
                                                keel_cancel_current(), deadline);
    if (status == KEEL_IO_OK) return KEEL_TLS_OK;
    if (status == KEEL_IO_CANCELED) return KEEL_TLS_CANCELED;
    if (status == KEEL_IO_WOULD_BLOCK) return KEEL_TLS_TIMED_OUT;
    return KEEL_TLS_IO_FAILED;
}

static keel_tls_status_t tls_wait(const tls_stream_t* stream, int ssl_error, uint64_t deadline) {
    unsigned events;
    if (ssl_error == SSL_ERROR_WANT_READ) events = KEEL_REACTOR_READ;
    else if (ssl_error == SSL_ERROR_WANT_WRITE) events = KEEL_REACTOR_WRITE;
    else return KEEL_TLS_IO_FAILED;
    return tls_wait_events(stream, events, deadline);
}

static tls_config_t* tls_config_retain(tls_config_t* config) {
    atomic_fetch_add_explicit(&config->refs, 1, memory_order_relaxed);
    return config;
}

static void tls_config_release(tls_config_t* config) {
    if (!config || atomic_fetch_sub_explicit(&config->refs, 1, memory_order_acq_rel) != 1) return;
#if defined(_WIN32)
    if (config->schannel) {
        keel_tls_schannel_ctx_destroy(config->schannel_ctx);
        keel_os_mutex_destroy(&config->session_gate);
        free(config);
        return;
    }
#endif
    TLS_CALL(SSL_SESSION_free)(config->session);
    TLS_CALL(SSL_CTX_free)(config->ctx);
    keel_os_mutex_destroy(&config->session_gate);
    free(config);
}

#if defined(_WIN32)
static keel_tls_status_t tls_schannel_status(int32_t code) {
    switch (code) {
    case KEEL_TLS_SANSIO_ERR_UNAVAILABLE: return KEEL_TLS_BACKEND_UNAVAILABLE;
    case KEEL_TLS_SANSIO_ERR_INVALID_ARG:
    case KEEL_TLS_SANSIO_ERR_CONFIG: return KEEL_TLS_BAD_CONFIG;
    case KEEL_TLS_SANSIO_ERR_VERIFY: return KEEL_TLS_VERIFICATION_FAILED;
    case KEEL_TLS_SANSIO_ERR_OOM: return KEEL_TLS_IO_FAILED;
    case KEEL_TLS_SANSIO_ERR_HANDSHAKE:
    case KEEL_TLS_SANSIO_ERR_PROTOCOL:
    case KEEL_TLS_SANSIO_ERR_STATE: return KEEL_TLS_HANDSHAKE_FAILED;
    default: return KEEL_TLS_IO_FAILED;
    }
}

static int32_t tls_schannel_flush(tls_stream_t* stream, uint64_t deadline, bool wait) {
    for (;;) {
        const keel_tls_status_t ready = tls_ready(deadline);
        if (ready != KEEL_TLS_OK) return (int32_t)ready;
        if (stream->tx_off < stream->tx_len) {
            const size_t remaining = stream->tx_len - stream->tx_off;
            const int chunk = remaining > (size_t)INT_MAX ? INT_MAX : (int)remaining;
            const int sent = send((keel_socket_t)stream->fd,
                                  (const char*)(stream->tx_buf + stream->tx_off),
                                  chunk, KEEL_SEND_FLAGS);
            if (sent > 0) {
                stream->tx_off += (size_t)sent;
                if (stream->tx_off == stream->tx_len) {
                    stream->tx_off = 0;
                    stream->tx_len = 0;
                }
                continue;
            }
            if (sent == 0) return KEEL_TLS_IO_FAILED;
            const int error = socket_error();
            if (socket_interrupted(error)) continue;
            if (!socket_would_block(error)) return KEEL_TLS_IO_FAILED;
            if (!wait) return KEEL_TLS_WANT_WRITE;
            const keel_tls_status_t status =
                tls_wait_events(stream, KEEL_REACTOR_WRITE, deadline);
            if (status != KEEL_TLS_OK) return (int32_t)status;
            continue;
        }
        const int64_t pending = keel_tls_schannel_drain_ciphertext(
            stream->schannel_session, NULL, 0);
        if (pending < 0) return (int32_t)tls_schannel_status((int32_t)pending);
        if (pending == 0) return KEEL_TLS_OK;
        if ((uint64_t)pending > SIZE_MAX) return KEEL_TLS_IO_FAILED;
        const size_t need = (size_t)pending;
        if (need > stream->tx_cap) {
            uint8_t* grown = (uint8_t*)realloc(stream->tx_buf, need);
            if (!grown) return KEEL_TLS_IO_FAILED;
            stream->tx_buf = grown;
            stream->tx_cap = need;
        }
        const int64_t drained = keel_tls_schannel_drain_ciphertext(
            stream->schannel_session, stream->tx_buf, stream->tx_cap);
        if (drained <= 0) return KEEL_TLS_IO_FAILED;
        stream->tx_off = 0;
        stream->tx_len = (size_t)drained;
    }
}

static int32_t tls_schannel_receive(
        tls_stream_t* stream, uint64_t deadline, bool wait) {
    uint8_t buffer[4096];
    for (;;) {
        const keel_tls_status_t ready = tls_ready(deadline);
        if (ready != KEEL_TLS_OK) return (int32_t)ready;
        const int count = recv((keel_socket_t)stream->fd, (char*)buffer,
                               (int)sizeof(buffer), 0);
        if (count > 0) {
            const int64_t fed = keel_tls_schannel_feed_ciphertext(
                stream->schannel_session, buffer, (size_t)count);
            return fed < 0 ? (int32_t)tls_schannel_status((int32_t)fed)
                           : (int32_t)KEEL_TLS_OK;
        }
        if (count == 0) return KEEL_TLS_IO_FAILED;
        const int error = socket_error();
        if (socket_interrupted(error)) continue;
        if (!socket_would_block(error)) return KEEL_TLS_IO_FAILED;
        if (!wait) return KEEL_TLS_WANT_READ;
        const keel_tls_status_t status =
            tls_wait_events(stream, KEEL_REACTOR_READ, deadline);
        if (status != KEEL_TLS_OK) return (int32_t)status;
    }
}

static int64_t tls_schannel_handshake(
        int64_t fd, tls_config_t* config, uint64_t deadline) {
    keel_tls_status_t status = tls_ready(deadline);
    if (status != KEEL_TLS_OK) return status;
    keel_socket_t socket = (keel_socket_t)fd;
    if (!keel_default_reactor() || !socket_nonblocking(socket) ||
        !socket_disable_sigpipe(socket)) {
        return KEEL_TLS_IO_FAILED;
    }
    tls_stream_t* stream = (tls_stream_t*)calloc(1, sizeof(*stream));
    if (!stream) return KEEL_TLS_IO_FAILED;
    stream->fd = fd;
    stream->config = tls_config_retain(config);
    stream->schannel = true;
    int32_t error = 0;
    stream->schannel_session = keel_tls_schannel_session_create(
        config->schannel_ctx, config->settings.hostname,
        strlen(config->settings.hostname), &error);
    if (!stream->schannel_session) {
        status = tls_schannel_status(error);
        goto fail;
    }
    for (;;) {
        status = tls_ready(deadline);
        if (status != KEEL_TLS_OK) break;
        const int32_t step = keel_tls_schannel_step_handshake(
            stream->schannel_session);
        if (step == KEEL_TLS_SANSIO_COMPLETE) {
            stream->peer_verified = true;
            return (int64_t)(intptr_t)stream;
        }
        int32_t rc;
        if (step == KEEL_TLS_SANSIO_WANT_WRITE) {
            rc = tls_schannel_flush(stream, deadline, true);
        } else if (step == KEEL_TLS_SANSIO_WANT_READ) {
            rc = tls_schannel_receive(stream, deadline, true);
        } else {
            status = tls_schannel_status(step);
            break;
        }
        if (rc != (int32_t)KEEL_TLS_OK) {
            status = (keel_tls_status_t)rc;
            break;
        }
    }
fail:
    keel_tls_schannel_session_destroy(stream->schannel_session);
    free(stream->tx_buf);
    tls_config_release(stream->config);
    free(stream);
    return status;
}

static int64_t tls_schannel_transfer(
        tls_stream_t* stream, char* output, const char* input, size_t length,
        uint64_t deadline, bool wait) {
    if (input) {
        if (stream->schannel_write_pending) {
            const keel_tls_status_t ready = tls_ready(deadline);
            if (ready != KEEL_TLS_OK) {
                stream->failed = true;
                return ready;
            }
            const int64_t consumed = stream->schannel_pending_write;
            const int32_t rc = tls_schannel_flush(stream, deadline, wait);
            if (rc == (int32_t)KEEL_TLS_OK) {
                stream->schannel_write_pending = false;
                stream->schannel_pending_write = 0;
                return consumed;
            }
            if (rc == (int32_t)KEEL_TLS_WANT_WRITE) return KEEL_TLS_WANT_WRITE;
            stream->failed = true;
            return rc;
        }
        for (;;) {
            keel_tls_status_t ready = tls_ready(deadline);
            if (ready != KEEL_TLS_OK) {
                stream->failed = true;
                return ready;
            }
            int32_t rc = tls_schannel_flush(stream, deadline, wait);
            if (rc == (int32_t)KEEL_TLS_WANT_WRITE) return KEEL_TLS_WANT_WRITE;
            if (rc != (int32_t)KEEL_TLS_OK) {
                stream->failed = true;
                return rc;
            }
            int32_t out_status = KEEL_TLS_SANSIO_OK;
            const int64_t consumed = keel_tls_schannel_write_plaintext(
                stream->schannel_session, (const uint8_t*)input, length,
                &out_status);
            if (consumed > 0) {
                rc = tls_schannel_flush(stream, deadline, wait);
                if (rc == (int32_t)KEEL_TLS_WANT_WRITE) {
                    stream->schannel_write_pending = true;
                    stream->schannel_pending_write = consumed;
                    return KEEL_TLS_WANT_WRITE;
                }
                if (rc != (int32_t)KEEL_TLS_OK) {
                    stream->failed = true;
                    return rc;
                }
                return consumed;
            }
            if (consumed < 0) {
                stream->failed = true;
                return tls_schannel_status(
                    out_status != 0 ? out_status : (int32_t)consumed);
            }
            if (out_status == KEEL_TLS_SANSIO_WANT_WRITE) {
                if (!wait) return KEEL_TLS_WANT_WRITE;
                continue;
            }
            if (out_status == KEEL_TLS_SANSIO_WANT_READ) {
                rc = tls_schannel_receive(stream, deadline, wait);
                if (rc == (int32_t)KEEL_TLS_WANT_READ) return KEEL_TLS_WANT_READ;
                if (rc != (int32_t)KEEL_TLS_OK) {
                    stream->failed = true;
                    return rc;
                }
                continue;
            }
            stream->failed = true;
            return KEEL_TLS_IO_FAILED;
        }
    }
    for (;;) {
        keel_tls_status_t ready = tls_ready(deadline);
        if (ready != KEEL_TLS_OK) {
            stream->failed = true;
            return ready;
        }
        int32_t rc = tls_schannel_flush(stream, deadline, wait);
        if (rc == (int32_t)KEEL_TLS_WANT_WRITE) return KEEL_TLS_WANT_WRITE;
        if (rc != (int32_t)KEEL_TLS_OK) {
            stream->failed = true;
            return rc;
        }
        int32_t out_status = KEEL_TLS_SANSIO_OK;
        const int64_t got = keel_tls_schannel_read_plaintext(
            stream->schannel_session, (uint8_t*)output, length, &out_status);
        if (got > 0) return got;
        if (got < 0) {
            stream->failed = true;
            return tls_schannel_status(
                out_status != 0 ? out_status : (int32_t)got);
        }
        if (out_status == KEEL_TLS_SANSIO_EOF) return 0;
        if (out_status == KEEL_TLS_SANSIO_WANT_WRITE) {
            if (!wait) return KEEL_TLS_WANT_WRITE;
            continue;
        }
        if (out_status == KEEL_TLS_SANSIO_WANT_READ) {
            rc = tls_schannel_receive(stream, deadline, wait);
            if (rc == (int32_t)KEEL_TLS_WANT_READ) return KEEL_TLS_WANT_READ;
            if (rc != (int32_t)KEEL_TLS_OK) {
                stream->failed = true;
                return rc;
            }
            continue;
        }
        stream->failed = true;
        return KEEL_TLS_IO_FAILED;
    }
}

static int32_t tls_schannel_close(
        tls_stream_t* stream, uint64_t deadline, bool wait_for_peer) {
    keel_tls_status_t status = KEEL_TLS_OK;
    while (!stream->failed) {
        status = tls_ready(deadline);
        if (status != KEEL_TLS_OK) break;
        const int32_t rc = keel_tls_schannel_shutdown(
            stream->schannel_session);
        if (rc == KEEL_TLS_SANSIO_COMPLETE) break;
        if (rc == KEEL_TLS_SANSIO_WANT_WRITE) {
            status = (keel_tls_status_t)tls_schannel_flush(
                stream, deadline, true);
            if (status != KEEL_TLS_OK) break;
            continue;
        }
        if (rc == KEEL_TLS_SANSIO_WANT_READ) {
            if (!wait_for_peer) break;
            status = (keel_tls_status_t)tls_schannel_receive(
                stream, deadline, true);
            if (status != KEEL_TLS_OK) break;
            continue;
        }
        status = KEEL_TLS_IO_FAILED;
        break;
    }
    keel_tls_schannel_session_destroy(stream->schannel_session);
    free(stream->tx_buf);
    tls_config_release(stream->config);
    keel_tcp_close(stream->fd);
    free(stream);
    return status;
}
#endif

static int tls_select_alpn(SSL* ssl, const unsigned char** out, unsigned char* out_length,
                           const unsigned char* peer, unsigned int peer_length, void* arg) {
    (void)ssl;
    const tls_config_t* config = arg;
    unsigned char* selected = NULL;
    if (TLS_CALL(SSL_select_next_proto)(&selected, out_length, config->alpn, config->alpn_length,
                                  peer, peer_length) != OPENSSL_NPN_NEGOTIATED) {
        return SSL_TLSEXT_ERR_ALERT_FATAL;
    }
    *out = selected;
    return SSL_TLSEXT_ERR_OK;
}

static int tls_save_session(SSL* ssl, SSL_SESSION* session) {
    tls_stream_t* stream = TLS_CALL(BIO_get_data)(TLS_CALL(SSL_get_rbio)(ssl));
    if (!stream->peer_port || TLS_CALL(SSL_get_verify_result)(ssl) != X509_V_OK ||
        !TLS_CALL(SSL_get0_peer_certificate)(ssl)) return 0;
    /* The original connection can still change its session on shutdown.
     * Keep an independent ticket for the next connection. */
#if defined(KEEL_TLS_STATIC_AWS_LC)
    uint8_t* encoded = NULL;
    size_t encoded_length = 0;
    if (!SSL_SESSION_to_bytes(session, &encoded, &encoded_length)) return 0;
    SSL_SESSION* ticket = SSL_SESSION_from_bytes(encoded, encoded_length, stream->config->ctx);
    OPENSSL_clear_free(encoded, encoded_length);
#else
    SSL_SESSION* ticket = TLS_CALL(SSL_SESSION_dup)(session);
#endif
    if (!ticket) return 0;
    tls_config_t* config = stream->config;
    keel_os_mutex_lock(&config->session_gate);
    SSL_SESSION* previous = config->session;
    config->session = ticket;
    config->session_port = stream->peer_port;
    keel_os_mutex_unlock(&config->session_gate);
    TLS_CALL(SSL_SESSION_free)(previous);
    return 0;
}

static uint16_t tls_peer_port(int64_t fd) {
    struct sockaddr_storage addr;
    keel_socklen_t size = sizeof(addr);
    if (getpeername((keel_socket_t)fd, (struct sockaddr*)&addr, &size) != 0) return 0;
    if (addr.ss_family == AF_INET) return ((const struct sockaddr_in*)&addr)->sin_port;
    if (addr.ss_family == AF_INET6) return ((const struct sockaddr_in6*)&addr)->sin6_port;
    return 0;
}

static void tls_offer_session(tls_stream_t* stream) {
    if (!stream->peer_port) return;
    tls_config_t* config = stream->config;
    keel_os_mutex_lock(&config->session_gate);
    SSL_SESSION* session = NULL;
    if (config->session_port == stream->peer_port) {
        session = config->session;
        config->session = NULL;
    }
    keel_os_mutex_unlock(&config->session_gate);
    /* Consume tickets once, including when two connections race to resume. */
    if (session && TLS_CALL(SSL_SESSION_is_resumable)(session)) {
        (void)TLS_CALL(SSL_set_session)(stream->ssl, session);
    }
    TLS_CALL(SSL_SESSION_free)(session);
}

static bool tls_valid_settings(const tls_settings_t* settings) {
    const char* cert_file = settings->cert_file;
    const char* key_file = settings->key_file;
    const char* ca_file = settings->ca_file;
    return (cert_file != NULL) == (key_file != NULL) &&
        (!cert_file || (cert_file[0] && key_file[0])) &&
        (settings->server ? (cert_file && (!ca_file || ca_file[0]))
                          : (settings->hostname && settings->hostname[0])) &&
        (settings->minimum_version == KEEL_TLS_VERSION_1_2 ||
         settings->minimum_version == KEEL_TLS_VERSION_1_3);
}

static void tls_set_session_cache_mode(SSL_CTX* ctx, int mode) {
#if defined(KEEL_TLS_STATIC_AWS_LC)
    SSL_CTX_set_session_cache_mode(ctx, mode);
#else
    TLS_CALL(SSL_CTX_ctrl)(ctx, SSL_CTRL_SET_SESS_CACHE_MODE, mode, NULL);
#endif
}

static int64_t tls_config_create(const tls_settings_t* settings, const char* alpn,
                                 int64_t alpn_length) {
    const char* cert_file = settings->cert_file;
    const char* key_file = settings->key_file;
    const char* ca_file = settings->ca_file;
    const bool server = settings->server;
    if (alpn_length < 0 || alpn_length > UINT16_MAX || (alpn_length && !alpn)) {
        return KEEL_TLS_BAD_CONFIG;
    }
    for (int64_t offset = 0; offset < alpn_length;) {
        unsigned char length = (unsigned char)alpn[offset++];
        if (!length || length > alpn_length - offset) return KEEL_TLS_BAD_CONFIG;
        offset += length;
    }

    const char* strings[] = { settings->hostname, ca_file, cert_file, key_file,
                              settings->default_ca_file, settings->default_ca_dirs };
    size_t sizes[sizeof(strings) / sizeof(*strings)];
    size_t total = sizeof(tls_config_t) + (size_t)alpn_length;
    for (size_t i = 0; i < sizeof(strings) / sizeof(*strings); ++i) {
        sizes[i] = strings[i] ? strlen(strings[i]) + 1 : 0;
        if (sizes[i] > SIZE_MAX - total) return KEEL_TLS_IO_FAILED;
        total += sizes[i];
    }
    tls_config_t* config = calloc(1, total);
    if (!config) return KEEL_TLS_IO_FAILED;
    if (!keel_os_mutex_init(&config->session_gate)) {
        free(config);
        return KEEL_TLS_IO_FAILED;
    }
    atomic_init(&config->refs, 1);
    config->settings = *settings;
    config->verify_peer = !server || ca_file != NULL;
    config->alpn_length = (unsigned int)alpn_length;
    if (alpn_length) memcpy(config->alpn, alpn, (size_t)alpn_length);
    char* storage = (char*)config->alpn + alpn_length;
    const char** destinations[] = { &config->settings.hostname, &config->settings.ca_file,
                                    &config->settings.cert_file, &config->settings.key_file,
                                    &config->settings.default_ca_file, &config->settings.default_ca_dirs };
    for (size_t i = 0; i < sizeof(strings) / sizeof(*strings); ++i) {
        if (!sizes[i]) continue;
        memcpy(storage, strings[i], sizes[i]);
        *destinations[i] = storage;
        storage += sizes[i];
    }

#if defined(_WIN32)
    if (tls_provider == TLS_PROVIDER_SCHANNEL) {
        if (server || cert_file || key_file) {
            keel_os_mutex_destroy(&config->session_gate);
            free(config);
            return KEEL_TLS_BAD_CONFIG;
        }
        int32_t error = 0;
        config->schannel_ctx = keel_tls_schannel_client_ctx_create_files(
            config->settings.ca_file, NULL, NULL,
            config->settings.minimum_version,
            alpn_length ? config->alpn : NULL, (size_t)alpn_length,
            1, &error);
        if (!config->schannel_ctx) {
            const keel_tls_status_t status = tls_schannel_status(error);
            keel_os_mutex_destroy(&config->session_gate);
            free(config);
            return status;
        }
        config->schannel = true;
        return (int64_t)(intptr_t)config;
    }
#endif
    TLS_CALL(ERR_clear_error)();
    SSL_CTX* ctx = TLS_CALL(SSL_CTX_new)(server ? TLS_CALL(TLS_server_method)() : TLS_CALL(TLS_client_method)());
    config->ctx = ctx;
    if (!ctx) goto fail;
#if defined(KEEL_TLS_STATIC_AWS_LC)
    if (SSL_CTX_set_min_proto_version(ctx, (uint16_t)settings->minimum_version) != 1) goto fail;
    SSL_CTX_set_mode(ctx, SSL_MODE_ENABLE_PARTIAL_WRITE | SSL_MODE_ACCEPT_MOVING_WRITE_BUFFER);
#else
    if (TLS_CALL(SSL_CTX_ctrl)(ctx, SSL_CTRL_SET_MIN_PROTO_VERSION, settings->minimum_version, NULL) != 1) goto fail;
    TLS_CALL(SSL_CTX_ctrl)(ctx, SSL_CTRL_MODE, SSL_MODE_ENABLE_PARTIAL_WRITE | SSL_MODE_ACCEPT_MOVING_WRITE_BUFFER, NULL);
#endif
    if (cert_file) {
        TLS_CALL(SSL_CTX_set_default_passwd_cb)(ctx, tls_no_password);
        if (TLS_CALL(SSL_CTX_use_certificate_chain_file)(ctx, cert_file) != 1 ||
            TLS_CALL(SSL_CTX_use_PrivateKey_file)(ctx, key_file, SSL_FILETYPE_PEM) != 1 ||
            TLS_CALL(SSL_CTX_check_private_key)(ctx) != 1) goto fail;
    }
    if (config->verify_peer) {
        bool loaded = server ? tls_trust_client_certificates(ctx, ca_file) : tls_trust(ctx, settings);
        if (!loaded) goto fail;
        TLS_CALL(SSL_CTX_set_verify)(ctx, SSL_VERIFY_PEER | (server ? SSL_VERIFY_FAIL_IF_NO_PEER_CERT : 0), NULL);
    }
    if (server) {
        static const unsigned char session_id_context[] = "keel-tls";
        if (!TLS_CALL(SSL_CTX_set_session_id_context)(ctx, session_id_context, sizeof(session_id_context) - 1)) {
            goto fail;
        }
        tls_set_session_cache_mode(ctx, SSL_SESS_CACHE_SERVER);
        if (alpn_length) TLS_CALL(SSL_CTX_set_alpn_select_cb)(ctx, tls_select_alpn, config);
    } else {
        tls_set_session_cache_mode(ctx, SSL_SESS_CACHE_CLIENT | SSL_SESS_CACHE_NO_INTERNAL_STORE);
        TLS_CALL(SSL_CTX_sess_set_new_cb)(ctx, tls_save_session);
        if (alpn_length && TLS_CALL(SSL_CTX_set_alpn_protos)(ctx, config->alpn, config->alpn_length) != 0) {
            goto fail;
        }
    }
    TLS_CALL(ERR_clear_error)();
    return (int64_t)(intptr_t)config;
fail:
    tls_config_release(config);
    TLS_CALL(ERR_clear_error)();
    return KEEL_TLS_BAD_CONFIG;
}

static int64_t tls_prepare_config(tls_settings_t settings, int64_t alpn) {
    keel_tls_status_t status = keel_tls_backend_status();
    if (status != KEEL_TLS_OK) return status;
    if (!tls_valid_settings(&settings)) return KEEL_TLS_BAD_CONFIG;
#if defined(_WIN32)
    if (tls_provider != TLS_PROVIDER_SCHANNEL) tls_default_trust_paths(&settings);
#else
    tls_default_trust_paths(&settings);
#endif
    return tls_config_create(&settings, alpn ? keel_bytes_data(alpn) : NULL, alpn ? keel_bytes_len(alpn) : 0);
}

int64_t keel_tls_client_config_create(const char* hostname, const char* ca_file,
                                      const char* cert_file, const char* key_file,
                                      int32_t minimum_version, int64_t alpn) {
    return tls_prepare_config((tls_settings_t){
        .hostname = hostname, .ca_file = ca_file && ca_file[0] ? ca_file : NULL,
        .cert_file = cert_file && cert_file[0] ? cert_file : NULL,
        .key_file = key_file && key_file[0] ? key_file : NULL, .minimum_version = minimum_version,
    }, alpn);
}

int64_t keel_tls_server_config_create(const char* cert_file, const char* key_file,
                                      const char* client_ca_file, int32_t minimum_version,
                                      int64_t alpn) {
    return tls_prepare_config((tls_settings_t){
        .ca_file = client_ca_file && client_ca_file[0] ? client_ca_file : NULL,
        .cert_file = cert_file, .key_file = key_file, .minimum_version = minimum_version, .server = true,
    }, alpn);
}

void keel_tls_config_retain(int64_t handle) {
    if (handle > 0) tls_config_retain((tls_config_t*)(intptr_t)handle);
}

void keel_tls_config_release(int64_t handle) {
    if (handle > 0) tls_config_release((tls_config_t*)(intptr_t)handle);
}

static int64_t tls_handshake(int64_t fd, tls_config_t* config, uint64_t deadline, bool server) {
    if (fd < 0 || !config || config->settings.server != server) return KEEL_TLS_BAD_CONFIG;
#if defined(_WIN32)
    if (config->schannel) {
        if (server) return KEEL_TLS_BAD_CONFIG;
        return tls_schannel_handshake(fd, config, deadline);
    }
#endif
    keel_tls_status_t status = tls_ready(deadline);
    if (status != KEEL_TLS_OK) return status;
    keel_socket_t socket = (keel_socket_t)fd;
    if (!keel_default_reactor() || !socket_nonblocking(socket) || !socket_disable_sigpipe(socket)) {
        return KEEL_TLS_IO_FAILED;
    }

    tls_stream_t* stream = calloc(1, sizeof(*stream));
    if (!stream) return KEEL_TLS_IO_FAILED;
    stream->fd = fd;
    stream->config = tls_config_retain(config);
    const bool verify_peer = config->verify_peer;
    status = KEEL_TLS_BAD_CONFIG;
    TLS_CALL(ERR_clear_error)();
    stream->ssl = TLS_CALL(SSL_new)(config->ctx);
    if (!stream->ssl ||
        (!server && !tls_verify_hostname(stream->ssl, config->settings.hostname))) goto fail;
    BIO* bio = TLS_CALL(BIO_new)(socket_method);
    if (!bio) goto fail;
    TLS_CALL(BIO_set_data)(bio, stream);
    TLS_CALL(BIO_set_init)(bio, 1);
    TLS_CALL(SSL_set_bio)(stream->ssl, bio, bio);
    if (!server) {
        stream->peer_port = tls_peer_port(fd);
        tls_offer_session(stream);
    }

    for (;;) {
        status = tls_ready(deadline);
        if (status != KEEL_TLS_OK) break;
        TLS_CALL(ERR_clear_error)();
        int result = server ? TLS_CALL(SSL_accept)(stream->ssl) : TLS_CALL(SSL_connect)(stream->ssl);
        if (result == 1) {
            if (verify_peer && (!TLS_CALL(SSL_get0_peer_certificate)(stream->ssl) ||
                                TLS_CALL(SSL_get_verify_result)(stream->ssl) != X509_V_OK)) {
                status = KEEL_TLS_VERIFICATION_FAILED;
                break;
            }
            stream->peer_verified = verify_peer;
            return (int64_t)(intptr_t)stream;
        }
        int error = TLS_CALL(SSL_get_error)(stream->ssl, result);
        if (error != SSL_ERROR_WANT_READ && error != SSL_ERROR_WANT_WRITE) {
            status = verify_peer && tls_peer_verification_failed(stream->ssl, server)
                ? KEEL_TLS_VERIFICATION_FAILED : KEEL_TLS_HANDSHAKE_FAILED;
            break;
        }
        status = tls_wait(stream, error, deadline);
        if (status != KEEL_TLS_OK) break;
    }
fail:
    {
        const char* debug = getenv("KEEL_OBS_DEBUG");
        if (debug && strcmp(debug, "1") == 0) {
            const unsigned long openssl_error = TLS_CALL(ERR_peek_last_error)();
            const long verification = stream->ssl ? TLS_CALL(SSL_get_verify_result)(stream->ssl) : X509_V_OK;
            fprintf(stderr, "[obs] TLS %s failed: status=%d verify=%ld openssl=0x%lx\n",
                    server ? "accept" : "connect", (int)status, verification, openssl_error);
        }
    }
    if (stream->ssl) TLS_CALL(SSL_free)(stream->ssl);
    tls_config_release(stream->config);
    free(stream);
    TLS_CALL(ERR_clear_error)();
    return status;
}

int64_t keel_tls_connect_config(int64_t fd, int64_t config, uint64_t deadline) {
    if (config <= 0) return KEEL_TLS_BAD_CONFIG;
    return tls_handshake(fd, (tls_config_t*)(intptr_t)config, deadline, false);
}

int64_t keel_tls_accept_config(int64_t fd, int64_t config, uint64_t deadline) {
    if (config <= 0) return KEEL_TLS_BAD_CONFIG;
    return tls_handshake(fd, (tls_config_t*)(intptr_t)config, deadline, true);
}

int32_t keel_tls_session_reused(int64_t handle) {
    if (handle <= 0) return KEEL_TLS_BAD_CONFIG;
    const tls_stream_t* stream = (const tls_stream_t*)(intptr_t)handle;
#if defined(_WIN32)
    if (stream->schannel) return 0;
#endif
    return TLS_CALL(SSL_session_reused)(stream->ssl);
}

int64_t keel_tls_selected_alpn(int64_t handle, char* output, int64_t capacity) {
    if (handle <= 0 || capacity < 0 || (!output && capacity)) return KEEL_TLS_BAD_CONFIG;
    const tls_stream_t* stream = (const tls_stream_t*)(intptr_t)handle;
#if defined(_WIN32)
    if (stream->schannel) {
        const int64_t result = keel_tls_schannel_selected_alpn(
            stream->schannel_session, (uint8_t*)output, (size_t)capacity);
        return result < 0 ? KEEL_TLS_BAD_CONFIG : result;
    }
#endif
    const unsigned char* protocol;
    unsigned int length;
    TLS_CALL(SSL_get0_alpn_selected)(stream->ssl, &protocol, &length);
    if (output && capacity < length) return KEEL_TLS_BAD_CONFIG;
    if (output && length) memcpy(output, protocol, length);
    return length;
}

static void tls_cache_clear(void) {
    tls_config_t* configs[TLS_CACHE_CAPACITY];
    X509_STORE* trust_store = NULL;
    char* trust_file = NULL;
    char* trust_dirs = NULL;
    keel_os_mutex_lock(&tls_cache_gate);
    tls_cache_closed = true;
    for (size_t i = 0; i < TLS_CACHE_CAPACITY; ++i) {
        configs[i] = tls_cache[i].config;
        tls_cache[i].config = NULL;
    }
    trust_store = tls_trust_cache.store;
    trust_file = tls_trust_cache.default_ca_file;
    trust_dirs = tls_trust_cache.default_ca_dirs;
    tls_trust_cache.store = NULL;
    tls_trust_cache.default_ca_file = NULL;
    tls_trust_cache.default_ca_dirs = NULL;
    keel_os_mutex_unlock(&tls_cache_gate);
    for (size_t i = 0; i < TLS_CACHE_CAPACITY; ++i) tls_config_release(configs[i]);
    if (trust_store) TLS_CALL(X509_STORE_free)(trust_store);
    free(trust_file);
    free(trust_dirs);
}

static bool tls_same_text(const char* left, const char* right) {
    return left == right || (left && right && strcmp(left, right) == 0);
}

static bool tls_same_settings(const tls_settings_t* left, const tls_settings_t* right) {
    return left->server == right->server && left->minimum_version == right->minimum_version &&
        left->explicit_default_trust == right->explicit_default_trust &&
        tls_same_text(left->hostname, right->hostname) && tls_same_text(left->ca_file, right->ca_file) &&
        tls_same_text(left->cert_file, right->cert_file) && tls_same_text(left->key_file, right->key_file) &&
        tls_same_text(left->default_ca_file, right->default_ca_file) &&
        tls_same_text(left->default_ca_dirs, right->default_ca_dirs);
}

static bool tls_path_cacheable(const char* path, size_t length) {
    if (!length) return true;
#if defined(_WIN32)
    /* Drive-relative and root-relative paths depend on the working directory. */
    return length >= 3 && strchr("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz", path[0]) &&
           path[1] == ':' && (path[2] == '/' || path[2] == '\\');
#else
    return path[0] == '/';
#endif
}

static bool tls_settings_cacheable(const tls_settings_t* settings) {
    const char* files[] = { settings->cert_file, settings->key_file, settings->ca_file,
                            settings->default_ca_file };
    for (size_t i = 0; i < sizeof(files) / sizeof(files[0]); ++i) {
        if (files[i] && !tls_path_cacheable(files[i], strlen(files[i]))) return false;
    }
    const char* dir = settings->default_ca_dirs;
    while (dir && *dir) {
        const char* end = strchr(dir, TLS_CA_DIR_SEPARATOR);
        if (!tls_path_cacheable(dir, end ? (size_t)(end - dir) : strlen(dir))) return false;
        dir = end ? end + 1 : NULL;
    }
    return true;
}

/* A cache reference is separate from the caller and stream references.
 * Expired credentials are rebuilt on demand. Construction can race without
 * holding the cache gate across filesystem access or OpenSSL calls. */
static tls_config_t* tls_cache_get(const tls_settings_t* settings, tls_config_t* candidate) {
    tls_config_t* chosen = NULL;
    tls_config_t* evicted = NULL;
    const uint64_t now = keel_monotonic_now_ns();
    keel_os_mutex_lock(&tls_cache_gate);
    if (!tls_cache_closed) {
        size_t oldest = 0;
        for (size_t i = 0; i < TLS_CACHE_CAPACITY; ++i) {
            if (tls_cache[i].expires < tls_cache[oldest].expires) oldest = i;
            if (tls_cache[i].config && tls_cache[i].expires > now &&
                tls_same_settings(settings, &tls_cache[i].config->settings)) {
                chosen = tls_config_retain(tls_cache[i].config);
                break;
            }
        }
        if (!chosen && candidate) {
            evicted = tls_cache[oldest].config;
            tls_cache[oldest].config = tls_config_retain(candidate);
            tls_cache[oldest].expires = now + tls_cache_ttl_ns;
        }
    }
    keel_os_mutex_unlock(&tls_cache_gate);
    tls_config_release(evicted);
    return chosen;
}

static int64_t tls_legacy_handshake(int64_t fd, tls_settings_t settings, uint64_t deadline) {
    keel_tls_status_t status = keel_tls_backend_status();
    if (status != KEEL_TLS_OK) return status;
    if (fd < 0 || !tls_valid_settings(&settings)) return KEEL_TLS_BAD_CONFIG;
    status = tls_ready(deadline);
    if (status != KEEL_TLS_OK) return status;
#if defined(_WIN32)
    if (tls_provider != TLS_PROVIDER_SCHANNEL) tls_default_trust_paths(&settings);
#else
    tls_default_trust_paths(&settings);
#endif
    const bool cacheable = tls_cache_available && tls_settings_cacheable(&settings);
    tls_config_t* config = cacheable ? tls_cache_get(&settings, NULL) : NULL;
    if (!config) {
        int64_t built = tls_config_create(&settings, NULL, 0);
        if (built < 0) return built;
        config = (tls_config_t*)(intptr_t)built;
        tls_config_t* existing = cacheable ? tls_cache_get(&settings, config) : NULL;
        if (existing) {
            tls_config_release(config);
            config = existing;
        }
    }
    int64_t result = tls_handshake(fd, config, deadline, settings.server);
    tls_config_release(config);
    return result;
}

int64_t keel_tls_connect_fd(int64_t fd, const char* hostname, const char* ca_file, uint64_t deadline_ns) {
    return keel_tls_connect_fd_ex(fd, hostname, ca_file, NULL, NULL, KEEL_TLS_VERSION_1_2, deadline_ns);
}

int64_t keel_tls_accept_fd(int64_t fd, const char* cert_file, const char* key_file, uint64_t deadline_ns) {
    return keel_tls_accept_fd_ex(fd, cert_file, key_file, NULL, KEEL_TLS_VERSION_1_2, deadline_ns);
}

int64_t keel_tls_connect_fd_ex(int64_t fd, const char* hostname, const char* ca_file,
                               const char* cert_file, const char* key_file,
                               int32_t minimum_version, uint64_t deadline_ns) {
    return tls_legacy_handshake(fd, (tls_settings_t){
        .hostname = hostname, .ca_file = ca_file && ca_file[0] ? ca_file : NULL,
        .cert_file = cert_file, .key_file = key_file, .minimum_version = minimum_version,
    }, deadline_ns);
}

int64_t keel_tls_accept_fd_ex(int64_t fd, const char* cert_file, const char* key_file,
                              const char* client_ca_file, int32_t minimum_version,
                              uint64_t deadline_ns) {
    return tls_legacy_handshake(fd, (tls_settings_t){
        .ca_file = client_ca_file, .cert_file = cert_file, .key_file = key_file,
        .minimum_version = minimum_version, .server = true,
    }, deadline_ns);
}

int64_t keel_tls_peer_cn(int64_t handle, char* output, int64_t capacity) {
    if (handle <= 0 || (output ? capacity <= 0 : capacity != 0) || (uint64_t)capacity > SIZE_MAX) {
        return KEEL_TLS_BAD_CONFIG;
    }
    const tls_stream_t* stream = (const tls_stream_t*)(intptr_t)handle;
#if defined(_WIN32)
    if (stream->schannel) {
        const int64_t result = keel_tls_schannel_peer_cn(
            stream->schannel_session, output, capacity);
        if (stream->failed || result == KEEL_TLS_SANSIO_ERR_VERIFY) {
            return KEEL_TLS_VERIFICATION_FAILED;
        }
        if (result == KEEL_TLS_SANSIO_ERR_OOM) return KEEL_TLS_IO_FAILED;
        if (result < 0) return KEEL_TLS_BAD_CONFIG;
        return result;
    }
#endif
    if (stream->failed || !stream->peer_verified || TLS_CALL(SSL_get_verify_result)(stream->ssl) != X509_V_OK) {
        return KEEL_TLS_VERIFICATION_FAILED;
    }
    const X509* cert = TLS_CALL(SSL_get0_peer_certificate)(stream->ssl);
    if (!cert) return KEEL_TLS_VERIFICATION_FAILED;
    const tls_x509_name_t* subject = TLS_CALL(X509_get_subject_name)(cert);
    if (!subject) return 0;
    int index = TLS_CALL(X509_NAME_get_index_by_NID)(subject, NID_commonName, -1);
    if (index < 0 || TLS_CALL(X509_NAME_get_index_by_NID)(subject, NID_commonName, index) >= 0) return 0;
    const X509_NAME_ENTRY* entry = TLS_CALL(X509_NAME_get_entry)(subject, index);
    const ASN1_STRING* value = entry ? TLS_CALL(X509_NAME_ENTRY_get_data)(entry) : NULL;
    if (!value) return 0;

    unsigned char* utf8 = NULL;
    int length = TLS_CALL(ASN1_STRING_to_UTF8)(&utf8, value);
    int64_t result = 0;
    if (length > 0 && utf8 && !memchr(utf8, '\0', (size_t)length)) {
        result = length;
        if (output && capacity <= length) result = KEEL_TLS_BAD_CONFIG;
        else if (output) {
            memcpy(output, utf8, (size_t)length);
            output[length] = '\0';
        }
    }
    TLS_CALL(CRYPTO_free)(utf8, NULL, 0);
    return result;
}

static int64_t tls_transfer(int64_t handle, char* output, const char* input, int64_t length,
                             uint64_t deadline, bool wait) {
    if (handle <= 0 || length < 0 || (uint64_t)length > SIZE_MAX || (!input && !output && length)) {
        return KEEL_TLS_IO_FAILED;
    }
    tls_stream_t* stream = (tls_stream_t*)(intptr_t)handle;
    if (stream->failed) return KEEL_TLS_IO_FAILED;
    if (!length) return 0;
#if defined(_WIN32)
    if (stream->schannel) {
        return tls_schannel_transfer(stream, output, input, (size_t)length, deadline, wait);
    }
#endif
    tls_transfer_debug_t debug = {0};
    stream->transfer_debug = &debug;
    size_t transfer_length = (size_t)length;
#if defined(KEEL_TLS_STATIC_AWS_LC)
    /* AWS-LC 5.16 forwards the _ex calls to int-sized read and write. */
    if (transfer_length > INT_MAX) transfer_length = INT_MAX;
#endif
    /* A write retries with the same arguments and may consume just one record. */
    keel_tls_status_t status;
    for (;;) {
        status = tls_ready(deadline);
        if (status != KEEL_TLS_OK) break;
        TLS_CALL(ERR_clear_error)();
        size_t count = 0;
        int result = input ? TLS_CALL(SSL_write_ex)(stream->ssl, input, transfer_length, &count)
                           : TLS_CALL(SSL_read_ex)(stream->ssl, output, transfer_length, &count);
        if (result == 1) {
            stream->transfer_debug = NULL;
            return (int64_t)count;
        }
        int error = TLS_CALL(SSL_get_error)(stream->ssl, result);
        debug.last_ssl_error = error;
        if (!input && error == SSL_ERROR_ZERO_RETURN) {
            stream->transfer_debug = NULL;
            return 0;
        }
        if (!wait && error == SSL_ERROR_WANT_READ) {
            stream->transfer_debug = NULL;
            return KEEL_TLS_WANT_READ;
        }
        if (!wait && error == SSL_ERROR_WANT_WRITE) {
            stream->transfer_debug = NULL;
            return KEEL_TLS_WANT_WRITE;
        }
        debug.wait_iterations++;
        status = tls_wait(stream, error, deadline);
        if (status != KEEL_TLS_OK) break;
    }
    stream->failed = true;
    stream->transfer_debug = NULL;
    if (status == KEEL_TLS_TIMED_OUT && getenv("KOVA_TLS_DEBUG_TIMEOUT") != NULL) {
        fprintf(stderr,
                "TLS timeout (input != NULL=%s length=%lld last_ssl_error=%d "
                "wait_iterations=%zu bio_eagain_count=%zu bio_partial_count=%zu)\n",
                input != NULL ? "true" : "false", (long long)length, debug.last_ssl_error,
                debug.wait_iterations, debug.bio_eagain_count, debug.bio_partial_count);
    }
    return status;
}

int64_t keel_tls_write(int64_t handle, const char* data, int64_t length, uint64_t deadline) {
    return tls_transfer(handle, NULL, data, length, deadline, true);
}

int64_t keel_tls_write_step(int64_t handle, const char* data, int64_t length, uint64_t deadline) {
    return tls_transfer(handle, NULL, data, length, deadline, false);
}

int64_t keel_tls_read(int64_t handle, char* data, int64_t length, uint64_t deadline) {
    return tls_transfer(handle, data, NULL, length, deadline, true);
}

int64_t keel_tls_read_step(int64_t handle, char* data, int64_t length, uint64_t deadline) {
    return tls_transfer(handle, data, NULL, length, deadline, false);
}

int64_t keel_tls_send_str(int64_t handle, const char* text, uint64_t deadline) {
    if (!text) return KEEL_TLS_IO_FAILED;
    size_t length = strlen(text);
    return length > INT64_MAX ? KEEL_TLS_IO_FAILED : keel_tls_write(handle, text, (int64_t)length, deadline);
}

int64_t keel_tls_send_buffer(int64_t handle, int64_t buffer, uint64_t deadline) {
    if (!buffer) return KEEL_TLS_IO_FAILED;
    return keel_tls_write(handle, keel_bytes_data(buffer), keel_bytes_len(buffer), deadline);
}

int64_t keel_tls_recv_buffer(int64_t handle, int64_t buffer, uint64_t deadline) {
    if (!buffer) return KEEL_TLS_IO_FAILED;
    int64_t count = keel_tls_read(handle, keel_bytes_data(buffer), keel_bytes_capacity(buffer), deadline);
    if (count >= 0) keel_bytes_commit(buffer, count);
    return count;
}

static int32_t tls_close(int64_t handle, uint64_t deadline, bool wait_for_peer) {
    if (handle <= 0) return KEEL_TLS_IO_FAILED;
    tls_stream_t* stream = (tls_stream_t*)(intptr_t)handle;
#if defined(_WIN32)
    if (stream->schannel) {
        return tls_schannel_close(stream, deadline, wait_for_peer);
    }
#endif
    keel_tls_status_t status = KEEL_TLS_OK;
    while (!stream->failed) {
        status = tls_ready(deadline);
        if (status != KEEL_TLS_OK) break;
        TLS_CALL(ERR_clear_error)();
        int result = TLS_CALL(SSL_shutdown)(stream->ssl);
        if (result == 1 || (result == 0 && !wait_for_peer)) break;
        if (result == 0) continue; /* close_notify sent. Drive the receive phase. */
        status = tls_wait(stream, TLS_CALL(SSL_get_error)(stream->ssl, result), deadline);
        if (status != KEEL_TLS_OK) break;
    }
    TLS_CALL(SSL_free)(stream->ssl);
    tls_config_release(stream->config);
    keel_tcp_close(stream->fd);
    free(stream);
    TLS_CALL(ERR_clear_error)();
    return status;
}

int32_t keel_tls_close(int64_t handle, uint64_t deadline) {
    return tls_close(handle, deadline, false);
}

int32_t keel_tls_close_graceful(int64_t handle, uint64_t deadline) {
    return tls_close(handle, deadline, true);
}
