#pragma once

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef enum {
    KEEL_TLS_OK = 0,
    KEEL_TLS_BACKEND_UNAVAILABLE = -1,
    KEEL_TLS_BAD_CONFIG = -2,
    KEEL_TLS_VERIFICATION_FAILED = -3,
    KEEL_TLS_HANDSHAKE_FAILED = -4,
    KEEL_TLS_IO_FAILED = -5,
    KEEL_TLS_CANCELED = -6,
    KEEL_TLS_TIMED_OUT = -7,
    KEEL_TLS_NO_COMMON_PROTOCOL = -8,
} keel_tls_status_t;

int32_t keel_tls_backend_status(void);

/* Upgrade a connected TCP socket. Only success transfers ownership of fd.
 * On failure the caller must close fd; handshake bytes may have been exchanged.
 * Empty or NULL ca_file uses the default trust sources. Deadlines are absolute
 * monotonic ns (zero means none), combined with the current cancellation scope. */
int64_t keel_tls_connect_fd(int64_t fd, const char* hostname, const char* ca_file,
                            uint64_t deadline_ns);
int64_t keel_tls_accept_fd(int64_t fd, const char* cert_file, const char* key_file,
                           uint64_t deadline_ns);

/* ALPN lists borrow a Bytes handle containing length-prefixed protocol names
 * through the handshake. An empty list disables ALPN. The server selects in
 * local preference order and rejects a present offer with no match. */
int64_t keel_tls_connect_fd_with_alpn(int64_t fd, const char* hostname, const char* ca_file,
                                     uint64_t deadline_ns, int64_t protocols);
int64_t keel_tls_accept_fd_with_alpn(int64_t fd, const char* cert_file, const char* key_file,
                                    uint64_t deadline_ns, int64_t protocols);
/* Copy the selected protocol to a Bytes handle. Returns its size, zero for
 * absent ALPN, or a negative status. */
int32_t keel_tls_get_alpn(int64_t handle, int64_t buffer);

/* Serialize all operations on a handle. I/O returns actual progress, or a
 * negative status. Read returns zero on close_notify or a zero-length request.
 * After a failed I/O operation, close the stream. */
int64_t keel_tls_write(int64_t handle, const char* data, int64_t length, uint64_t deadline_ns);
int64_t keel_tls_read(int64_t handle, char* data, int64_t length, uint64_t deadline_ns);
int64_t keel_tls_send_str(int64_t handle, const char* text, uint64_t deadline_ns);
int64_t keel_tls_send_buffer(int64_t handle, int64_t buffer, uint64_t deadline_ns);
int64_t keel_tls_recv_buffer(int64_t handle, int64_t buffer, uint64_t deadline_ns);
/* Send close_notify when possible and always release the owned socket. */
int32_t keel_tls_close(int64_t handle, uint64_t deadline_ns);

#ifdef __cplusplus
}
#endif
