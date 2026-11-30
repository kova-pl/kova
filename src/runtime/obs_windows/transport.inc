/* Included by rt_obs_stub.c: keep the standalone archive C-only and avoid a
 * dependency on the scheduler's TLS API, which cannot authenticate clients. */
#include "transport.h"
#include "platform.h"

typedef struct ssl_st obs_ssl_t;
typedef struct ssl_ctx_st obs_ctx_t;
typedef struct ssl_method_st obs_method_t;
typedef struct bio_st obs_bio_t;
typedef struct bio_method_st obs_bio_method_t;
typedef struct x509_st obs_cert_t;
typedef struct X509_name_st obs_name_t;
typedef struct X509_name_entry_st obs_name_entry_t;
typedef struct asn1_string_st obs_asn1_t;
typedef struct x509_store_ctx_st obs_store_t;

/* OpenSSL 3 ABI, matching the shared C++ mTLS transport. */
#define OBS_SSL_SYMBOLS(X) \
    X(int, OPENSSL_init_ssl, (uint64_t, const void *)) \
    X(const obs_method_t *, TLS_server_method, (void)) \
    X(obs_ctx_t *, SSL_CTX_new, (const obs_method_t *)) \
    X(void, SSL_CTX_free, (obs_ctx_t *)) \
    X(long, SSL_CTX_ctrl, (obs_ctx_t *, int, long, void *)) \
    X(void, SSL_CTX_set_verify, (obs_ctx_t *, int, int (*)(int, obs_store_t *))) \
    X(int, SSL_CTX_load_verify_file, (obs_ctx_t *, const char *)) \
    X(int, SSL_CTX_use_certificate_chain_file, (obs_ctx_t *, const char *)) \
    X(int, SSL_CTX_use_PrivateKey_file, (obs_ctx_t *, const char *, int)) \
    X(int, SSL_CTX_check_private_key, (const obs_ctx_t *)) \
    X(int, SSL_CTX_set_num_tickets, (obs_ctx_t *, size_t)) \
    X(void, SSL_CTX_set_default_passwd_cb, (obs_ctx_t *, int (*)(char *, int, int, void *))) \
    X(obs_ssl_t *, SSL_new, (obs_ctx_t *)) \
    X(void, SSL_free, (obs_ssl_t *)) \
    X(void, SSL_set_bio, (obs_ssl_t *, obs_bio_t *, obs_bio_t *)) \
    X(int, SSL_accept, (obs_ssl_t *)) \
    X(int, SSL_get_error, (const obs_ssl_t *, int)) \
    X(long, SSL_get_verify_result, (const obs_ssl_t *)) \
    X(obs_cert_t *, SSL_get1_peer_certificate, (const obs_ssl_t *)) \
    X(int, SSL_read_ex, (obs_ssl_t *, void *, size_t, size_t *)) \
    X(int, SSL_write_ex, (obs_ssl_t *, const void *, size_t, size_t *)) \
    X(int, SSL_shutdown, (obs_ssl_t *))
#define OBS_CRYPTO_SYMBOLS(X) \
    X(unsigned int, OPENSSL_version_major, (void)) \
    X(void, ERR_clear_error, (void)) \
    X(void, X509_free, (obs_cert_t *)) \
    X(obs_name_t *, X509_get_subject_name, (const obs_cert_t *)) \
    X(int, X509_NAME_get_index_by_NID, (const obs_name_t *, int, int)) \
    X(obs_name_entry_t *, X509_NAME_get_entry, (const obs_name_t *, int)) \
    X(obs_asn1_t *, X509_NAME_ENTRY_get_data, (const obs_name_entry_t *)) \
    X(int, ASN1_STRING_to_UTF8, (unsigned char **, const obs_asn1_t *)) \
    X(void, CRYPTO_free, (void *, const char *, int)) \
    X(int, BIO_get_new_index, (void)) \
    X(obs_bio_method_t *, BIO_meth_new, (int, const char *)) \
    X(void, BIO_meth_free, (obs_bio_method_t *)) \
    X(int, BIO_meth_set_read, (obs_bio_method_t *, int (*)(obs_bio_t *, char *, int))) \
    X(int, BIO_meth_set_write, (obs_bio_method_t *, int (*)(obs_bio_t *, const char *, int))) \
    X(int, BIO_meth_set_ctrl, (obs_bio_method_t *, long (*)(obs_bio_t *, int, long, void *))) \
    X(obs_bio_t *, BIO_new, (const obs_bio_method_t *)) \
    X(void, BIO_set_data, (obs_bio_t *, void *)) \
    X(void *, BIO_get_data, (obs_bio_t *)) \
    X(void, BIO_set_init, (obs_bio_t *, int)) \
    X(void, BIO_clear_flags, (obs_bio_t *, int)) \
    X(void, BIO_set_flags, (obs_bio_t *, int))
