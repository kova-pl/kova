#include "rt_tls_schannel.h"
#include "rt_atomic.h"

#include <ctype.h>
#include <limits.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#if !defined(_WIN32_WINNT)
#define _WIN32_WINNT 0x0601
#endif
#define SECURITY_WIN32
#include <windows.h>
#include <schannel.h>
#include <security.h>
#include <wincrypt.h>

#ifndef SCHANNEL_CRED_VERSION
#define SCHANNEL_CRED_VERSION 0x00000004
#endif
#ifndef SP_PROT_TLS1_2_CLIENT
#define SP_PROT_TLS1_2_CLIENT 0x00000800
#endif
#ifndef SP_PROT_TLS1_3_CLIENT
#define SP_PROT_TLS1_3_CLIENT 0x00002000
#endif
#ifndef SCH_CRED_CACHE_ONLY_URL_RETRIEVAL
#define SCH_CRED_CACHE_ONLY_URL_RETRIEVAL 0x00008000
#endif
#ifndef SCH_CRED_IGNORE_NO_REVOCATION_CHECK
#define SCH_CRED_IGNORE_NO_REVOCATION_CHECK 0x00000800
#endif
#ifndef SCH_CRED_IGNORE_REVOCATION_OFFLINE
#define SCH_CRED_IGNORE_REVOCATION_OFFLINE 0x00001000
#endif
#ifndef CERT_CHAIN_DISABLE_AIA
#define CERT_CHAIN_DISABLE_AIA 0x00002000
#endif
#ifndef CERT_TRUST_IS_NOT_TIME_NESTED
#define CERT_TRUST_IS_NOT_TIME_NESTED 0x00000002
#endif

#ifndef SECBUFFER_APPLICATION_PROTOCOLS
#define SECBUFFER_APPLICATION_PROTOCOLS 18
#define SECPKG_ATTR_APPLICATION_PROTOCOL 35
typedef enum {
    SecApplicationProtocolNegotiationExt_None,
    SecApplicationProtocolNegotiationExt_NPN,
    SecApplicationProtocolNegotiationExt_ALPN
} SEC_APPLICATION_PROTOCOL_NEGOTIATION_EXT;
typedef enum {
    SecApplicationProtocolNegotiationStatus_None,
    SecApplicationProtocolNegotiationStatus_Success,
    SecApplicationProtocolNegotiationStatus_SelectedClientOnly
} SEC_APPLICATION_PROTOCOL_NEGOTIATION_STATUS;
typedef struct _SecPkgContext_ApplicationProtocol {
    SEC_APPLICATION_PROTOCOL_NEGOTIATION_STATUS ProtoNegoStatus;
    SEC_APPLICATION_PROTOCOL_NEGOTIATION_EXT ProtoNegoExt;
    unsigned char ProtocolIdSize;
    unsigned char ProtocolId[0xff];
} SecPkgContext_ApplicationProtocol;
#endif
#ifndef SECPKG_ATTR_APPLICATION_PROTOCOL
#define SECPKG_ATTR_APPLICATION_PROTOCOL 35
#endif
#endif

enum {
    SCHANNEL_ALPN_EXT_ALPN = 2,
    SCHANNEL_ALPN_HEADER_SIZE = 10,
    SCHANNEL_PROT_TLS1_2_SERVER = 0x0400,
    SCHANNEL_PROT_TLS1_2_CLIENT = 0x0800,
    SCHANNEL_PROT_TLS1_3_SERVER = 0x1000,
    SCHANNEL_PROT_TLS1_3_CLIENT = 0x2000,
    SCHANNEL_MAX_HOSTNAME_LEN = 255,
    SCHANNEL_MAX_PEM_BYTES = 16 * 1024 * 1024,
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

#if defined(_WIN32)

#define SCHANNEL_REQUEST_FLAGS \
    (ISC_REQ_SEQUENCE_DETECT | ISC_REQ_REPLAY_DETECT | \
     ISC_REQ_CONFIDENTIALITY | ISC_REQ_ALLOCATE_MEMORY | \
     ISC_REQ_STREAM | ISC_REQ_USE_SUPPLIED_CREDS)

typedef struct {
    DWORD cbSize;
    HCERTSTORE hRestrictedRoot;
    HCERTSTORE hRestrictedTrust;
    HCERTSTORE hRestrictedOther;
    DWORD cAdditionalStore;
    HCERTSTORE* rghAdditionalStore;
    DWORD dwFlags;
    DWORD dwUrlRetrievalTimeout;
    DWORD MaximumCachedCertificates;
    DWORD CycleDetectionModulus;
    HCERTSTORE hExclusiveRoot;
    HCERTSTORE hExclusiveTrustedPeople;
} schannel_chain_engine_config_t;

enum {
    SCHANNEL_DECRYPT_INCOMPLETE = 0,
    SCHANNEL_DECRYPT_DATA,
    SCHANNEL_DECRYPT_CLOSED,
    SCHANNEL_DECRYPT_RENEGOTIATE,
};

struct keel_tls_schannel_ctx {
    atomic_uint refs;
    bool verify_peer;
    bool custom_trust;
    int32_t min_version;
    DWORD enabled_protocols;
    CredHandle cred;
    bool cred_valid;
    HCERTSTORE ca_store;
    size_t alpn_len;
    uint8_t alpn[];
};

struct keel_tls_schannel_session {
    keel_tls_schannel_ctx_t* ctx;
    keel_tls_schannel_state_t state;
    CtxtHandle ctxt;
    bool ctxt_valid;
    bool handshake_started;
    bool handshake_done;
    bool handshake_pending_complete;
    bool failed;
    bool renegotiating;
    bool shutdown_sent;
    bool peer_closed;
    bool peer_verified;
    bool stream_sizes_valid;
    SecPkgContext_StreamSizes stream_sizes;
    PCCERT_CONTEXT peer_cert;
    wchar_t* target_name;
    uint8_t* alpn_encoded;
    size_t alpn_encoded_len;
    uint8_t alpn_selected[256];
    size_t alpn_selected_len;
    int32_t protocol_version;
    uint8_t* in_buf;
    size_t in_len;
    size_t in_cap;
    uint8_t* out_buf;
    size_t out_off;
    size_t out_len;
    size_t out_cap;
    uint8_t* plain_buf;
    size_t plain_off;
    size_t plain_len;
    size_t plain_cap;
};

static SecBuffer schannel_make_buffer(
    unsigned long type, void* data, size_t len) {
    SecBuffer buffer;
    buffer.BufferType = type;
    buffer.cbBuffer = (unsigned long)len;
    buffer.pvBuffer = data;
    return buffer;
}

static SecBufferDesc schannel_make_desc(
    SecBuffer* buffers, unsigned long count) {
    SecBufferDesc desc;
    desc.ulVersion = SECBUFFER_VERSION;
    desc.cBuffers = count;
    desc.pBuffers = buffers;
    return desc;
}

static bool schannel_reserve(
    uint8_t** data, size_t* capacity, size_t needed) {
    if (needed <= *capacity) return true;
    size_t next = *capacity ? *capacity : 4096;
    while (next < needed) {
        if (next > SIZE_MAX / 2) {
            next = needed;
            break;
        }
        next *= 2;
    }
    uint8_t* grown = (uint8_t*)realloc(*data, next);
    if (!grown) return false;
    *data = grown;
    *capacity = next;
    return true;
}

static size_t schannel_out_pending(
    const keel_tls_schannel_session_t* session) {
    return session->out_len - session->out_off;
}

static bool schannel_out_append(
    keel_tls_schannel_session_t* session, const void* data, size_t len) {
    if (len == 0) return true;
    if (session->out_off == session->out_len) {
        session->out_off = 0;
        session->out_len = 0;
    } else if (session->out_off > 0 &&
               len > session->out_cap - session->out_len) {
        const size_t pending = session->out_len - session->out_off;
        if (pending) {
            memmove(session->out_buf, session->out_buf + session->out_off,
                    pending);
        }
        session->out_off = 0;
        session->out_len = pending;
    }
    if (len > SIZE_MAX - session->out_len) return false;
    if (!schannel_reserve(&session->out_buf, &session->out_cap,
                          session->out_len + len)) {
        return false;
    }
    memcpy(session->out_buf + session->out_len, data, len);
    session->out_len += len;
    return true;
}

static uint8_t* schannel_out_reserve_tail(
    keel_tls_schannel_session_t* session, size_t extra) {
    if (extra > SIZE_MAX - session->out_len) return NULL;
    if (session->out_off == session->out_len) {
        session->out_off = 0;
        session->out_len = 0;
    } else if (session->out_off > 0 &&
               extra > session->out_cap - session->out_len) {
        const size_t pending = session->out_len - session->out_off;
        if (pending) {
            memmove(session->out_buf, session->out_buf + session->out_off,
                    pending);
        }
        session->out_off = 0;
        session->out_len = pending;
    }
    if (!schannel_reserve(&session->out_buf, &session->out_cap,
                          session->out_len + extra)) {
        return NULL;
    }
    return session->out_buf + session->out_len;
}

static bool schannel_in_append(
    keel_tls_schannel_session_t* session, const uint8_t* data, size_t len) {
    if (len == 0) return true;
    if (len > SIZE_MAX - session->in_len) return false;
    if (!schannel_reserve(&session->in_buf, &session->in_cap,
                          session->in_len + len)) {
        return false;
    }
    memcpy(session->in_buf + session->in_len, data, len);
    session->in_len += len;
    return true;
}

static bool schannel_plain_append(
    keel_tls_schannel_session_t* session, const void* data, size_t len) {
    if (len == 0) return true;
    if (session->plain_off == session->plain_len) {
        session->plain_off = 0;
        session->plain_len = 0;
    } else if (session->plain_off > 0 &&
               len > session->plain_cap - session->plain_len) {
        const size_t pending = session->plain_len - session->plain_off;
        if (pending) {
            memmove(session->plain_buf,
                    session->plain_buf + session->plain_off, pending);
        }
        session->plain_off = 0;
        session->plain_len = pending;
    }
    if (len > SIZE_MAX - session->plain_len) return false;
    if (!schannel_reserve(&session->plain_buf, &session->plain_cap,
                          session->plain_len + len)) {
        return false;
    }
    memcpy(session->plain_buf + session->plain_len, data, len);
    session->plain_len += len;
    return true;
}

static size_t schannel_plain_take(
    keel_tls_schannel_session_t* session, uint8_t* out, size_t cap) {
    const size_t pending = session->plain_len - session->plain_off;
    if (pending == 0) return 0;
    const size_t count = pending < cap ? pending : cap;
    memcpy(out, session->plain_buf + session->plain_off, count);
    session->plain_off += count;
    if (session->plain_off == session->plain_len) {
        session->plain_off = 0;
        session->plain_len = 0;
    }
    return count;
}

static int32_t schannel_fail(
    keel_tls_schannel_session_t* session, int32_t error) {
    session->failed = true;
    session->state = keel_tls_schannel_transition(
        session->state, KEEL_TLS_SCHANNEL_EVENT_FAILED);
    return error;
}

static int32_t schannel_error_for_status(SECURITY_STATUS status) {
    switch (status) {
    case SEC_E_INSUFFICIENT_MEMORY:
        return KEEL_TLS_SANSIO_ERR_OOM;
    case SEC_E_UNTRUSTED_ROOT:
    case SEC_E_WRONG_PRINCIPAL:
    case SEC_E_CERT_EXPIRED:
    case SEC_E_CERT_WRONG_USAGE:
    case SEC_E_CERT_UNKNOWN:
        return KEEL_TLS_SANSIO_ERR_VERIFY;
    case SEC_E_INCOMPLETE_MESSAGE:
        return KEEL_TLS_SANSIO_WANT_READ;
    case SEC_E_INVALID_TOKEN:
    case SEC_E_MESSAGE_ALTERED:
    case SEC_E_ILLEGAL_MESSAGE:
    case SEC_E_DECRYPT_FAILURE:
#if defined(SEC_E_APPLICATION_PROTOCOL_MISMATCH)
    case SEC_E_APPLICATION_PROTOCOL_MISMATCH:
#endif
        return KEEL_TLS_SANSIO_ERR_PROTOCOL;
    default:
        return KEEL_TLS_SANSIO_ERR_HANDSHAKE;
    }
}

static wchar_t* schannel_utf8_to_wide(
    const char* text, size_t len, size_t* out_chars) {
    if (out_chars) *out_chars = 0;
    if (!text || len == 0 || len > INT_MAX) return NULL;
    const int chars = MultiByteToWideChar(
        CP_UTF8, MB_ERR_INVALID_CHARS, text, (int)len, NULL, 0);
    if (chars <= 0) return NULL;
    if ((size_t)chars > SIZE_MAX / sizeof(wchar_t) - 1) return NULL;
    wchar_t* wide = (wchar_t*)malloc(
        ((size_t)chars + 1) * sizeof(wchar_t));
    if (!wide) return NULL;
    if (MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, text, (int)len,
                            wide, chars) != chars) {
        free(wide);
        return NULL;
    }
    wide[chars] = L'\0';
    if (out_chars) *out_chars = (size_t)chars;
    return wide;
}

