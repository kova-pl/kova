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
    KEEL_TLS_WANT_READ = -8,
    KEEL_TLS_WANT_WRITE = -9,
} keel_tls_status_t;

typedef enum {
    KEEL_TLS_VERSION_1_2 = 0x0303,
    KEEL_TLS_VERSION_1_3 = 0x0304,
} keel_tls_version_t;

int32_t keel_tls_backend_status(void);

/* Upgrade a connected TCP socket. Only success transfers ownership of fd.
 * On failure the caller must close fd; handshake bytes may have been exchanged.
 * Empty or NULL ca_file uses the default trust sources. Deadlines are absolute
 * monotonic ns (zero means none), combined with the current cancellation scope.
 * These entry points use a TLS 1.2 minimum and authenticate the server only. */
int64_t keel_tls_connect_fd(int64_t fd, const char* hostname, const char* ca_file,
                            uint64_t deadline_ns);
int64_t keel_tls_accept_fd(int64_t fd, const char* cert_file, const char* key_file,
                           uint64_t deadline_ns);

/* Same socket ownership, trust and deadline rules. Pass a keel_tls_version_t
 * value for minimum_version. Pass NULL for both client credential paths to
 * omit them, or supply two nonempty paths. Certificate chains are leaf-first
 * PEM files and keys are unencrypted PEM files. Hostname or IP verification
 * is always enabled. With TLS 1.3, connect can complete before the server
 * accepts the client certificate. A rejection can surface on the next I/O. */
int64_t keel_tls_connect_fd_ex(int64_t fd, const char* hostname, const char* ca_file,
                               const char* cert_file, const char* key_file,
                               int32_t minimum_version, uint64_t deadline_ns);
/* A non-NULL client_ca_file must name a PEM trust bundle and requires a client
 * certificate verified using only that bundle as the trust source. NULL
 * disables client authentication. */
int64_t keel_tls_accept_fd_ex(int64_t fd, const char* cert_file, const char* key_file,
                              const char* client_ca_file, int32_t minimum_version,
                              uint64_t deadline_ns);

/* Read the verified leaf certificate's unique, nonempty subject common name as
 * UTF-8, using caller-owned storage. Returns its byte length excluding NUL, or
 * zero if the verified leaf has no usable common name. Use NULL and capacity
 * zero to query the length. For a copy, capacity must include room for NUL.
 * Returns KEEL_TLS_VERIFICATION_FAILED for an unverified peer or after a
 * failed I/O, and KEEL_TLS_BAD_CONFIG for invalid arguments or insufficient
 * space. No bytes are written unless a name is copied. Use only with a live,
 * serialized handle. */
int64_t keel_tls_peer_cn(int64_t handle, char* output, int64_t capacity);

/* Serialize all operations on a handle. I/O returns actual progress, or a
 * negative status. Read returns zero on close_notify or a zero-length request.
 * After a failed I/O operation, close the stream. */
int64_t keel_tls_write(int64_t handle, const char* data, int64_t length, uint64_t deadline_ns);
/* Like write, without waiting for socket readiness. On WANT_READ or WANT_WRITE,
 * wait for that event and retry with the same unwritten buffer. */
int64_t keel_tls_write_step(int64_t handle, const char* data, int64_t length, uint64_t deadline_ns);
int64_t keel_tls_read(int64_t handle, char* data, int64_t length, uint64_t deadline_ns);
/* Like read, without waiting for socket readiness. On WANT_READ or WANT_WRITE,
 * wait for that event and retry. No application bytes were copied. */
int64_t keel_tls_read_step(int64_t handle, char* data, int64_t length, uint64_t deadline_ns);
int64_t keel_tls_send_str(int64_t handle, const char* text, uint64_t deadline_ns);
int64_t keel_tls_send_buffer(int64_t handle, int64_t buffer, uint64_t deadline_ns);
int64_t keel_tls_recv_buffer(int64_t handle, int64_t buffer, uint64_t deadline_ns);
/* Send close_notify when possible and always release the owned socket. */
int32_t keel_tls_close(int64_t handle, uint64_t deadline_ns);
/* Exchange close_notify within the deadline and always release the socket. */
int32_t keel_tls_close_graceful(int64_t handle, uint64_t deadline_ns);

#ifdef __cplusplus
}
#endif
