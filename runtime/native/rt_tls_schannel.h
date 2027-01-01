#pragma once

#include "rt_tls_sansio.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct keel_tls_schannel_ctx keel_tls_schannel_ctx_t;
typedef struct keel_tls_schannel_session keel_tls_schannel_session_t;

typedef enum {
    KEEL_TLS_SCHANNEL_STATE_NEW = 0,
    KEEL_TLS_SCHANNEL_STATE_HANDSHAKING,
    KEEL_TLS_SCHANNEL_STATE_OPEN,
    KEEL_TLS_SCHANNEL_STATE_CLOSING,
    KEEL_TLS_SCHANNEL_STATE_CLOSED,
    KEEL_TLS_SCHANNEL_STATE_FAILED,
} keel_tls_schannel_state_t;

typedef enum {
    KEEL_TLS_SCHANNEL_EVENT_START = 0,
    KEEL_TLS_SCHANNEL_EVENT_HANDSHAKE_COMPLETE,
    KEEL_TLS_SCHANNEL_EVENT_CLOSE,
    KEEL_TLS_SCHANNEL_EVENT_CLOSED,
    KEEL_TLS_SCHANNEL_EVENT_FAILED,
} keel_tls_schannel_event_t;

int32_t keel_tls_schannel_backend_available(void);
const char* keel_tls_schannel_backend_name(void);

/* Client Sans-IO API mirrors rt_tls_sansio.h. Server and mTLS contexts are
 * rejected with KEEL_TLS_SANSIO_ERR_CONFIG until those capabilities exist. */
keel_tls_schannel_ctx_t* keel_tls_schannel_client_ctx_create_pem(
    const uint8_t* ca_pem, size_t ca_pem_len,
    const uint8_t* client_cert_pem, size_t client_cert_pem_len,
    const uint8_t* client_key_pem, size_t client_key_pem_len,
    int32_t min_version,
    const uint8_t* alpn_wire, size_t alpn_wire_len,
    int32_t verify_peer,
    int32_t* out_err);

keel_tls_schannel_ctx_t* keel_tls_schannel_client_ctx_create_files(
    const char* ca_file,
    const char* client_cert_file,
    const char* client_key_file,
    int32_t min_version,
    const uint8_t* alpn_wire, size_t alpn_wire_len,
    int32_t verify_peer,
    int32_t* out_err);

keel_tls_schannel_ctx_t* keel_tls_schannel_server_ctx_create_pem(
    const uint8_t* cert_chain_pem, size_t cert_chain_pem_len,
    const uint8_t* key_pem, size_t key_pem_len,
    const uint8_t* client_ca_pem, size_t client_ca_pem_len,
    int32_t min_version,
    const uint8_t* alpn_wire, size_t alpn_wire_len,
    int32_t verify_peer,
    int32_t* out_err);

keel_tls_schannel_ctx_t* keel_tls_schannel_server_ctx_create_files(
    const char* cert_file,
    const char* key_file,
    const char* client_ca_file,
    int32_t min_version,
    const uint8_t* alpn_wire, size_t alpn_wire_len,
    int32_t verify_peer,
    int32_t* out_err);

void keel_tls_schannel_ctx_retain(keel_tls_schannel_ctx_t* ctx);
void keel_tls_schannel_ctx_destroy(keel_tls_schannel_ctx_t* ctx);

keel_tls_schannel_session_t* keel_tls_schannel_session_create(
    keel_tls_schannel_ctx_t* ctx,
    const char* sni_hostname, size_t sni_len,
    int32_t* out_err);
void keel_tls_schannel_session_destroy(keel_tls_schannel_session_t* session);

int64_t keel_tls_schannel_feed_ciphertext(
    keel_tls_schannel_session_t* session,
    const uint8_t* data, size_t len);
int64_t keel_tls_schannel_drain_ciphertext(
    keel_tls_schannel_session_t* session,
    uint8_t* out, size_t cap);
int32_t keel_tls_schannel_step_handshake(keel_tls_schannel_session_t* session);
int64_t keel_tls_schannel_read_plaintext(
    keel_tls_schannel_session_t* session,
    uint8_t* out, size_t cap,
    int32_t* out_status);
int64_t keel_tls_schannel_write_plaintext(
    keel_tls_schannel_session_t* session,
    const uint8_t* data, size_t len,
    int32_t* out_status);
int32_t keel_tls_schannel_shutdown(keel_tls_schannel_session_t* session);
int32_t keel_tls_schannel_is_handshake_complete(
    const keel_tls_schannel_session_t* session);
int32_t keel_tls_schannel_protocol_version(
    const keel_tls_schannel_session_t* session);
int64_t keel_tls_schannel_selected_alpn(
    const keel_tls_schannel_session_t* session,
    uint8_t* out, size_t cap);
int64_t keel_tls_schannel_peer_cn(
    const keel_tls_schannel_session_t* session,
    char* out, int64_t capacity);

/* Portable helpers shared by the Windows backend and host unit tests. */
int32_t keel_tls_schannel_alpn_validate(
    const uint8_t* wire, size_t wire_len);
int32_t keel_tls_schannel_alpn_encode(
    const uint8_t* wire, size_t wire_len,
    uint8_t* out, size_t out_cap, size_t* out_len);
int32_t keel_tls_schannel_alpn_decode(
    const uint8_t* encoded, size_t encoded_len,
    uint8_t* wire_out, size_t wire_cap, size_t* wire_len);
int32_t keel_tls_schannel_alpn_selected_valid(
    const uint8_t* wire, size_t wire_len,
    const uint8_t* selected, size_t selected_len);
size_t keel_tls_schannel_compact_extra(
    uint8_t* buffer, size_t buffered, size_t extra);
keel_tls_schannel_state_t keel_tls_schannel_transition(
    keel_tls_schannel_state_t state, keel_tls_schannel_event_t event);
int32_t keel_tls_schannel_version_from_mask(uint32_t protocol_mask);

#ifdef __cplusplus
}
#endif