static uint8_t* schannel_read_file(const char* path, size_t* out_len) {
    if (!path || !path[0] || !out_len) return NULL;
    wchar_t* wide_path = schannel_utf8_to_wide(
        path, strlen(path), NULL);
    if (!wide_path) return NULL;
    HANDLE file = CreateFileW(
        wide_path, GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        NULL, OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL | FILE_FLAG_SEQUENTIAL_SCAN, NULL);
    free(wide_path);
    if (file == INVALID_HANDLE_VALUE) return NULL;
    LARGE_INTEGER size;
    if (!GetFileSizeEx(file, &size) || size.QuadPart <= 0 ||
        size.QuadPart > (LONGLONG)SCHANNEL_MAX_PEM_BYTES) {
        CloseHandle(file);
        return NULL;
    }
    const size_t length = (size_t)size.QuadPart;
    uint8_t* data = (uint8_t*)malloc(length + 1);
    if (!data) {
        CloseHandle(file);
        return NULL;
    }
    size_t offset = 0;
    while (offset < length) {
        const size_t remaining = length - offset;
        const DWORD chunk = (DWORD)(remaining > 0x100000u
            ? 0x100000u : remaining);
        DWORD read = 0;
        if (!ReadFile(file, data + offset, chunk, &read, NULL) ||
            read == 0) {
            free(data);
            CloseHandle(file);
            return NULL;
        }
        offset += (size_t)read;
    }
    CloseHandle(file);
    data[length] = 0;
    *out_len = length;
    return data;
}

static HCERTSTORE schannel_open_memory_store(void) {
    return CertOpenStore(
        CERT_STORE_PROV_MEMORY, 0, 0,
        CERT_STORE_CREATE_NEW_FLAG, NULL);
}

static HCERTSTORE schannel_load_pem_store(
    const uint8_t* pem, size_t pem_len) {
    static const char begin_marker[] = "-----BEGIN CERTIFICATE-----";
    static const char end_marker[] = "-----END CERTIFICATE-----";
    if (!pem || pem_len == 0 || pem_len > SCHANNEL_MAX_PEM_BYTES ||
        memchr(pem, 0, pem_len) != NULL) {
        return NULL;
    }
    char* text = (char*)malloc(pem_len + 1);
    if (!text) return NULL;
    memcpy(text, pem, pem_len);
    text[pem_len] = '\0';
    HCERTSTORE store = schannel_open_memory_store();
    if (!store) {
        free(text);
        return NULL;
    }
    size_t added = 0;
    const char* cursor = text;
    bool ok = true;
    while (ok) {
        const char* begin = strstr(cursor, begin_marker);
        if (!begin) break;
        const char* body = begin + (sizeof(begin_marker) - 1);
        const char* end = strstr(body, end_marker);
        if (!end) {
            ok = false;
            break;
        }
        const size_t body_len = (size_t)(end - body);
        char* b64 = (char*)malloc(body_len + 1);
        if (!b64) {
            ok = false;
            break;
        }
        size_t b64_len = 0;
        for (size_t i = 0; i < body_len; ++i) {
            const unsigned char ch = (unsigned char)body[i];
            if (isspace(ch)) continue;
            b64[b64_len++] = (char)ch;
        }
        b64[b64_len] = '\0';
        DWORD der_len = 0;
        const BOOL sized = b64_len > 0 &&
            CryptStringToBinaryA(b64, (DWORD)b64_len, CRYPT_STRING_BASE64,
                                 NULL, &der_len, NULL, NULL) &&
            der_len > 0;
        if (!sized) {
            free(b64);
            ok = false;
            break;
        }
        uint8_t* der = (uint8_t*)malloc(der_len);
        if (!der) {
            free(b64);
            ok = false;
            break;
        }
        const BOOL decoded = CryptStringToBinaryA(
            b64, (DWORD)b64_len, CRYPT_STRING_BASE64,
            der, &der_len, NULL, NULL);
        free(b64);
        if (!decoded) {
            free(der);
            ok = false;
            break;
        }
        PCCERT_CONTEXT cert = CertCreateCertificateContext(
            X509_ASN_ENCODING | PKCS_7_ASN_ENCODING, der, der_len);
        free(der);
        if (!cert) {
            ok = false;
            break;
        }
        const BOOL stored = CertAddCertificateContextToStore(
            store, cert, CERT_STORE_ADD_ALWAYS, NULL);
        CertFreeCertificateContext(cert);
        if (!stored) {
            ok = false;
            break;
        }
        added++;
        cursor = end + (sizeof(end_marker) - 1);
    }
    free(text);
    if (!ok || added == 0) {
        CertCloseStore(store, 0);
        return NULL;
    }
    return store;
}

