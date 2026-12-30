#include "rt_tls_schannel.h"

#include <string.h>

#if defined(_WIN32)
#define SECURITY_WIN32
#include <windows.h>
#include <schannel.h>
#include <security.h>
#include <wincrypt.h>
#endif

enum {
    SCHANNEL_ALPN_EXT_ALPN = 2,
    SCHANNEL_ALPN_HEADER_SIZE = 10,
    SCHANNEL_PROT_TLS1_2_SERVER = 0x0400,
    SCHANNEL_PROT_TLS1_2_CLIENT = 0x0800,
    SCHANNEL_PROT_TLS1_3_SERVER = 0x1000,
    SCHANNEL_PROT_TLS1_3_CLIENT = 0x2000,
};

static void schannel_set_out_err(int32_t* out_err, int32_t code) {
    if (out_err) *out_err = code;
}

int32_t keel_tls_schannel_alpn_validate(
    const uint8_t* wire, size_t wire_len) {
    if (wire_len == 0) return 0;
    if (!wire || wire_len > UINT16_MAX) return -1;
    size_t offset = 0;
    while (offset < wire_len) {
        const uint8_t item_len = wire[offset++];
        if (item_len == 0 || item_len > wire_len - offset) return -1;
        offset += item_len;
    }
    return 0;
}

int32_t keel_tls_schannel_alpn_encode(
    const uint8_t* wire, size_t wire_len,
    uint8_t* out, size_t out_cap, size_t* out_len) {
    if (out_len) *out_len = 0;
    if (keel_tls_schannel_alpn_validate(wire, wire_len) != 0) return -1;
    if (wire_len == 0) return 0;
    if (!out || !out_len || out_cap < SCHANNEL_ALPN_HEADER_SIZE + wire_len) {
        return -1;
    }
    const uint32_t lists_size = (uint32_t)(6 + wire_len);
    const uint32_t extension = SCHANNEL_ALPN_EXT_ALPN;
    const uint16_t list_len = (uint16_t)wire_len;
    memcpy(out, &lists_size, sizeof(lists_size));
    memcpy(out + 4, &extension, sizeof(extension));
    memcpy(out + 8, &list_len, sizeof(list_len));
    memcpy(out + SCHANNEL_ALPN_HEADER_SIZE, wire, wire_len);
    *out_len = SCHANNEL_ALPN_HEADER_SIZE + wire_len;
    return 0;
}

int32_t keel_tls_schannel_alpn_decode(
    const uint8_t* encoded, size_t encoded_len,
    uint8_t* wire_out, size_t wire_cap, size_t* wire_len) {
    if (wire_len) *wire_len = 0;
    if (encoded_len == 0) return 0;
    if (!encoded || !wire_len || encoded_len < SCHANNEL_ALPN_HEADER_SIZE) {
        return -1;
    }
    uint32_t lists_size = 0;
    uint32_t extension = 0;
    uint16_t list_len = 0;
    memcpy(&lists_size, encoded, sizeof(lists_size));
    memcpy(&extension, encoded + 4, sizeof(extension));
    memcpy(&list_len, encoded + 8, sizeof(list_len));
    if (extension != SCHANNEL_ALPN_EXT_ALPN || list_len == 0 ||
        lists_size != (uint32_t)6 + list_len ||
        encoded_len != SCHANNEL_ALPN_HEADER_SIZE + (size_t)list_len) {
        return -1;
    }
    const uint8_t* wire = encoded + SCHANNEL_ALPN_HEADER_SIZE;
    if (keel_tls_schannel_alpn_validate(wire, list_len) != 0) return -1;
    if (wire_out) {
        if (wire_cap < list_len) return -1;
        memcpy(wire_out, wire, list_len);
    } else if (wire_cap != 0) {
        return -1;
    }
    *wire_len = list_len;
    return 0;
}

int32_t keel_tls_schannel_alpn_selected_valid(
    const uint8_t* wire, size_t wire_len,
    const uint8_t* selected, size_t selected_len) {
    if (keel_tls_schannel_alpn_validate(wire, wire_len) != 0 ||
        !selected || selected_len == 0) {
        return -1;
    }
    size_t offset = 0;
    while (offset < wire_len) {
        const size_t item_len = wire[offset++];
        if (item_len == selected_len &&
            memcmp(wire + offset, selected, selected_len) == 0) {
            return 1;
        }
        offset += item_len;
    }
    return 0;
}

size_t keel_tls_schannel_compact_extra(
    uint8_t* buffer, size_t buffered, size_t extra) {
    if (!buffer || buffered == 0 || extra == 0) return 0;
    if (extra >= buffered) return buffered;
    memmove(buffer, buffer + (buffered - extra), extra);
    return extra;
}

