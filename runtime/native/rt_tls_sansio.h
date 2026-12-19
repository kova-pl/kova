#pragma once

/* Frozen backend-agnostic Sans-IO TLS C ABI contract (Route C / M27-A).
 *
 * Design invariants:
 * - Exposes ONLY opaque handles (`keel_tls_sansio_ctx_t*`, `keel_tls_sansio_session_t*`)
 *   and pure byte-buffer operations. Zero OpenSSL, AWS-LC, rustls, socket, or fd types.
 * - Phase 1 is backed by pure-C OpenSSL 3 / AWS-LC via `BIO_s_mem()`; Phase 2 can swap
 *   in `rustls-ffi` behind this exact ABI with zero Kova or caller changes.
 * - Zero static constructors or core startup references so unused TLS code strips cleanly.
 */

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct keel_tls_sansio_ctx keel_tls_sansio_ctx_t;
typedef struct keel_tls_sansio_session keel_tls_sansio_session_t;

typedef enum {
    KEEL_TLS_SANSIO_COMPLETE = 0,
    KEEL_TLS_SANSIO_OK = 0,
    KEEL_TLS_SANSIO_WANT_READ = 1,
    KEEL_TLS_SANSIO_WANT_WRITE = 2,
    KEEL_TLS_SANSIO_EOF = 3,

    KEEL_TLS_SANSIO_ERR_UNAVAILABLE = -1,
    KEEL_TLS_SANSIO_ERR_INVALID_ARG = -2,
    KEEL_TLS_SANSIO_ERR_CONFIG = -3,
    KEEL_TLS_SANSIO_ERR_VERIFY = -4,
    KEEL_TLS_SANSIO_ERR_HANDSHAKE = -5,
    KEEL_TLS_SANSIO_ERR_PROTOCOL = -6,
    KEEL_TLS_SANSIO_ERR_OOM = -7,
    KEEL_TLS_SANSIO_ERR_STATE = -8,
} keel_tls_sansio_status_t;

typedef enum {
    KEEL_TLS_SANSIO_VER_UNKNOWN = 0,
    KEEL_TLS_SANSIO_VER_1_2 = 0x0303,
    KEEL_TLS_SANSIO_VER_1_3 = 0x0304,
} keel_tls_sansio_version_t;

/* Backend identity: returns static NUL-terminated string
 * "aws-lc", "openssl3", "rustls", or "none". */
const char* keel_tls_sansio_backend_name(void);

/* Returns 1 if a TLS Sans-IO backend is available, 0 otherwise. */
int32_t keel_tls_sansio_backend_available(void);

/* Create an immutable, ref-counted client TLS context from in-memory PEM buffers.
 * - ca_pem / ca_pem_len: optional PEM trust bundle (NULL/0 loads system trust roots when verify_peer != 0).
 * - client_cert_pem / client_key_pem: optional mTLS client certificate chain + private key in PEM.
 * - min_version: 0 (defaults to TLS 1.2), KEEL_TLS_SANSIO_VER_1_2, or KEEL_TLS_SANSIO_VER_1_3.
 * - alpn_wire / alpn_wire_len: optional wire-format ALPN list ([len][proto]...).
 * - verify_peer: nonzero verifies server cert chain + SNI/IP hostname (recommended default).
 * Returns NULL on error and writes a negative keel_tls_sansio_status_t to *out_err if non-NULL. */
keel_tls_sansio_ctx_t* keel_tls_sansio_client_ctx_create_pem(
    const uint8_t* ca_pem, size_t ca_pem_len,
    const uint8_t* client_cert_pem, size_t client_cert_pem_len,
    const uint8_t* client_key_pem, size_t client_key_pem_len,
    int32_t min_version,
    const uint8_t* alpn_wire, size_t alpn_wire_len,
    int32_t verify_peer,
    int32_t* out_err);

/* Create a client TLS context from filesystem PEM paths (NULL or "" omits an optional file). */
keel_tls_sansio_ctx_t* keel_tls_sansio_client_ctx_create_files(
    const char* ca_file,
    const char* client_cert_file,
    const char* client_key_file,
    int32_t min_version,
    const uint8_t* alpn_wire, size_t alpn_wire_len,
    int32_t verify_peer,
    int32_t* out_err);