static HCERTSTORE schannel_load_pem_file(const char* path) {
    size_t length = 0;
    uint8_t* data = schannel_read_file(path, &length);
    if (!data) return NULL;
    HCERTSTORE store = schannel_load_pem_store(data, length);
    free(data);
    return store;
}

static bool schannel_acquire_credential(
    DWORD protocols, CredHandle* out_cred) {
    SCHANNEL_CRED cred;
    memset(&cred, 0, sizeof(cred));
    cred.dwVersion = SCHANNEL_CRED_VERSION;
    cred.grbitEnabledProtocols = protocols;
    cred.dwFlags = SCH_CRED_MANUAL_CRED_VALIDATION |
                   SCH_CRED_NO_DEFAULT_CREDS |
                   SCH_CRED_CACHE_ONLY_URL_RETRIEVAL |
                   SCH_CRED_IGNORE_NO_REVOCATION_CHECK |
                   SCH_CRED_IGNORE_REVOCATION_OFFLINE;
    TimeStamp expiry;
    const SECURITY_STATUS status = AcquireCredentialsHandleW(
        NULL, UNISP_NAME_W, SECPKG_CRED_OUTBOUND, NULL,
        &cred, NULL, NULL, out_cred, &expiry);
    return status == SEC_E_OK;
}

static bool schannel_acquire_credentials_for_min(
    int32_t min_version, DWORD* out_protocols, CredHandle* out_cred) {
    if (min_version == 0) min_version = KEEL_TLS_SANSIO_VER_1_2;
    if (min_version == KEEL_TLS_SANSIO_VER_1_3) {
        if (!schannel_acquire_credential(SP_PROT_TLS1_3_CLIENT, out_cred)) {
            return false;
        }
        *out_protocols = SP_PROT_TLS1_3_CLIENT;
        return true;
    }
    if (min_version != KEEL_TLS_SANSIO_VER_1_2) return false;
    const DWORD both = SP_PROT_TLS1_2_CLIENT | SP_PROT_TLS1_3_CLIENT;
    if (schannel_acquire_credential(both, out_cred)) {
        *out_protocols = both;
        return true;
    }
    if (schannel_acquire_credential(SP_PROT_TLS1_2_CLIENT, out_cred)) {
        *out_protocols = SP_PROT_TLS1_2_CLIENT;
        return true;
    }
    return false;
}

static INIT_ONCE schannel_probe_once = INIT_ONCE_STATIC_INIT;
static int32_t schannel_probe_result = 0;

static BOOL CALLBACK schannel_probe_cb(
    PINIT_ONCE once, PVOID arg, PVOID* context) {
    (void)once;
    (void)arg;
    (void)context;
    CredHandle cred;
    if (schannel_acquire_credential(SP_PROT_TLS1_2_CLIENT, &cred)) {
        FreeCredentialsHandle(&cred);
        schannel_probe_result = 1;
    }
    return TRUE;
}

int32_t keel_tls_schannel_backend_available(void) {
    if (!InitOnceExecuteOnce(
            &schannel_probe_once, schannel_probe_cb, NULL, NULL)) {
        return 0;
    }
    return schannel_probe_result ? 1 : 0;
}

const char* keel_tls_schannel_backend_name(void) {
    return keel_tls_schannel_backend_available() ? "schannel" : "none";
}

static keel_tls_schannel_ctx_t* schannel_ctx_alloc(
    bool verify_peer, int32_t min_version,
    const uint8_t* alpn, size_t alpn_len, int32_t* out_err) {
    if (keel_tls_schannel_alpn_validate(alpn, alpn_len) != 0) {
        schannel_set_out_err(out_err, KEEL_TLS_SANSIO_ERR_INVALID_ARG);
        return NULL;
    }
    if (min_version == 0) min_version = KEEL_TLS_SANSIO_VER_1_2;
    if (min_version != KEEL_TLS_SANSIO_VER_1_2 &&
        min_version != KEEL_TLS_SANSIO_VER_1_3) {
        schannel_set_out_err(out_err, KEEL_TLS_SANSIO_ERR_CONFIG);
        return NULL;
    }
    keel_tls_schannel_ctx_t* ctx = (keel_tls_schannel_ctx_t*)calloc(
        1, sizeof(*ctx) + alpn_len);
    if (!ctx) {
        schannel_set_out_err(out_err, KEEL_TLS_SANSIO_ERR_OOM);
        return NULL;
    }
    atomic_init(&ctx->refs, 1);
    ctx->verify_peer = verify_peer;
    ctx->min_version = min_version;
    ctx->alpn_len = alpn_len;
    if (alpn_len) memcpy(ctx->alpn, alpn, alpn_len);
    if (!schannel_acquire_credentials_for_min(
            min_version, &ctx->enabled_protocols, &ctx->cred)) {
        free(ctx);
        schannel_set_out_err(out_err, KEEL_TLS_SANSIO_ERR_CONFIG);
        return NULL;
    }
    ctx->cred_valid = true;
    return ctx;
}

void keel_tls_schannel_ctx_retain(keel_tls_schannel_ctx_t* ctx) {
    if (!ctx) return;
    atomic_fetch_add_explicit(&ctx->refs, 1, memory_order_relaxed);
}

void keel_tls_schannel_ctx_destroy(keel_tls_schannel_ctx_t* ctx) {
    if (!ctx) return;
    if (atomic_fetch_sub_explicit(
            &ctx->refs, 1, memory_order_acq_rel) != 1) {
        return;
    }
    if (ctx->cred_valid) {
        FreeCredentialsHandle(&ctx->cred);
        ctx->cred_valid = false;
    }
    if (ctx->ca_store) {
        CertCloseStore(ctx->ca_store, 0);
        ctx->ca_store = NULL;
    }
    free(ctx);
}

keel_tls_schannel_ctx_t* keel_tls_schannel_client_ctx_create_pem(
    const uint8_t* ca_pem, size_t ca_pem_len,
    const uint8_t* client_cert_pem, size_t client_cert_pem_len,
    const uint8_t* client_key_pem, size_t client_key_pem_len,
    int32_t min_version,
    const uint8_t* alpn_wire, size_t alpn_wire_len,
    int32_t verify_peer,
    int32_t* out_err) {
    if ((!ca_pem && ca_pem_len > 0) ||
        (!client_cert_pem && client_cert_pem_len > 0) ||
        (!client_key_pem && client_key_pem_len > 0) ||
        ((client_cert_pem_len > 0) != (client_key_pem_len > 0))) {
        schannel_set_out_err(out_err, KEEL_TLS_SANSIO_ERR_INVALID_ARG);
        return NULL;
    }
    if (client_cert_pem_len > 0) {
        schannel_set_out_err(out_err, KEEL_TLS_SANSIO_ERR_CONFIG);
        return NULL;
    }
    keel_tls_schannel_ctx_t* ctx = schannel_ctx_alloc(
        verify_peer != 0, min_version, alpn_wire, alpn_wire_len, out_err);
    if (!ctx) return NULL;
    if (ctx->verify_peer && ca_pem && ca_pem_len > 0) {
        ctx->ca_store = schannel_load_pem_store(ca_pem, ca_pem_len);
        if (!ctx->ca_store) {
            keel_tls_schannel_ctx_destroy(ctx);
            schannel_set_out_err(out_err, KEEL_TLS_SANSIO_ERR_CONFIG);
            return NULL;
        }
        ctx->custom_trust = true;
    }
    schannel_set_out_err(out_err, KEEL_TLS_SANSIO_OK);
    return ctx;
}

keel_tls_schannel_ctx_t* keel_tls_schannel_client_ctx_create_files(
    const char* ca_file,
    const char* client_cert_file,
    const char* client_key_file,
    int32_t min_version,
    const uint8_t* alpn_wire, size_t alpn_wire_len,
    int32_t verify_peer,
    int32_t* out_err) {
    const bool has_cert = client_cert_file && client_cert_file[0] != '\0';
    const bool has_key = client_key_file && client_key_file[0] != '\0';
    if (has_cert != has_key) {
        schannel_set_out_err(out_err, KEEL_TLS_SANSIO_ERR_INVALID_ARG);
        return NULL;
    }
    if (has_cert) {
        schannel_set_out_err(out_err, KEEL_TLS_SANSIO_ERR_CONFIG);
        return NULL;
    }
    keel_tls_schannel_ctx_t* ctx = schannel_ctx_alloc(
        verify_peer != 0, min_version, alpn_wire, alpn_wire_len, out_err);
    if (!ctx) return NULL;
    if (ctx->verify_peer && ca_file && ca_file[0] != '\0') {
        ctx->ca_store = schannel_load_pem_file(ca_file);
        if (!ctx->ca_store) {
            keel_tls_schannel_ctx_destroy(ctx);
            schannel_set_out_err(out_err, KEEL_TLS_SANSIO_ERR_CONFIG);
            return NULL;
        }
        ctx->custom_trust = true;
    }
    schannel_set_out_err(out_err, KEEL_TLS_SANSIO_OK);
    return ctx;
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
    schannel_set_out_err(out_err, KEEL_TLS_SANSIO_ERR_CONFIG);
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
    schannel_set_out_err(out_err, KEEL_TLS_SANSIO_ERR_CONFIG);
    return NULL;
}