static struct {
#define OBS_FIELD(result, name, args) result (*name) args;
    OBS_SSL_SYMBOLS(OBS_FIELD)
    OBS_CRYPTO_SYMBOLS(OBS_FIELD)
#undef OBS_FIELD
    obs_bio_method_t *method;
} obs_tls;

struct obs_windows_transport {
    obs_ctx_t *context;
    obs_socket_t listener;
    uint32_t timeout_ms;
    char peer_cn[257];
};

/* Custom BIO preserves the full Winsock SOCKET width (SSL_set_fd takes int). */
struct obs_bio_state {
    obs_socket_t fd;
    uint64_t end;
};
static int obs_bio_read(obs_bio_t *bio, char *data, int size) {
    const struct obs_bio_state *state = obs_tls.BIO_get_data(bio);
    obs_tls.BIO_clear_flags(bio, 15);
    /* OpenSSL may process multiple control records before returning to us. */
    if (obs_transport_now() >= state->end) return -1;
    int result = OBS_NET(recv)(state->fd, data, size, 0);
    if (result < 0 && obs_retry()) obs_tls.BIO_set_flags(bio, 1 | 8);
    return result;
}
static int obs_bio_write(obs_bio_t *bio, const char *data, int size) {
    const struct obs_bio_state *state = obs_tls.BIO_get_data(bio);
    obs_tls.BIO_clear_flags(bio, 15);
    if (obs_transport_now() >= state->end) return -1;
#if defined(MSG_NOSIGNAL)
    const int flags = MSG_NOSIGNAL;
#else
    const int flags = 0;
#endif
    int result = OBS_NET(send)(state->fd, data, size, flags);
    if (result < 0 && obs_retry()) obs_tls.BIO_set_flags(bio, 2 | 8);
    return result;
}
static long obs_bio_control(obs_bio_t *bio, int command, long arg, void *ptr) {
    (void)bio; (void)arg; (void)ptr;
    return command == 11; /* BIO_CTRL_FLUSH */
}