/* Create an immutable, ref-counted server TLS context from in-memory PEM buffers.
 * - cert_chain_pem / cert_chain_pem_len: required leaf-first PEM certificate chain.
 * - key_pem / key_pem_len: required unencrypted PEM private key matching the leaf cert.
 * - client_ca_pem / client_ca_pem_len: optional client CA bundle (required when verify_peer != 0).
 * - min_version: 0 (defaults to TLS 1.2), KEEL_TLS_SANSIO_VER_1_2, or KEEL_TLS_SANSIO_VER_1_3.
 * - alpn_wire / alpn_wire_len: optional server-preferred wire-format ALPN list.
 * - verify_peer: nonzero requires and verifies client certificates (mTLS). */
keel_tls_sansio_ctx_t* keel_tls_sansio_server_ctx_create_pem(
    const uint8_t* cert_chain_pem, size_t cert_chain_pem_len,
    const uint8_t* key_pem, size_t key_pem_len,
    const uint8_t* client_ca_pem, size_t client_ca_pem_len,
    int32_t min_version,
    const uint8_t* alpn_wire, size_t alpn_wire_len,
    int32_t verify_peer,
    int32_t* out_err);

/* Create a server TLS context from filesystem PEM paths. */
keel_tls_sansio_ctx_t* keel_tls_sansio_server_ctx_create_files(
    const char* cert_file,
    const char* key_file,
    const char* client_ca_file,
    int32_t min_version,
    const uint8_t* alpn_wire, size_t alpn_wire_len,
    int32_t verify_peer,
    int32_t* out_err);

/* Reference count management for contexts (safe to drop ctx before sessions). */
void keel_tls_sansio_ctx_retain(keel_tls_sansio_ctx_t* ctx);
void keel_tls_sansio_ctx_destroy(keel_tls_sansio_ctx_t* ctx);

/* Create a Sans-IO TLS session bound to `ctx` (retains `ctx`).
 * For client sessions, `sni_hostname` sets SNI and hostname/IP verification when verify_peer != 0.
 * Client `sni_len` is bounded to 255 bytes (RFC 6066 SNI HostName / RFC 1035 DNS
 * presentation limit, covering IPv4/IPv6 text literals) and must not contain NUL bytes.
 * For server sessions, `sni_hostname` is ignored (pass NULL, 0). */
keel_tls_sansio_session_t* keel_tls_sansio_session_create(
    keel_tls_sansio_ctx_t* ctx,
    const char* sni_hostname, size_t sni_len,
    int32_t* out_err);

/* Destroy a session and release its reference to `ctx`. Safe to pass NULL. */
void keel_tls_sansio_session_destroy(keel_tls_sansio_session_t* session);

/* Feed incoming encrypted peer bytes into the session's receive buffer.
 * Returns bytes accepted (>= 0), or negative keel_tls_sansio_status_t on error. */
int64_t keel_tls_sansio_feed_ciphertext(
    keel_tls_sansio_session_t* session,
    const uint8_t* data, size_t len);

/* Drain outgoing encrypted bytes produced by the session for transmission to the peer.
 * Pass out == NULL and cap == 0 to query pending byte count without consuming.
 * Returns bytes drained (or pending count) >= 0, or negative status on error. */
int64_t keel_tls_sansio_drain_ciphertext(
    keel_tls_sansio_session_t* session,
    uint8_t* out, size_t cap);

/* Advance the TLS handshake state machine.
 * Handshake completion is published exclusively when this function returns
 * KEEL_TLS_SANSIO_COMPLETE (0) after all configured peer verification checks succeed.
 * Callers must drive step_handshake() (pumping ciphertext via drain/feed) to
 * KEEL_TLS_SANSIO_COMPLETE before non-empty read_plaintext(), write_plaintext(),
 * or shutdown() calls.
 * Returns:
 *   KEEL_TLS_SANSIO_COMPLETE (0)   - handshake complete
 *   KEEL_TLS_SANSIO_WANT_READ (1)  - drain pending ciphertext (if any), then feed more peer ciphertext
 *   KEEL_TLS_SANSIO_WANT_WRITE (2) - drain pending ciphertext
 *   < 0                            - fatal handshake or verification error */