keel_tls_schannel_session_t* keel_tls_schannel_session_create(
    keel_tls_schannel_ctx_t* ctx,
    const char* sni_hostname, size_t sni_len,
    int32_t* out_err) {
    if (!ctx || (!sni_hostname && sni_len > 0) ||
        (sni_hostname && memchr(sni_hostname, 0, sni_len) != NULL)) {
        schannel_set_out_err(out_err, KEEL_TLS_SANSIO_ERR_INVALID_ARG);
        return NULL;
    }
    if (ctx->verify_peer && (!sni_hostname || sni_len == 0)) {
        schannel_set_out_err(out_err, KEEL_TLS_SANSIO_ERR_INVALID_ARG);
        return NULL;
    }
    if (sni_len > SCHANNEL_MAX_HOSTNAME_LEN) {
        schannel_set_out_err(out_err, KEEL_TLS_SANSIO_ERR_INVALID_ARG);
        return NULL;
    }
    wchar_t* target = NULL;
    if (sni_len > 0) {
        target = schannel_utf8_to_wide(sni_hostname, sni_len, NULL);
        if (!target) {
            schannel_set_out_err(out_err, KEEL_TLS_SANSIO_ERR_INVALID_ARG);
            return NULL;
        }
    }
    keel_tls_schannel_session_t* session =
        (keel_tls_schannel_session_t*)calloc(1, sizeof(*session));
    if (!session) {
        free(target);
        schannel_set_out_err(out_err, KEEL_TLS_SANSIO_ERR_OOM);
        return NULL;
    }
    session->ctx = ctx;
    keel_tls_schannel_ctx_retain(ctx);
    session->state = KEEL_TLS_SCHANNEL_STATE_NEW;
    session->protocol_version = KEEL_TLS_SANSIO_VER_UNKNOWN;
    session->target_name = target;
    if (ctx->alpn_len > 0) {
        if (ctx->alpn_len > SIZE_MAX - SCHANNEL_ALPN_HEADER_SIZE) {
            keel_tls_schannel_session_destroy(session);
            schannel_set_out_err(out_err, KEEL_TLS_SANSIO_ERR_OOM);
            return NULL;
        }
        const size_t capacity =
            SCHANNEL_ALPN_HEADER_SIZE + ctx->alpn_len;
        session->alpn_encoded = (uint8_t*)malloc(capacity);
        if (!session->alpn_encoded ||
            keel_tls_schannel_alpn_encode(
                ctx->alpn, ctx->alpn_len, session->alpn_encoded,
                capacity, &session->alpn_encoded_len) != 0) {
            keel_tls_schannel_session_destroy(session);
            schannel_set_out_err(out_err, KEEL_TLS_SANSIO_ERR_OOM);
            return NULL;
        }
    }
    schannel_set_out_err(out_err, KEEL_TLS_SANSIO_OK);
    return session;
}

void keel_tls_schannel_session_destroy(keel_tls_schannel_session_t* session) {
    if (!session) return;
    if (session->ctxt_valid) {
        DeleteSecurityContext(&session->ctxt);
        session->ctxt_valid = false;
    }
    if (session->peer_cert) {
        CertFreeCertificateContext(session->peer_cert);
        session->peer_cert = NULL;
    }
    free(session->target_name);
    free(session->alpn_encoded);
    free(session->in_buf);
    free(session->out_buf);
    free(session->plain_buf);
    keel_tls_schannel_ctx_destroy(session->ctx);
    free(session);
}

static SECURITY_STATUS schannel_isc(
    keel_tls_schannel_session_t* session,
    bool initial,
    const uint8_t* input, size_t input_len,
    bool alpn_input,
    size_t* out_extra, bool* out_oom) {
    if (out_extra) *out_extra = 0;
    if (out_oom) *out_oom = false;
    SecBuffer in_buf[2];
    SecBufferDesc in_desc;
    PSecBufferDesc input_desc = NULL;
    if (alpn_input && session->alpn_encoded &&
        session->alpn_encoded_len > 0) {
        if (session->alpn_encoded_len > ULONG_MAX) {
            return SEC_E_INVALID_TOKEN;
        }
        in_buf[0] = schannel_make_buffer(
            SECBUFFER_APPLICATION_PROTOCOLS, session->alpn_encoded,
            session->alpn_encoded_len);
        in_desc = schannel_make_desc(in_buf, 1);
        input_desc = &in_desc;
    } else if (!initial && input && input_len > 0) {
        if (input_len > ULONG_MAX) return SEC_E_INVALID_TOKEN;
        in_buf[0] = schannel_make_buffer(
            SECBUFFER_TOKEN, (void*)input, input_len);
        in_buf[1] = schannel_make_buffer(SECBUFFER_EMPTY, NULL, 0);
        in_desc = schannel_make_desc(in_buf, 2);
        input_desc = &in_desc;
    }
    SecBuffer out_buf[3];
    out_buf[0] = schannel_make_buffer(SECBUFFER_TOKEN, NULL, 0);
    out_buf[1] = schannel_make_buffer(SECBUFFER_ALERT, NULL, 0);
    out_buf[2] = schannel_make_buffer(SECBUFFER_EMPTY, NULL, 0);
    SecBufferDesc out_desc = schannel_make_desc(out_buf, 3);
    ULONG attributes = 0;
    TimeStamp expiry;
    const SECURITY_STATUS status = InitializeSecurityContextW(
        &session->ctx->cred,
        initial ? NULL : &session->ctxt,
        session->target_name,
        SCHANNEL_REQUEST_FLAGS,
        0, 0, input_desc, 0,
        initial ? &session->ctxt : NULL,
        &out_desc, &attributes, &expiry);
    if (initial &&
        (session->ctxt.dwLower != 0 || session->ctxt.dwUpper != 0)) {
        session->ctxt_valid = true;
    }
    void* allocated[3] = {
        out_buf[0].pvBuffer, out_buf[1].pvBuffer, out_buf[2].pvBuffer,
    };
    for (size_t i = 0; i < 3; ++i) {
        if (out_buf[i].pvBuffer && out_buf[i].cbBuffer > 0 &&
            (out_buf[i].BufferType == SECBUFFER_TOKEN ||
             out_buf[i].BufferType == SECBUFFER_ALERT)) {
            if (!schannel_out_append(
                    session, out_buf[i].pvBuffer, out_buf[i].cbBuffer) &&
                out_oom) {
                *out_oom = true;
            }
        }
    }
    for (size_t i = 0; i < 3; ++i) {
        if (!allocated[i]) continue;
        bool duplicate = false;
        for (size_t j = 0; j < i; ++j) {
            if (allocated[j] == allocated[i]) {
                duplicate = true;
                break;
            }
        }
        if (!duplicate) FreeContextBuffer(allocated[i]);
    }
    if (!initial && input && input_len > 0 &&
        in_buf[1].BufferType == SECBUFFER_EXTRA &&
        in_buf[1].cbBuffer > 0) {
        if (in_buf[1].cbBuffer <= input_len) {
            if (out_extra) *out_extra = (size_t)in_buf[1].cbBuffer;
        } else {
            return SEC_E_INVALID_TOKEN;
        }
    }
    return status;
}

static int32_t schannel_query_stream_sizes(
    keel_tls_schannel_session_t* session) {
    SecPkgContext_StreamSizes sizes;
    memset(&sizes, 0, sizeof(sizes));
    if (QueryContextAttributesW(
            &session->ctxt, SECPKG_ATTR_STREAM_SIZES, &sizes) != SEC_E_OK ||
        sizes.cbMaximumMessage == 0) {
        return KEEL_TLS_SANSIO_ERR_PROTOCOL;
    }
    session->stream_sizes = sizes;
    session->stream_sizes_valid = true;
    return KEEL_TLS_SANSIO_OK;
}

static int32_t schannel_query_protocol_version(
    keel_tls_schannel_session_t* session) {
    SecPkgContext_ConnectionInfo info;
    memset(&info, 0, sizeof(info));
    if (QueryContextAttributesW(
            &session->ctxt, SECPKG_ATTR_CONNECTION_INFO, &info) != SEC_E_OK) {
        return KEEL_TLS_SANSIO_ERR_PROTOCOL;
    }
    const int32_t version =
        keel_tls_schannel_version_from_mask(info.dwProtocol);
    if (version == KEEL_TLS_SANSIO_VER_UNKNOWN) {
        return KEEL_TLS_SANSIO_ERR_PROTOCOL;
    }
    if (session->ctx->min_version == KEEL_TLS_SANSIO_VER_1_3 &&
        version != KEEL_TLS_SANSIO_VER_1_3) {
        return KEEL_TLS_SANSIO_ERR_PROTOCOL;
    }
    session->protocol_version = version;
    return KEEL_TLS_SANSIO_OK;
}