keel_tls_schannel_state_t keel_tls_schannel_transition(
    keel_tls_schannel_state_t state, keel_tls_schannel_event_t event) {
    if (event == KEEL_TLS_SCHANNEL_EVENT_FAILED) {
        if (state == KEEL_TLS_SCHANNEL_STATE_CLOSED ||
            state == KEEL_TLS_SCHANNEL_STATE_FAILED) {
            return state;
        }
        return KEEL_TLS_SCHANNEL_STATE_FAILED;
    }
    if (state == KEEL_TLS_SCHANNEL_STATE_CLOSED ||
        state == KEEL_TLS_SCHANNEL_STATE_FAILED) {
        return state;
    }
    switch (event) {
    case KEEL_TLS_SCHANNEL_EVENT_START:
        return state == KEEL_TLS_SCHANNEL_STATE_NEW
            ? KEEL_TLS_SCHANNEL_STATE_HANDSHAKING : state;
    case KEEL_TLS_SCHANNEL_EVENT_HANDSHAKE_COMPLETE:
        return state == KEEL_TLS_SCHANNEL_STATE_HANDSHAKING
            ? KEEL_TLS_SCHANNEL_STATE_OPEN : state;
    case KEEL_TLS_SCHANNEL_EVENT_CLOSE:
        return state == KEEL_TLS_SCHANNEL_STATE_OPEN
            ? KEEL_TLS_SCHANNEL_STATE_CLOSING : state;
    case KEEL_TLS_SCHANNEL_EVENT_CLOSED:
        return state == KEEL_TLS_SCHANNEL_STATE_CLOSING
            ? KEEL_TLS_SCHANNEL_STATE_CLOSED : state;
    case KEEL_TLS_SCHANNEL_EVENT_FAILED:
        return KEEL_TLS_SCHANNEL_STATE_FAILED;
    }
    return state;
}

int32_t keel_tls_schannel_version_from_mask(uint32_t protocol_mask) {
    if (protocol_mask & (SCHANNEL_PROT_TLS1_3_CLIENT |
                         SCHANNEL_PROT_TLS1_3_SERVER)) {
        return KEEL_TLS_SANSIO_VER_1_3;
    }
    if ((protocol_mask & (SCHANNEL_PROT_TLS1_2_CLIENT |
                          SCHANNEL_PROT_TLS1_2_SERVER)) ||
        protocol_mask == KEEL_TLS_SANSIO_VER_1_2) {
        return KEEL_TLS_SANSIO_VER_1_2;
    }
    if (protocol_mask == KEEL_TLS_SANSIO_VER_1_3) {
        return KEEL_TLS_SANSIO_VER_1_3;
    }
    return KEEL_TLS_SANSIO_VER_UNKNOWN;
}

int32_t keel_tls_schannel_backend_available(void) {
    return 0;
}

const char* keel_tls_schannel_backend_name(void) {
    return "none";
}

keel_tls_schannel_ctx_t* keel_tls_schannel_client_ctx_create_pem(
    const uint8_t* ca_pem, size_t ca_pem_len,
    const uint8_t* client_cert_pem, size_t client_cert_pem_len,
    const uint8_t* client_key_pem, size_t client_key_pem_len,
    int32_t min_version,
    const uint8_t* alpn_wire, size_t alpn_wire_len,
    int32_t verify_peer,
    int32_t* out_err) {
    (void)ca_pem; (void)ca_pem_len;
    (void)client_cert_pem; (void)client_cert_pem_len;
    (void)client_key_pem; (void)client_key_pem_len;
    (void)min_version; (void)alpn_wire; (void)alpn_wire_len;
    (void)verify_peer;
    schannel_set_out_err(out_err, KEEL_TLS_SANSIO_ERR_UNAVAILABLE);
    return NULL;
}

keel_tls_schannel_ctx_t* keel_tls_schannel_client_ctx_create_files(
    const char* ca_file,
    const char* client_cert_file,
    const char* client_key_file,
    int32_t min_version,
    const uint8_t* alpn_wire, size_t alpn_wire_len,
    int32_t verify_peer,
    int32_t* out_err) {
    (void)ca_file; (void)client_cert_file; (void)client_key_file;
    (void)min_version; (void)alpn_wire; (void)alpn_wire_len;
    (void)verify_peer;
    schannel_set_out_err(out_err, KEEL_TLS_SANSIO_ERR_UNAVAILABLE);
    return NULL;
}