int32_t keel_tls_sansio_step_handshake(keel_tls_sansio_session_t* session);

/* Decrypt and read application plaintext from fed ciphertext.
 * Non-empty reads (cap > 0) require handshake completion published by
 * keel_tls_sansio_step_handshake(); calling before completion returns
 * KEEL_TLS_SANSIO_ERR_STATE (and sets *out_status) without failing the session.
 * Zero-length reads (cap == 0) on a non-failed session return 0 with KEEL_TLS_SANSIO_OK.
 * Returns:
 *   > 0 : plaintext bytes written to `out` (*out_status = KEEL_TLS_SANSIO_OK)
 *   0   : no plaintext available; inspect *out_status:
 *           KEEL_TLS_SANSIO_OK         (cap == 0)
 *           KEEL_TLS_SANSIO_WANT_READ  (need more peer ciphertext)
 *           KEEL_TLS_SANSIO_WANT_WRITE (need to drain ciphertext)
 *           KEEL_TLS_SANSIO_EOF        (peer sent clean close_notify)
 *   < 0 : fatal or state error (*out_status set to same negative error code) */
int64_t keel_tls_sansio_read_plaintext(
    keel_tls_sansio_session_t* session,
    uint8_t* out, size_t cap,
    int32_t* out_status);

/* Encrypt application plaintext into outgoing ciphertext (retrieve via drain_ciphertext).
 * Non-empty writes (len > 0) require handshake completion published by
 * keel_tls_sansio_step_handshake(); calling before completion returns
 * KEEL_TLS_SANSIO_ERR_STATE (and sets *out_status) without failing the session.
 * Zero-length writes (len == 0) on a non-failed session return 0 with KEEL_TLS_SANSIO_OK.
 * Returns:
 *   > 0 : plaintext bytes consumed (*out_status = KEEL_TLS_SANSIO_OK)
 *   0   : zero bytes consumed; inspect *out_status (OK if len == 0, WANT_READ, or WANT_WRITE)
 *   < 0 : fatal or state error (*out_status set to same negative error code) */
int64_t keel_tls_sansio_write_plaintext(
    keel_tls_sansio_session_t* session,
    const uint8_t* data, size_t len,
    int32_t* out_status);

/* Initiate or advance clean TLS close_notify shutdown.
 * Requires handshake completion published by keel_tls_sansio_step_handshake();
 * calling before completion returns KEEL_TLS_SANSIO_ERR_STATE without failing the session.
 * Returns:
 *   KEEL_TLS_SANSIO_COMPLETE (0)   - bidirectional close_notify complete
 *   KEEL_TLS_SANSIO_WANT_READ (1)  - drain close_notify and feed peer's close_notify
 *   KEEL_TLS_SANSIO_WANT_WRITE (2) - drain pending ciphertext
 *   < 0                            - error */
int32_t keel_tls_sansio_shutdown(keel_tls_sansio_session_t* session);

/* Returns 1 if keel_tls_sansio_step_handshake() has published handshake completion,
 * 0 otherwise, or < 0 if session is NULL. */
int32_t keel_tls_sansio_is_handshake_complete(const keel_tls_sansio_session_t* session);

/* Returns KEEL_TLS_SANSIO_VER_1_2 (0x0303), KEEL_TLS_SANSIO_VER_1_3 (0x0304),
 * KEEL_TLS_SANSIO_VER_UNKNOWN (0), or < 0 on invalid arg. */
int32_t keel_tls_sansio_protocol_version(const keel_tls_sansio_session_t* session);

/* Query or copy the negotiated ALPN protocol name (without length prefix).
 * Pass out == NULL and cap == 0 to query length (returns 0 if none negotiated).
 * Otherwise copies into `out` if `cap >= len` and returns `len`, or negative error. */
int64_t keel_tls_sansio_selected_alpn(
    const keel_tls_sansio_session_t* session,
    uint8_t* out, size_t cap);

#ifdef __cplusplus
}
#endif