static int32_t schannel_query_alpn(
    keel_tls_schannel_session_t* session) {
    if (session->ctx->alpn_len == 0) return KEEL_TLS_SANSIO_OK;
    SecPkgContext_ApplicationProtocol alpn;
    memset(&alpn, 0, sizeof(alpn));
    if (QueryContextAttributesW(
            &session->ctxt, SECPKG_ATTR_APPLICATION_PROTOCOL,
            &alpn) != SEC_E_OK) {
        return KEEL_TLS_SANSIO_ERR_PROTOCOL;
    }
    if (alpn.ProtoNegoStatus ==
        SecApplicationProtocolNegotiationStatus_None) {
        return KEEL_TLS_SANSIO_OK;
    }
    if (alpn.ProtoNegoStatus !=
            SecApplicationProtocolNegotiationStatus_Success ||
        alpn.ProtoNegoExt !=
            SecApplicationProtocolNegotiationExt_ALPN ||
        alpn.ProtocolIdSize == 0 ||
        keel_tls_schannel_alpn_selected_valid(
            session->ctx->alpn, session->ctx->alpn_len,
            alpn.ProtocolId, alpn.ProtocolIdSize) != 1) {
        return KEEL_TLS_SANSIO_ERR_PROTOCOL;
    }
    if (session->alpn_selected_len > 0 &&
        (session->alpn_selected_len != (size_t)alpn.ProtocolIdSize ||
         memcmp(session->alpn_selected, alpn.ProtocolId,
                alpn.ProtocolIdSize) != 0)) {
        return KEEL_TLS_SANSIO_ERR_PROTOCOL;
    }
    memcpy(session->alpn_selected, alpn.ProtocolId, alpn.ProtocolIdSize);
    session->alpn_selected_len = alpn.ProtocolIdSize;
    return KEEL_TLS_SANSIO_OK;
}

static int32_t schannel_verify_peer(
    keel_tls_schannel_session_t* session) {
    if (!session->ctx->verify_peer) return KEEL_TLS_SANSIO_OK;
    PCCERT_CONTEXT cert = NULL;
    if (QueryContextAttributesW(
            &session->ctxt, SECPKG_ATTR_REMOTE_CERT_CONTEXT,
            &cert) != SEC_E_OK || !cert) {
        if (cert) CertFreeCertificateContext(cert);
        return KEEL_TLS_SANSIO_ERR_VERIFY;
    }
    if ((cert->dwCertEncodingType & X509_ASN_ENCODING) == 0 ||
        !cert->pbCertEncoded || cert->cbCertEncoded == 0 ||
        !session->target_name) {
        CertFreeCertificateContext(cert);
        return KEEL_TLS_SANSIO_ERR_VERIFY;
    }

    HCERTCHAINENGINE engine = NULL;
    if (session->ctx->custom_trust) {
        schannel_chain_engine_config_t engine_config;
        memset(&engine_config, 0, sizeof(engine_config));
        engine_config.cbSize = (DWORD)sizeof(engine_config);
        engine_config.hExclusiveRoot = session->ctx->ca_store;
        engine_config.dwFlags =
            CERT_CHAIN_CACHE_ONLY_URL_RETRIEVAL |
            CERT_CHAIN_DISABLE_AIA;
        engine_config.dwUrlRetrievalTimeout = 1;
        if (!CertCreateCertificateChainEngine(
                (CERT_CHAIN_ENGINE_CONFIG*)&engine_config, &engine)) {
            CertFreeCertificateContext(cert);
            return KEEL_TLS_SANSIO_ERR_VERIFY;
        }
    }

    CERT_CHAIN_PARA chain_para;
    memset(&chain_para, 0, sizeof(chain_para));
    chain_para.cbSize = sizeof(chain_para);
    LPSTR server_auth = (LPSTR)szOID_PKIX_KP_SERVER_AUTH;
    chain_para.RequestedUsage.dwType = USAGE_MATCH_TYPE_AND;
    chain_para.RequestedUsage.Usage.cUsageIdentifier = 1;
    chain_para.RequestedUsage.Usage.rgpszUsageIdentifier = &server_auth;

    /*
     * Strict Sans-IO trust policy: AIA and root updates are cache-only and
     * disabled, and online revocation checks are not requested. Chain,
     * validity, server-auth usage, and hostname are enforced by the SSL
     * policy below with no ignore flags.
     */
    const DWORD chain_flags =
        CERT_CHAIN_CACHE_END_CERT |
        CERT_CHAIN_CACHE_ONLY_URL_RETRIEVAL |
        CERT_CHAIN_DISABLE_AUTH_ROOT_AUTO_UPDATE |
        CERT_CHAIN_DISABLE_AIA;
    PCCERT_CHAIN_CONTEXT chain = NULL;
    const BOOL got_chain = CertGetCertificateChain(
        engine, cert, NULL, cert->hCertStore, &chain_para,
        chain_flags, NULL, &chain);
    bool verified = got_chain && chain && chain->cChain > 0 &&
                    chain->rgpChain && chain->rgpChain[0] &&
                    chain->rgpChain[0]->cElement > 0;
    if (verified) {
        const DWORD trust_errors = chain->TrustStatus.dwErrorStatus &
            ~(DWORD)CERT_TRUST_IS_NOT_TIME_NESTED;
        if (trust_errors != 0) verified = false;
    }
    if (verified) {
        SSL_EXTRA_CERT_CHAIN_POLICY_PARA ssl_extra;
        memset(&ssl_extra, 0, sizeof(ssl_extra));
        ssl_extra.cbStruct = sizeof(ssl_extra);
        ssl_extra.dwAuthType = AUTHTYPE_SERVER;
        ssl_extra.fdwChecks = 0;
        ssl_extra.pwszServerName = session->target_name;
        CERT_CHAIN_POLICY_PARA policy;
        memset(&policy, 0, sizeof(policy));
        policy.cbSize = sizeof(policy);
        policy.dwFlags = 0;
        policy.pvExtraPolicyPara = &ssl_extra;
        CERT_CHAIN_POLICY_STATUS policy_status;
        memset(&policy_status, 0, sizeof(policy_status));
        policy_status.cbSize = sizeof(policy_status);
        const BOOL policy_ok = CertVerifyCertificateChainPolicy(
            CERT_CHAIN_POLICY_SSL, chain, &policy, &policy_status);
        if (!policy_ok || policy_status.dwError != 0) verified = false;
    }
    if (chain) CertFreeCertificateChain(chain);
    if (engine) CertFreeCertificateChainEngine(engine);
    if (!verified) {
        CertFreeCertificateContext(cert);
        return KEEL_TLS_SANSIO_ERR_VERIFY;
    }
    if (session->peer_cert) CertFreeCertificateContext(session->peer_cert);
    session->peer_cert = cert;
    session->peer_verified = true;
    return KEEL_TLS_SANSIO_OK;
}

static int32_t schannel_query_metadata(
    keel_tls_schannel_session_t* session) {
    int32_t rc = schannel_query_stream_sizes(session);
    if (rc != KEEL_TLS_SANSIO_OK) return rc;
    rc = schannel_query_protocol_version(session);
    if (rc != KEEL_TLS_SANSIO_OK) return rc;
    return schannel_query_alpn(session);
}

static int32_t schannel_complete_handshake(
    keel_tls_schannel_session_t* session) {
    int32_t rc = schannel_verify_peer(session);
    if (rc != KEEL_TLS_SANSIO_OK) return rc;
    rc = schannel_query_metadata(session);
    if (rc != KEEL_TLS_SANSIO_OK) return rc;
    session->handshake_pending_complete = true;
    if (schannel_out_pending(session) > 0) {
        return KEEL_TLS_SANSIO_WANT_WRITE;
    }
    session->handshake_pending_complete = false;
    session->handshake_done = true;
    session->state = keel_tls_schannel_transition(
        session->state, KEEL_TLS_SCHANNEL_EVENT_HANDSHAKE_COMPLETE);
    return KEEL_TLS_SANSIO_COMPLETE;
}