static bool obs_tls_pair(const obs_path_char_t *dir, const obs_path_char_t *crypto_name,
                         const obs_path_char_t *ssl_name) {
    obs_module_t crypto = obs_load(dir, crypto_name);
    if (!crypto) return false;
    obs_module_t ssl = obs_load(dir, ssl_name);
    if (!ssl) goto fail;
#define OBS_LOAD_SSL(result, name, args) \
    if (!obs_symbol(ssl, #name, &obs_tls.name, sizeof(obs_tls.name))) goto fail;
#define OBS_LOAD_CRYPTO(result, name, args) \
    if (!obs_symbol(crypto, #name, &obs_tls.name, sizeof(obs_tls.name))) goto fail;
    OBS_SSL_SYMBOLS(OBS_LOAD_SSL)
    OBS_CRYPTO_SYMBOLS(OBS_LOAD_CRYPTO)
#undef OBS_LOAD_SSL
#undef OBS_LOAD_CRYPTO
    if (obs_tls.OPENSSL_version_major() != 3 || obs_tls.OPENSSL_init_ssl(0, NULL) != 1) goto fail;
    int index = obs_tls.BIO_get_new_index();
    if (index < 0) goto fail;
    obs_tls.method = obs_tls.BIO_meth_new(index | 0x400, "Keel Obs Windows TCP");
    if (obs_tls.method && obs_tls.BIO_meth_set_read(obs_tls.method, obs_bio_read) &&
        obs_tls.BIO_meth_set_write(obs_tls.method, obs_bio_write) &&
        obs_tls.BIO_meth_set_ctrl(obs_tls.method, obs_bio_control)) return true;
    if (obs_tls.method) obs_tls.BIO_meth_free(obs_tls.method);
fail:
    memset(&obs_tls, 0, sizeof(obs_tls));
    if (ssl) obs_unload(ssl);
    obs_unload(crypto);
    return false;
}

static void obs_tls_initialize(void) {
#if defined(_WIN32)
    /* Load Winsock dynamically so the standalone archive needs no new link edge. */
    HMODULE net = LoadLibraryExW(L"ws2_32.dll", NULL, LOAD_LIBRARY_SEARCH_SYSTEM32);
    if (!net) return;
#define OBS_LOAD_NET(result, name, args) \
    if (!obs_symbol(net, #name, &obs_net.name, sizeof(obs_net.name))) { FreeLibrary(net); return; }
    OBS_NET_SYMBOLS(OBS_LOAD_NET)
#undef OBS_LOAD_NET
    wchar_t app[MAX_PATH], system[MAX_PATH];
    const wchar_t *dirs[] = {NULL, NULL, L"C:/Program Files/OpenSSL-Win64/bin",
                                         L"C:/Program Files/OpenSSL-Win32/bin"};
    DWORD n = GetModuleFileNameW(NULL, app, MAX_PATH);
    wchar_t *end = n && n < MAX_PATH ? wcsrchr(app, L'\\') : NULL;
    if (end) { *end = 0; dirs[0] = app; }
    UINT length = GetSystemDirectoryW(system, MAX_PATH);
    if (length && length < MAX_PATH) dirs[1] = system;
#if defined(_M_ARM64) || defined(__aarch64__)
#define OBS_ARCH L"-arm64"
#elif defined(_WIN64)
#define OBS_ARCH L"-x64"
#else
#define OBS_ARCH L""
#endif
    for (size_t i = 0; i < sizeof(dirs) / sizeof(dirs[0]); ++i)
        if (dirs[i] && (obs_tls_pair(dirs[i], L"libcrypto-3" OBS_ARCH L".dll", L"libssl-3" OBS_ARCH L".dll") ||
                        obs_tls_pair(dirs[i], L"libcrypto-3.dll", L"libssl-3.dll"))) return;
#undef OBS_ARCH
#elif defined(__APPLE__)
    (void)obs_tls_pair("/opt/homebrew/opt/openssl@3/lib", "libcrypto.3.dylib", "libssl.3.dylib");
#else
    /* Test-only native execution; the production build enables this on Windows. */
    (void)obs_tls_pair("/usr/lib/x86_64-linux-gnu", "libcrypto.so.3", "libssl.so.3");
#endif
}
#if defined(_WIN32)
static BOOL CALLBACK obs_tls_once(PINIT_ONCE once, PVOID arg, PVOID *ctx) {
    (void)once; (void)arg; (void)ctx;
    obs_tls_initialize();
    return TRUE;
}
#endif

void keel_obs_windows_stop(keel_obs_stub_t *stub) {
    if (!stub || !stub->windows_transport) return;
    struct obs_windows_transport *transport = stub->windows_transport;
    if (transport->listener != OBS_INVALID_SOCKET) obs_socket_close(transport->listener);
    obs_tls.SSL_CTX_free(transport->context);
    free(transport);
    stub->windows_transport = NULL;
#if defined(_WIN32)
    OBS_NET(WSACleanup)();
#endif
}

static int obs_no_password(char *data, int size, int writing, void *arg) {
    (void)data; (void)size; (void)writing; (void)arg;
    return 0;
}

static int obs_windows_configure(keel_obs_stub_t *stub, const keel_obs_windows_tls_config_t *config) {
    if (!stub || !config || stub->windows_transport || !config->cert_file || !*config->cert_file ||
        !config->key_file || !*config->key_file || !config->ca_file || !*config->ca_file ||
        !config->peer_cn || !*config->peer_cn || strlen(config->peer_cn) > 256 ||
        !config->timeout_ms || config->timeout_ms > 60000) return -1;
#if defined(_WIN32)
    static INIT_ONCE once = INIT_ONCE_STATIC_INIT;
    if (!InitOnceExecuteOnce(&once, obs_tls_once, NULL, NULL) || !obs_tls.method) return -1;
    WSADATA data;
    if (OBS_NET(WSAStartup)(MAKEWORD(2, 2), &data) != 0) return -1;
#else
    static pthread_once_t once = PTHREAD_ONCE_INIT;
    if (pthread_once(&once, obs_tls_initialize) != 0 || !obs_tls.method) return -1;
#endif
    struct obs_windows_transport *transport = calloc(1, sizeof(*transport));
    if (!transport) {
#if defined(_WIN32)
        OBS_NET(WSACleanup)();
#endif
        return -1;
    }
    transport->listener = OBS_INVALID_SOCKET;
    stub->windows_transport = transport;
    transport->timeout_ms = config->timeout_ms;
    strcpy(transport->peer_cn, config->peer_cn);
    obs_tls.ERR_clear_error();
    transport->context = obs_tls.SSL_CTX_new(obs_tls.TLS_server_method());
    obs_ctx_t *ctx = transport->context;
    if (!ctx) goto fail;
    obs_tls.SSL_CTX_set_default_passwd_cb(ctx, obs_no_password);
    obs_tls.SSL_CTX_set_verify(ctx, 1 | 2, NULL); /* VERIFY_PEER | FAIL_IF_NO_PEER_CERT */
    obs_tls.SSL_CTX_ctrl(ctx, 44, 0, NULL); /* No session cache or resumption tickets. */
    if (obs_tls.SSL_CTX_ctrl(ctx, 123, 0x0304, NULL) != 1 || /* TLS 1.3 minimum */
        obs_tls.SSL_CTX_set_num_tickets(ctx, 0) != 1 ||
        obs_tls.SSL_CTX_load_verify_file(ctx, config->ca_file) != 1 ||
        obs_tls.SSL_CTX_use_certificate_chain_file(ctx, config->cert_file) != 1 ||
        obs_tls.SSL_CTX_use_PrivateKey_file(ctx, config->key_file, 1) != 1 ||
        obs_tls.SSL_CTX_check_private_key(ctx) != 1) goto fail;
    return 0;
fail:
    keel_obs_windows_stop(stub);
    return -1;
}

int keel_obs_windows_listen(keel_obs_stub_t *stub, const keel_obs_windows_tls_config_t *config) {
    if (obs_windows_configure(stub, config) != 0) return -1;
    struct obs_windows_transport *transport = stub->windows_transport;
    transport->listener = OBS_NET(socket)(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (transport->listener == OBS_INVALID_SOCKET || !obs_socket_prepare(transport->listener)) goto fail;
#if defined(_WIN32)
    const int exclusive = 1;
    if (OBS_NET(setsockopt)(transport->listener, SOL_SOCKET, SO_EXCLUSIVEADDRUSE,
                           (const char *)&exclusive, sizeof(exclusive)) != 0) goto fail;
#endif
    /* Network byte order without importing the Winsock htons/htonl symbols. */
    struct sockaddr_in address = {0};
    address.sin_family = AF_INET;
    const unsigned char loopback[4] = {127, 0, 0, 1};
    memcpy(&address.sin_addr, loopback, sizeof(loopback));
    unsigned char *port = (unsigned char *)&address.sin_port;
    port[0] = (unsigned char)(config->port >> 8);
    port[1] = (unsigned char)config->port;
    obs_socklen_t size = sizeof(address);
    if (OBS_NET(bind)(transport->listener, (struct sockaddr *)&address, sizeof(address)) != 0 ||
        OBS_NET(listen)(transport->listener, 16) != 0 ||
        OBS_NET(getsockname)(transport->listener, (struct sockaddr *)&address, &size) != 0) goto fail;
    return ((int)port[0] << 8) | port[1];
fail:
    keel_obs_windows_stop(stub);
    return -1;
}

static bool obs_tls_wait(obs_ssl_t *ssl, obs_socket_t fd, int result, uint64_t end) {
    int error = obs_tls.SSL_get_error(ssl, result);
    return (error == 2 || error == 3) && obs_socket_wait(fd, error == 2 ? POLLIN : POLLOUT, end);
}
static bool obs_tls_transfer(obs_ssl_t *ssl, obs_socket_t fd, void *data, size_t size,
                             bool writing, uint64_t end) {
    while (size && obs_transport_now() < end) {
        size_t count = 0;
        obs_tls.ERR_clear_error();
        int result = writing ? obs_tls.SSL_write_ex(ssl, data, size, &count) :
                               obs_tls.SSL_read_ex(ssl, data, size, &count);
        if (result == 1) {
            if (!count || count > size) return false;
            data = (unsigned char *)data + count;
            size -= count;
        } else if (!obs_tls_wait(ssl, fd, result, end)) return false;
    }
    return size == 0;
}
static bool obs_tls_peer(obs_ssl_t *ssl, const char *expected) {
    if (obs_tls.SSL_get_verify_result(ssl) != 0) return false;
    obs_cert_t *cert = obs_tls.SSL_get1_peer_certificate(ssl);
    if (!cert) return false;
    obs_name_t *subject = obs_tls.X509_get_subject_name(cert);
    int index = subject ? obs_tls.X509_NAME_get_index_by_NID(subject, 13, -1) : -1;
    bool matches = false;
    if (index >= 0 && obs_tls.X509_NAME_get_index_by_NID(subject, 13, index) < 0) {
        obs_name_entry_t *entry = obs_tls.X509_NAME_get_entry(subject, index);
        obs_asn1_t *value = entry ? obs_tls.X509_NAME_ENTRY_get_data(entry) : NULL;
        unsigned char *utf8 = NULL;
        int size = value ? obs_tls.ASN1_STRING_to_UTF8(&utf8, value) : -1;
        matches = utf8 && size > 0 && (size_t)size == strlen(expected) &&
                  memcmp(utf8, expected, (size_t)size) == 0;
        obs_tls.CRYPTO_free(utf8, NULL, 0);
    }
    obs_tls.X509_free(cert);
    return matches;
}

/* Consumes one accepted socket; shared with the native socket-pair test. */
static int obs_windows_serve_peer(keel_obs_stub_t *stub, struct obs_windows_transport *transport,
                                 obs_socket_t fd) {
    int result = -1;
    obs_ssl_t *ssl = NULL;
    uint64_t end = obs_transport_now() + transport->timeout_ms;
    struct obs_bio_state state = {fd, end};
    if (!obs_socket_prepare(fd)) goto done;
    ssl = obs_tls.SSL_new(transport->context);
    obs_bio_t *bio = ssl ? obs_tls.BIO_new(obs_tls.method) : NULL;
    if (!bio) goto done;
    obs_tls.BIO_set_data(bio, &state);
    obs_tls.BIO_set_init(bio, 1);
    obs_tls.SSL_set_bio(ssl, bio, bio);
    for (;;) {
        if (obs_transport_now() >= end) goto done;
        obs_tls.ERR_clear_error();
        int status = obs_tls.SSL_accept(ssl);
        if (status == 1) break;
        if (!obs_tls_wait(ssl, fd, status, end)) goto done;
    }
    if (!obs_tls_peer(ssl, transport->peer_cn)) goto done;
    struct { keel_obs_wire_hdr_t header; keel_obs_payload_t body; } frame;
    keel_obs_wire_hdr_t *hdr = &frame.header;
    if (!obs_tls_transfer(ssl, fd, hdr, sizeof(*hdr), false, end) ||
        hdr->magic != KEEL_OBS_WIRE_MAGIC || hdr->version != KEEL_OBS_WIRE_VERSION ||
        hdr->payload_len > sizeof(frame.body) || hdr->payload_len > KEEL_OBS_WIRE_MAX_PAYLOAD ||
        hdr->status || (hdr->flags && !(hdr->opcode == KEEL_OBS_OP_OPEN_LEASE &&
                                      hdr->flags == KEEL_OBS_WIRE_LEASE_ADMISSION)) ||
        !obs_tls_transfer(ssl, fd, &frame.body, hdr->payload_len, false, end) ||
        hdr->crc32 != keel_obs_wire_crc32(hdr, &frame.body)) goto done;
    uint32_t admission = 0;
    hdr->status = request(stub, hdr->opcode, &frame.body, &hdr->payload_len, &admission);
    hdr->flags = hdr->flags ? admission : 0;
    hdr->crc32 = keel_obs_wire_crc32(hdr, &frame.body);
    if (!obs_tls_transfer(ssl, fd, &frame, sizeof(*hdr) + hdr->payload_len, true, end)) goto done;
    /* Complete both close_notify phases within the same connection budget.
     * Closing immediately after the first phase races the peer's TLS shutdown. */
    while (obs_transport_now() < end) {
        obs_tls.ERR_clear_error();
        int status = obs_tls.SSL_shutdown(ssl);
        if (status == 1) {
            result = 0;
            break;
        }
        if (status < 0 && !obs_tls_wait(ssl, fd, status, end)) break;
    }
done:
    if (ssl) obs_tls.SSL_free(ssl);
    obs_socket_close(fd);
    return result;
}

static int obs_windows_serve(keel_obs_stub_t *stub) {
    struct obs_windows_transport *transport = stub ? stub->windows_transport : NULL;
    if (!transport) return -1;
    obs_socket_t fd = OBS_NET(accept)(transport->listener, NULL, NULL);
    return fd == OBS_INVALID_SOCKET ? -1 : obs_windows_serve_peer(stub, transport, fd);
}