keel_tls_schannel_ctx_t* keel_tls_schannel_server_ctx_create_pem(
    const uint8_t* cert_chain_pem, size_t cert_chain_pem_len,
    const uint8_t* key_pem, size_t key_pem_len,
    const uint8_t* client_ca_pem, size_t client_ca_pem_len,
    int32_t min_version,
    const uint8_t* alpn_wire, size_t alpn_wire_len,
    int32_t verify_peer,
    int32_t* out_err) {
    (void)cert_chain_pem; (void)cert_chain_pem_len;
    (void)key_pem; (void)key_pem_len;
    (void)client_ca_pem; (void)client_ca_pem_len;
    (void)min_version; (void)alpn_wire; (void)alpn_wire_len;
    (void)verify_peer;
    schannel_set_out_err(out_err, KEEL_TLS_SANSIO_ERR_UNAVAILABLE);
    return NULL;
}

keel_tls_schannel_ctx_t* keel_tls_schannel_server_ctx_create_files(
    const char* cert_file,
    const char* key_file,
    const char* client_ca_file,
    int32_t min_version,
    const uint8_t* alpn_wire, size_t alpn_wire_len,
    int32_t verify_peer,
    int32_t* out_err) {
    (void)cert_file; (void)key_file; (void)client_ca_file;
    (void)min_version; (void)alpn_wire; (void)alpn_wire_len;
    (void)verify_peer;
    schannel_set_out_err(out_err, KEEL_TLS_SANSIO_ERR_UNAVAILABLE);
    return NULL;
}

void keel_tls_schannel_ctx_retain(keel_tls_schannel_ctx_t* ctx) {
    (void)ctx;
}

void keel_tls_schannel_ctx_destroy(keel_tls_schannel_ctx_t* ctx) {
    (void)ctx;
}

keel_tls_schannel_session_t* keel_tls_schannel_session_create(
    keel_tls_schannel_ctx_t* ctx,
    const char* sni_hostname, size_t sni_len,
    int32_t* out_err) {
    (void)ctx; (void)sni_hostname; (void)sni_len;
    schannel_set_out_err(out_err, KEEL_TLS_SANSIO_ERR_UNAVAILABLE);
    return NULL;
}

void keel_tls_schannel_session_destroy(keel_tls_schannel_session_t* session) {
    (void)session;
}

int64_t keel_tls_schannel_feed_ciphertext(
    keel_tls_schannel_session_t* session,
    const uint8_t* data, size_t len) {
    (void)session; (void)data; (void)len;
    return KEEL_TLS_SANSIO_ERR_UNAVAILABLE;
}

int64_t keel_tls_schannel_drain_ciphertext(
    keel_tls_schannel_session_t* session,
    uint8_t* out, size_t cap) {
    (void)session; (void)out; (void)cap;
    return KEEL_TLS_SANSIO_ERR_UNAVAILABLE;
}

int32_t keel_tls_schannel_step_handshake(keel_tls_schannel_session_t* session) {
    (void)session;
    return KEEL_TLS_SANSIO_ERR_UNAVAILABLE;
}

int64_t keel_tls_schannel_read_plaintext(
    keel_tls_schannel_session_t* session,
    uint8_t* out, size_t cap,
    int32_t* out_status) {
    (void)session; (void)out; (void)cap;
    schannel_set_out_err(out_status, KEEL_TLS_SANSIO_ERR_UNAVAILABLE);
    return KEEL_TLS_SANSIO_ERR_UNAVAILABLE;
}

int64_t keel_tls_schannel_write_plaintext(
    keel_tls_schannel_session_t* session,
    const uint8_t* data, size_t len,
    int32_t* out_status) {
    (void)session; (void)data; (void)len;
    schannel_set_out_err(out_status, KEEL_TLS_SANSIO_ERR_UNAVAILABLE);
    return KEEL_TLS_SANSIO_ERR_UNAVAILABLE;
}

int32_t keel_tls_schannel_shutdown(keel_tls_schannel_session_t* session) {
    (void)session;
    return KEEL_TLS_SANSIO_ERR_UNAVAILABLE;
}

int32_t keel_tls_schannel_is_handshake_complete(
    const keel_tls_schannel_session_t* session) {
    (void)session;
    return KEEL_TLS_SANSIO_ERR_UNAVAILABLE;
}

int32_t keel_tls_schannel_protocol_version(
    const keel_tls_schannel_session_t* session) {
    (void)session;
    return KEEL_TLS_SANSIO_ERR_UNAVAILABLE;
}

int64_t keel_tls_schannel_selected_alpn(
    const keel_tls_schannel_session_t* session,
    uint8_t* out, size_t cap) {
    (void)session; (void)out; (void)cap;
    return KEEL_TLS_SANSIO_ERR_UNAVAILABLE;
}

int64_t keel_tls_schannel_peer_cn(
    const keel_tls_schannel_session_t* session,
    char* out, int64_t capacity) {
    (void)session; (void)out; (void)capacity;
    return KEEL_TLS_SANSIO_ERR_UNAVAILABLE;
}