int32_t keel_tls_schannel_step_handshake(
    keel_tls_schannel_session_t* session) {
    if (!session) return KEEL_TLS_SANSIO_ERR_INVALID_ARG;
    if (session->failed) return KEEL_TLS_SANSIO_ERR_STATE;
    if (session->handshake_done) return KEEL_TLS_SANSIO_COMPLETE;
    if (session->state == KEEL_TLS_SCHANNEL_STATE_CLOSED) {
        return KEEL_TLS_SANSIO_ERR_STATE;
    }
    if (schannel_out_pending(session) > 0) {
        return KEEL_TLS_SANSIO_WANT_WRITE;
    }
    if (session->handshake_pending_complete) {
        session->handshake_pending_complete = false;
        session->handshake_done = true;
        session->state = keel_tls_schannel_transition(
            session->state, KEEL_TLS_SCHANNEL_EVENT_HANDSHAKE_COMPLETE);
        return KEEL_TLS_SANSIO_COMPLETE;
    }
    if (!session->handshake_started) {
        session->state = keel_tls_schannel_transition(
            session->state, KEEL_TLS_SCHANNEL_EVENT_START);
        session->handshake_started = true;
        size_t extra = 0;
        bool oom = false;
        const SECURITY_STATUS status = schannel_isc(
            session, true, NULL, 0,
            session->alpn_encoded_len > 0, &extra, &oom);
        (void)extra;
        if (oom) return schannel_fail(session, KEEL_TLS_SANSIO_ERR_OOM);
        if (status != SEC_I_CONTINUE_NEEDED && status != SEC_E_OK) {
            return schannel_fail(
                session, schannel_error_for_status(status));
        }
        if (schannel_out_pending(session) > 0) {
            return KEEL_TLS_SANSIO_WANT_WRITE;
        }
        if (status == SEC_E_OK) {
            const int32_t rc = schannel_complete_handshake(session);
            if (rc < 0) return schannel_fail(session, rc);
            return rc;
        }
    }
    for (;;) {
        if (schannel_out_pending(session) > 0) {
            return KEEL_TLS_SANSIO_WANT_WRITE;
        }
        if (session->in_len == 0) return KEEL_TLS_SANSIO_WANT_READ;
        const size_t input_len = session->in_len;
        size_t extra = 0;
        bool oom = false;
        const SECURITY_STATUS status = schannel_isc(
            session, false, session->in_buf, input_len,
            false, &extra, &oom);
        if (oom) return schannel_fail(session, KEEL_TLS_SANSIO_ERR_OOM);
        if (status != SEC_E_INCOMPLETE_MESSAGE) {
            if (extra > input_len) {
                return schannel_fail(session, KEEL_TLS_SANSIO_ERR_PROTOCOL);
            }
            session->in_len = keel_tls_schannel_compact_extra(
                session->in_buf, input_len, extra);
        }
        if (status == SEC_E_INCOMPLETE_MESSAGE) {
            return KEEL_TLS_SANSIO_WANT_READ;
        }
        if (status == SEC_I_CONTINUE_NEEDED) {
            if (schannel_out_pending(session) > 0) {
                return KEEL_TLS_SANSIO_WANT_WRITE;
            }
            if (session->in_len > 0) {
                if (session->in_len == input_len) {
                    return schannel_fail(
                        session, KEEL_TLS_SANSIO_ERR_PROTOCOL);
                }
                continue;
            }
            return KEEL_TLS_SANSIO_WANT_READ;
        }
        if (status == SEC_E_OK) {
            const int32_t rc = schannel_complete_handshake(session);
            if (rc < 0) return schannel_fail(session, rc);
            return rc;
        }
        return schannel_fail(
            session, schannel_error_for_status(status));
    }
}

static int32_t schannel_decrypt_once(
    keel_tls_schannel_session_t* session, int32_t* out_outcome) {
    if (!session->stream_sizes_valid) {
        const int32_t rc = schannel_query_stream_sizes(session);
        if (rc != KEEL_TLS_SANSIO_OK) return rc;
    }
    if (session->in_len == 0) {
        *out_outcome = SCHANNEL_DECRYPT_INCOMPLETE;
        return KEEL_TLS_SANSIO_OK;
    }
    if (session->in_len > ULONG_MAX) return KEEL_TLS_SANSIO_ERR_PROTOCOL;
    const size_t old_len = session->in_len;
    SecBuffer bufs[4];
    bufs[0] = schannel_make_buffer(
        SECBUFFER_DATA, session->in_buf, old_len);
    bufs[1] = schannel_make_buffer(SECBUFFER_EMPTY, NULL, 0);
    bufs[2] = schannel_make_buffer(SECBUFFER_EMPTY, NULL, 0);
    bufs[3] = schannel_make_buffer(SECBUFFER_EMPTY, NULL, 0);
    SecBufferDesc desc = schannel_make_desc(bufs, 4);
    const SECURITY_STATUS status = DecryptMessage(
        &session->ctxt, &desc, 0, NULL);
    if (status == SEC_E_INCOMPLETE_MESSAGE) {
        *out_outcome = SCHANNEL_DECRYPT_INCOMPLETE;
        return KEEL_TLS_SANSIO_OK;
    }
    if (status != SEC_E_OK && status != SEC_I_CONTEXT_EXPIRED &&
        status != SEC_I_RENEGOTIATE) {
        return KEEL_TLS_SANSIO_ERR_PROTOCOL;
    }
    size_t extra = 0;
    for (size_t i = 0; i < 4; ++i) {
        if (bufs[i].BufferType == SECBUFFER_DATA && bufs[i].cbBuffer > 0) {
            if (!bufs[i].pvBuffer ||
                !schannel_plain_append(
                    session, bufs[i].pvBuffer, bufs[i].cbBuffer)) {
                return KEEL_TLS_SANSIO_ERR_OOM;
            }
        } else if (bufs[i].BufferType == SECBUFFER_EXTRA) {
            extra = (size_t)bufs[i].cbBuffer;
        }
    }
    if (extra >= old_len) return KEEL_TLS_SANSIO_ERR_PROTOCOL;
    session->in_len = keel_tls_schannel_compact_extra(
        session->in_buf, old_len, extra);
    if (status == SEC_I_CONTEXT_EXPIRED) {
        *out_outcome = SCHANNEL_DECRYPT_CLOSED;
        return KEEL_TLS_SANSIO_OK;
    }
    if (status == SEC_I_RENEGOTIATE) {
        *out_outcome = SCHANNEL_DECRYPT_RENEGOTIATE;
        return KEEL_TLS_SANSIO_OK;
    }
    *out_outcome = SCHANNEL_DECRYPT_DATA;
    return KEEL_TLS_SANSIO_OK;
}

static int32_t schannel_drive_renegotiation(
    keel_tls_schannel_session_t* session) {
    if (!session->renegotiating) return KEEL_TLS_SANSIO_OK;
    for (;;) {
        if (schannel_out_pending(session) > 0) {
            return KEEL_TLS_SANSIO_WANT_WRITE;
        }
        if (session->in_len == 0) return KEEL_TLS_SANSIO_WANT_READ;
        const size_t input_len = session->in_len;
        size_t extra = 0;
        bool oom = false;
        const SECURITY_STATUS status = schannel_isc(
            session, false, session->in_buf, input_len,
            false, &extra, &oom);
        if (oom) return schannel_fail(session, KEEL_TLS_SANSIO_ERR_OOM);
        if (status != SEC_E_INCOMPLETE_MESSAGE) {
            if (extra > input_len) {
                return schannel_fail(session, KEEL_TLS_SANSIO_ERR_PROTOCOL);
            }
            session->in_len = keel_tls_schannel_compact_extra(
                session->in_buf, input_len, extra);
        }
        if (status == SEC_E_INCOMPLETE_MESSAGE) {
            return KEEL_TLS_SANSIO_WANT_READ;
        }
        if (status == SEC_I_CONTINUE_NEEDED) {
            if (schannel_out_pending(session) > 0) {
                return KEEL_TLS_SANSIO_WANT_WRITE;
            }
            if (session->in_len > 0) {
                if (session->in_len == input_len) {
                    return schannel_fail(
                        session, KEEL_TLS_SANSIO_ERR_PROTOCOL);
                }
                continue;
            }
            return KEEL_TLS_SANSIO_WANT_READ;
        }
        if (status == SEC_E_OK) {
            int32_t rc = schannel_verify_peer(session);
            if (rc != KEEL_TLS_SANSIO_OK) {
                return schannel_fail(session, rc);
            }
            rc = schannel_query_metadata(session);
            if (rc != KEEL_TLS_SANSIO_OK) {
                return schannel_fail(session, rc);
            }
            session->renegotiating = false;
            if (schannel_out_pending(session) > 0) {
                return KEEL_TLS_SANSIO_WANT_WRITE;
            }
            return KEEL_TLS_SANSIO_OK;
        }
        return schannel_fail(
            session, schannel_error_for_status(status));
    }
}

int64_t keel_tls_schannel_feed_ciphertext(
    keel_tls_schannel_session_t* session,
    const uint8_t* data, size_t len) {
    if (!session || (!data && len > 0)) {
        return KEEL_TLS_SANSIO_ERR_INVALID_ARG;
    }
    if (session->failed) return KEEL_TLS_SANSIO_ERR_STATE;
    if (len == 0) return 0;
    if (len > (size_t)INT64_MAX) return KEEL_TLS_SANSIO_ERR_OOM;
    if (!schannel_in_append(session, data, len)) {
        return KEEL_TLS_SANSIO_ERR_OOM;
    }
    return (int64_t)len;
}

int64_t keel_tls_schannel_drain_ciphertext(
    keel_tls_schannel_session_t* session,
    uint8_t* out, size_t cap) {
    if (!session || (!out && cap > 0)) {
        return KEEL_TLS_SANSIO_ERR_INVALID_ARG;
    }
    const size_t pending = schannel_out_pending(session);
    if (!out && cap == 0) {
        return pending <= (size_t)INT64_MAX
            ? (int64_t)pending : KEEL_TLS_SANSIO_ERR_OOM;
    }
    if (pending == 0 || cap == 0) return 0;
    const size_t count = pending < cap ? pending : cap;
    memcpy(out, session->out_buf + session->out_off, count);
    session->out_off += count;
    if (session->out_off == session->out_len) {
        session->out_off = 0;
        session->out_len = 0;
    }
    return (int64_t)count;
}

