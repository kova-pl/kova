#pragma once

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

enum {
    KEEL_HTTP_EOF = 0,
    KEEL_HTTP_MALFORMED = -1,
    KEEL_HTTP_INCOMPLETE = -2,
    KEEL_HTTP_TOO_LARGE = -3,
    KEEL_HTTP_TIMED_OUT = -4,
    KEEL_HTTP_IO_FAILED = -5,
    KEEL_HTTP_UNSUPPORTED_ENCODING = -6,
};

/* Creates a serialized, owning connection. With tls > 0 the TLS stream
 * already owns fd. On allocation failure the input stream is closed. */
int64_t keel_http_wire_open(int64_t fd, int64_t tls, const char* host);
void keel_http_wire_disconnect(int64_t handle);
void keel_http_wire_destroy(int64_t handle);
int64_t keel_http_wire_tcp_writer(int64_t handle);
const char* keel_http_wire_host(int64_t handle);
int64_t keel_http_wire_flags(int64_t handle);
void keel_http_wire_set_flags(int64_t handle, int64_t flags);
int32_t keel_http_wire_error(int64_t handle);
int32_t keel_http_wire_opened(int64_t handle);

/* Durations in monotonic nanoseconds. Zero disables a timeout. Idle bounds
 * the first byte and waits for body progress. The header budget starts with
 * the first byte and is never refreshed while reading that header. */
void keel_http_wire_timeouts(int64_t handle, uint64_t header_ns, uint64_t idle_ns);

/* Reads one complete wire frame, including any chunk metadata, into the
 * current allocation context. Empty means clean EOF, NULL means error.
 * response is 0 for a request, 1 for a response, 2 for a HEAD response.
 * After a framing or I/O error discard the connection. */
const char* keel_http_wire_recv(int64_t handle, int64_t max_bytes, int32_t response);
const char* keel_http_wire_recv_tail(int64_t handle, int64_t max_bytes);
int64_t keel_http_wire_send(int64_t handle, const char* wire, int64_t bytes);

/* Decode exactly one complete counted chunked body. Input and output must
 * be disjoint. An empty decoded body returns zero. */
int64_t keel_http_chunk_decode(const char* wire, int64_t bytes, char* out, int64_t capacity);

/* Encode one payload chunk and its terminating empty chunk. */
int64_t keel_http_chunk_encode(const char* data, int64_t bytes, char* out, int64_t capacity);

#ifdef __cplusplus
}
#endif