int64_t keel_tls_schannel_read_plaintext(
    keel_tls_schannel_session_t* session,
    uint8_t* out, size_t cap,
    int32_t* out_status) {
    if (!session || (!out && cap > 0)) {
        schannel_set_out_err(out_status, KEEL_TLS_SANSIO_ERR_INVALID_ARG);
        return KEEL_TLS_SANSIO_ERR_INVALID_ARG;
    }
    if (session->failed) {
        schannel_set_out_err(out_status, KEEL_TLS_SANSIO_ERR_STATE);
        return KEEL_TLS_SANSIO_ERR_STATE;
    }
    if (cap == 0) {
        schannel_set_out_err(out_status, KEEL_TLS_SANSIO_OK);
        return 0;
    }
    if (!session->handshake_done) {
        schannel_set_out_err(out_status, KEEL_TLS_SANSIO_ERR_STATE);
        return KEEL_TLS_SANSIO_ERR_STATE;
    }
    size_t count = schannel_plain_take(session, out, cap);
    if (count > 0) {
        schannel_set_out_err(out_status, KEEL_TLS_SANSIO_OK);
        return (int64_t)count;
    }
    if (schannel_out_pending(session) > 0) {
        schannel_set_out_err(out_status, KEEL_TLS_SANSIO_WANT_WRITE);
        return 0;
    }
    if (session->state == KEEL_TLS_SCHANNEL_STATE_CLOSED) {
        schannel_set_out_err(out_status, KEEL_TLS_SANSIO_EOF);
        return 0;
    }
    if (session->renegotiating) {
        const int32_t rc = schannel_drive_renegotiation(session);
        if (rc == KEEL_TLS_SANSIO_WANT_WRITE ||
            rc == KEEL_TLS_SANSIO_WANT_READ) {
            schannel_set_out_err(out_status, rc);
            return 0;
        }
        if (rc < 0) {
            schannel_set_out_err(out_status, rc);
            return rc;
        }
    }
    for (;;) {
        if (schannel_out_pending(session) > 0) {
            schannel_set_out_err(out_status, KEEL_TLS_SANSIO_WANT_WRITE);
            return 0;
        }
        if (session->in_len == 0) {
            schannel_set_out_err(out_status, session->peer_closed
                ? KEEL_TLS_SANSIO_EOF : KEEL_TLS_SANSIO_WANT_READ);
            return 0;
        }
        int32_t outcome = SCHANNEL_DECRYPT_INCOMPLETE;
        const int32_t rc = schannel_decrypt_once(session, &outcome);
        if (rc != KEEL_TLS_SANSIO_OK) {
            schannel_set_out_err(out_status, rc);
            return schannel_fail(session, rc);
        }
        if (outcome == SCHANNEL_DECRYPT_INCOMPLETE) {
            schannel_set_out_err(out_status, KEEL_TLS_SANSIO_WANT_READ);
            return 0;
        }
        if (outcome == SCHANNEL_DECRYPT_CLOSED) {
            session->peer_closed = true;
            if (session->state == KEEL_TLS_SCHANNEL_STATE_OPEN) {
                session->state = keel_tls_schannel_transition(
                    session->state, KEEL_TLS_SCHANNEL_EVENT_CLOSE);
            }
            if (session->shutdown_sent) {
                session->state = keel_tls_schannel_transition(
                    session->state, KEEL_TLS_SCHANNEL_EVENT_CLOSED);
            }
        } else if (outcome == SCHANNEL_DECRYPT_RENEGOTIATE) {
            session->renegotiating = true;
        }
        count = schannel_plain_take(session, out, cap);
        if (count > 0) {
            schannel_set_out_err(out_status, KEEL_TLS_SANSIO_OK);
            return (int64_t)count;
        }
        if (outcome == SCHANNEL_DECRYPT_RENEGOTIATE) {
            const int32_t rrc = schannel_drive_renegotiation(session);
            if (rrc == KEEL_TLS_SANSIO_WANT_WRITE ||
                rrc == KEEL_TLS_SANSIO_WANT_READ) {
                schannel_set_out_err(out_status, rrc);
                return 0;
            }
            if (rrc < 0) {
                schannel_set_out_err(out_status, rrc);
                return rrc;
            }
            continue;
        }
        if (session->peer_closed) {
            schannel_set_out_err(out_status, KEEL_TLS_SANSIO_EOF);
            return 0;
        }
    }
}

int64_t keel_tls_schannel_write_plaintext(
    keel_tls_schannel_session_t* session,
    const uint8_t* data, size_t len,
    int32_t* out_status) {
    if (!session || (!data && len > 0)) {
        schannel_set_out_err(out_status, KEEL_TLS_SANSIO_ERR_INVALID_ARG);
        return KEEL_TLS_SANSIO_ERR_INVALID_ARG;
    }
    if (session->failed) {
        schannel_set_out_err(out_status, KEEL_TLS_SANSIO_ERR_STATE);
        return KEEL_TLS_SANSIO_ERR_STATE;
    }
    if (len == 0) {
        schannel_set_out_err(out_status, KEEL_TLS_SANSIO_OK);
        return 0;
    }
    if (!session->handshake_done || session->peer_closed ||
        session->shutdown_sent ||
        session->state == KEEL_TLS_SCHANNEL_STATE_CLOSING ||
        session->state == KEEL_TLS_SCHANNEL_STATE_CLOSED) {
        schannel_set_out_err(out_status, KEEL_TLS_SANSIO_ERR_STATE);
        return KEEL_TLS_SANSIO_ERR_STATE;
    }
    if (session->renegotiating) {
        const int32_t rc = schannel_drive_renegotiation(session);
        if (rc == KEEL_TLS_SANSIO_WANT_WRITE ||
            rc == KEEL_TLS_SANSIO_WANT_READ) {
            schannel_set_out_err(out_status, rc);
            return 0;
        }
        if (rc < 0) {
            schannel_set_out_err(out_status, rc);
            return rc;
        }
    }
    if (!session->stream_sizes_valid) {
        const int32_t rc = schannel_query_stream_sizes(session);
        if (rc != KEEL_TLS_SANSIO_OK) {
            schannel_set_out_err(out_status, rc);
            return schannel_fail(session, rc);
        }
    }
    size_t chunk = len;
    if (chunk > (size_t)session->stream_sizes.cbMaximumMessage) {
        chunk = (size_t)session->stream_sizes.cbMaximumMessage;
    }
    if (chunk == 0) {
        schannel_set_out_err(out_status, KEEL_TLS_SANSIO_ERR_STATE);
        return KEEL_TLS_SANSIO_ERR_STATE;
    }
    const size_t header = (size_t)session->stream_sizes.cbHeader;
    const size_t trailer = (size_t)session->stream_sizes.cbTrailer;
    if (header > SIZE_MAX - chunk ||
        header + chunk > SIZE_MAX - trailer) {
        schannel_set_out_err(out_status, KEEL_TLS_SANSIO_ERR_OOM);
        return KEEL_TLS_SANSIO_ERR_OOM;
    }
    const size_t total = header + chunk + trailer;
    uint8_t* record = schannel_out_reserve_tail(session, total);
    if (!record) {
        schannel_set_out_err(out_status, KEEL_TLS_SANSIO_ERR_OOM);
        return KEEL_TLS_SANSIO_ERR_OOM;
    }
    SecBuffer bufs[4];
    bufs[0] = schannel_make_buffer(
        SECBUFFER_STREAM_HEADER, record, header);
    bufs[1] = schannel_make_buffer(
        SECBUFFER_DATA, record + header, chunk);
    bufs[2] = schannel_make_buffer(
        SECBUFFER_STREAM_TRAILER, record + header + chunk, trailer);
    bufs[3] = schannel_make_buffer(SECBUFFER_EMPTY, NULL, 0);
    memcpy(bufs[1].pvBuffer, data, chunk);
    SecBufferDesc desc = schannel_make_desc(bufs, 4);
    const SECURITY_STATUS status = EncryptMessage(
        &session->ctxt, 0, &desc, 0);
    if (status == SEC_I_RENEGOTIATE) {
        session->renegotiating = true;
        schannel_set_out_err(out_status, KEEL_TLS_SANSIO_WANT_READ);
        return 0;
    }
    if (status != SEC_E_OK) {
        const int32_t rc = status == SEC_E_CONTEXT_EXPIRED
            ? KEEL_TLS_SANSIO_ERR_STATE
            : KEEL_TLS_SANSIO_ERR_PROTOCOL;
        schannel_set_out_err(out_status, rc);
        return schannel_fail(session, rc);
    }
    const size_t produced =
        (size_t)bufs[0].cbBuffer +
        (size_t)bufs[1].cbBuffer +
        (size_t)bufs[2].cbBuffer;
    if (produced == 0 || produced > total) {
        schannel_set_out_err(out_status, KEEL_TLS_SANSIO_ERR_PROTOCOL);
        return schannel_fail(session, KEEL_TLS_SANSIO_ERR_PROTOCOL);
    }
    session->out_len += produced;
    schannel_set_out_err(out_status, KEEL_TLS_SANSIO_OK);
    return (int64_t)chunk;
}

static int32_t schannel_generate_close_notify(
    keel_tls_schannel_session_t* session) {
    DWORD control = SCHANNEL_SHUTDOWN;
    SecBuffer control_buf[1];
    control_buf[0] = schannel_make_buffer(
        SECBUFFER_TOKEN, &control, sizeof(control));
    SecBufferDesc control_desc = schannel_make_desc(control_buf, 1);
    if (ApplyControlToken(&session->ctxt, &control_desc) != SEC_E_OK) {
        return KEEL_TLS_SANSIO_ERR_PROTOCOL;
    }
    SecBuffer out_buf[2];
    out_buf[0] = schannel_make_buffer(SECBUFFER_TOKEN, NULL, 0);
    out_buf[1] = schannel_make_buffer(SECBUFFER_ALERT, NULL, 0);
    SecBufferDesc out_desc = schannel_make_desc(out_buf, 2);
    ULONG attributes = 0;
    TimeStamp expiry;
    const SECURITY_STATUS status = InitializeSecurityContextW(
        &session->ctx->cred, &session->ctxt, session->target_name,
        SCHANNEL_REQUEST_FLAGS, 0, 0, NULL, 0, &session->ctxt,
        &out_desc, &attributes, &expiry);
    bool oom = false;
    void* allocated[2] = {out_buf[0].pvBuffer, out_buf[1].pvBuffer};
    for (size_t i = 0; i < 2; ++i) {
        if (out_buf[i].pvBuffer && out_buf[i].cbBuffer > 0 &&
            !schannel_out_append(
                session, out_buf[i].pvBuffer, out_buf[i].cbBuffer)) {
            oom = true;
        }
    }
    for (size_t i = 0; i < 2; ++i) {
        if (!allocated[i]) continue;
        bool duplicate = false;
        for (size_t j = 0; j < i; ++j) {
            if (allocated[j] == allocated[i]) {
                duplicate = true;
                break;
            }
        }
        if (!duplicate) FreeContextBuffer(allocated[i]);
    }
    if (oom) return KEEL_TLS_SANSIO_ERR_OOM;
    if (status != SEC_E_OK && status != SEC_I_CONTEXT_EXPIRED) {
        return KEEL_TLS_SANSIO_ERR_PROTOCOL;
    }
    session->shutdown_sent = true;
    session->state = keel_tls_schannel_transition(
        session->state, KEEL_TLS_SCHANNEL_EVENT_CLOSE);
    return KEEL_TLS_SANSIO_OK;
}

int32_t keel_tls_schannel_shutdown(
    keel_tls_schannel_session_t* session) {
    if (!session) return KEEL_TLS_SANSIO_ERR_INVALID_ARG;
    if (session->failed || !session->handshake_done) {
        return KEEL_TLS_SANSIO_ERR_STATE;
    }
    if (session->state == KEEL_TLS_SCHANNEL_STATE_CLOSED) {
        return KEEL_TLS_SANSIO_COMPLETE;
    }
    if (session->renegotiating) {
        return schannel_fail(session, KEEL_TLS_SANSIO_ERR_PROTOCOL);
    }
    if (schannel_out_pending(session) > 0) {
        return KEEL_TLS_SANSIO_WANT_WRITE;
    }
    if (!session->shutdown_sent) {
        const int32_t rc = schannel_generate_close_notify(session);
        if (rc != KEEL_TLS_SANSIO_OK) {
            return schannel_fail(session, rc);
        }
        if (schannel_out_pending(session) > 0) {
            return KEEL_TLS_SANSIO_WANT_WRITE;
        }
    }
    if (session->peer_closed) {
        session->state = keel_tls_schannel_transition(
            session->state, KEEL_TLS_SCHANNEL_EVENT_CLOSED);
        return KEEL_TLS_SANSIO_COMPLETE;
    }
    while (session->in_len > 0) {
        int32_t outcome = SCHANNEL_DECRYPT_INCOMPLETE;
        const int32_t rc = schannel_decrypt_once(session, &outcome);
        if (rc != KEEL_TLS_SANSIO_OK) {
            return schannel_fail(session, rc);
        }
        if (outcome == SCHANNEL_DECRYPT_INCOMPLETE) {
            return KEEL_TLS_SANSIO_WANT_READ;
        }
        if (outcome == SCHANNEL_DECRYPT_RENEGOTIATE) {
            return schannel_fail(session, KEEL_TLS_SANSIO_ERR_PROTOCOL);
        }
        if (outcome == SCHANNEL_DECRYPT_CLOSED) {
            session->peer_closed = true;
            session->state = keel_tls_schannel_transition(
                session->state, KEEL_TLS_SCHANNEL_EVENT_CLOSED);
            return KEEL_TLS_SANSIO_COMPLETE;
        }
    }
    return KEEL_TLS_SANSIO_WANT_READ;
}

int32_t keel_tls_schannel_is_handshake_complete(
    const keel_tls_schannel_session_t* session) {
    if (!session) return KEEL_TLS_SANSIO_ERR_INVALID_ARG;
    return session->handshake_done ? 1 : 0;
}

int32_t keel_tls_schannel_protocol_version(
    const keel_tls_schannel_session_t* session) {
    if (!session) return KEEL_TLS_SANSIO_ERR_INVALID_ARG;
    return session->protocol_version;
}

int64_t keel_tls_schannel_selected_alpn(
    const keel_tls_schannel_session_t* session,
    uint8_t* out, size_t cap) {
    if (!session || (!out && cap > 0)) {
        return KEEL_TLS_SANSIO_ERR_INVALID_ARG;
    }
    if (!out && cap == 0) {
        return (int64_t)session->alpn_selected_len;
    }
    if (cap < session->alpn_selected_len) {
        return KEEL_TLS_SANSIO_ERR_INVALID_ARG;
    }
    if (session->alpn_selected_len > 0) {
        memcpy(out, session->alpn_selected, session->alpn_selected_len);
    }
    return (int64_t)session->alpn_selected_len;
}

int64_t keel_tls_schannel_peer_cn(
    const keel_tls_schannel_session_t* session,
    char* out, int64_t capacity) {
    if (!session || capacity < 0 ||
        (uint64_t)capacity > (uint64_t)SIZE_MAX ||
        (!out && capacity != 0) || (out && capacity == 0)) {
        return KEEL_TLS_SANSIO_ERR_INVALID_ARG;
    }
    if (session->failed || !session->peer_verified ||
        !session->peer_cert) {
        return KEEL_TLS_SANSIO_ERR_VERIFY;
    }
    DWORD chars = CertGetNameStringW(
        session->peer_cert, CERT_NAME_ATTR_TYPE, 0,
        (void*)szOID_COMMON_NAME, NULL, 0);
    if (chars <= 1) return 0;
    wchar_t* name = (wchar_t*)malloc(
        (size_t)chars * sizeof(wchar_t));
    if (!name) return KEEL_TLS_SANSIO_ERR_OOM;
    if (CertGetNameStringW(
            session->peer_cert, CERT_NAME_ATTR_TYPE, 0,
            (void*)szOID_COMMON_NAME, name, chars) != chars ||
        name[chars - 1] != L'\0' || chars - 1 > (DWORD)INT_MAX) {
        free(name);
        return 0;
    }
    const int wide_len = (int)(chars - 1);
    const int utf8_len = WideCharToMultiByte(
        CP_UTF8, WC_ERR_INVALID_CHARS, name, wide_len,
        NULL, 0, NULL, NULL);
    if (utf8_len <= 0) {
        free(name);
        return 0;
    }
    char* utf8 = (char*)malloc((size_t)utf8_len + 1);
    if (!utf8) {
        free(name);
        return KEEL_TLS_SANSIO_ERR_OOM;
    }
    const int written = WideCharToMultiByte(
        CP_UTF8, WC_ERR_INVALID_CHARS, name, wide_len,
        utf8, utf8_len, NULL, NULL);
    free(name);
    if (written != utf8_len ||
        memchr(utf8, 0, (size_t)utf8_len) != NULL) {
        free(utf8);
        return 0;
    }
    utf8[utf8_len] = '\0';
    if (!out) {
        free(utf8);
        return (int64_t)utf8_len;
    }
    if ((uint64_t)capacity <= (uint64_t)utf8_len) {
        free(utf8);
        return KEEL_TLS_SANSIO_ERR_INVALID_ARG;
    }
    memcpy(out, utf8, (size_t)utf8_len + 1);
    free(utf8);
    return (int64_t)utf8_len;
}

#else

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

#endif
