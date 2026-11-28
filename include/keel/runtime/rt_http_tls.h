#pragma once

#include <stddef.h>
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
    KEEL_HTTP_OUT_OF_MEMORY = -7,
};

/* Creates a serialized, owning connection. With tls > 0 the TLS stream
 * already owns fd. On allocation failure the input stream is closed. */
int64_t keel_http_wire_open(int64_t fd, int64_t tls, const char* host);
/* The checked form returns a negative KEEL_HTTP_* error code. */
int64_t keel_http_wire_try_open(int64_t fd, int64_t tls, const char* host);
void keel_http_wire_disconnect(int64_t handle);
void keel_http_wire_destroy(int64_t handle);
int64_t keel_http_wire_tcp_writer(int64_t handle);
const char* keel_http_wire_host(int64_t handle);
int64_t keel_http_wire_flags(int64_t handle);
void keel_http_wire_set_flags(int64_t handle, int64_t flags);
int32_t keel_http_wire_error(int64_t handle);
int32_t keel_http_wire_opened(int64_t handle);
int32_t keel_http_wire_empty(const char* frame);

/* Keep-alive gates. wait_readable parks the connection without borrowing a
 * read buffer or allocating request memory. It returns 1 when bytes are
 * ready (including pipelined bytes already in the frame buffer), 0 on clean
 * shutdown, and an HTTP error for timeouts or transport failures. */
int32_t keel_http_wire_wait_readable(int64_t handle);

/* Introspection for memory tests. Idle wires keep capacity zero; a wire only
 * borrows a pooled read buffer once data is actually read. */
size_t keel_http_wire_struct_size(void);
int64_t keel_http_wire_buffer_capacity(int64_t handle);

typedef struct {
    size_t checked_out;
    size_t thread_cached;
    size_t global_cached;
    uint64_t total_allocated;
    uint64_t total_reused;
} keel_http_buf_pool_stats_t;

keel_http_buf_pool_stats_t keel_http_buf_pool_stats(void);

/* Durations in monotonic nanoseconds. Zero disables a timeout. Idle bounds
 * the wait for keep-alive traffic and body progress.
 * The header budget starts with the initial read or the first byte of a later
 * request. It is never refreshed while reading that header. */
void keel_http_wire_timeouts(int64_t handle, uint64_t header_ns, uint64_t idle_ns);

/* Reads one complete wire frame, including any chunk metadata, into the
 * current allocation context. Empty means clean EOF, NULL means error.
 * response is 0 for a request, 1 for a response, 2 for a HEAD response.
 * After a framing or I/O error discard the connection. */
const char* keel_http_wire_recv(int64_t handle, int64_t max_bytes, int32_t response);
const char* keel_http_wire_recv_tail(int64_t handle, int64_t max_bytes);
int64_t keel_http_wire_send(int64_t handle, const char* wire, int64_t bytes);
int64_t keel_http_wire_send_response(int64_t handle, int64_t status, const char* reason,
                                     const char* content_type, const char* body,
                                     int32_t keep_alive, int32_t head_only,
                                     const char* extra_headers, const char* allow);
int64_t keel_http_wire_send_response_bytes(int64_t handle, int64_t status, const char* reason,
                                           const char* content_type, const char* body, int64_t bytes,
                                           int32_t keep_alive, int32_t head_only,
                                           const char* extra_headers, const char* allow);

/* One owner of the controller; concurrent signal and queries are allowed.
 * Close the controller after accept/wait callers have returned. Outstanding
 * connections retain their own reference until their transport closes. */
int64_t keel_http_shutdown_open(void);
void keel_http_shutdown_close(int64_t shutdown);
void keel_http_shutdown_signal(int64_t shutdown, int64_t deadline_ns);
int64_t keel_http_shutdown_active(int64_t shutdown);
int32_t keel_http_shutdown_wait(int64_t shutdown);

/* On success returns the accepted peer token (0 means admission is closed).
 * The peer owns the socket until passed to wire_open_peer, which consumes it,
 * or peer_close. Only this API may accept from the managed listener. */
int64_t keel_http_shutdown_accept(int64_t shutdown, int64_t listener);
int64_t keel_http_peer_fd(int64_t peer);
void keel_http_peer_close(int64_t peer);
int64_t keel_http_wire_open_peer(int64_t peer, int64_t tls);

/* Claim a fully read request. Returns zero when shutdown won the race.
 * End the claim after the final response or by closing the transport. */
int32_t keel_http_wire_claim(int64_t wire);
int32_t keel_http_wire_can_keep_alive(int64_t wire);
int32_t keel_http_wire_complete(int64_t wire);

/* Counted primitives for the Keel chunk parser. The caller validates the
 * offsets against the original String length before making these calls. */
const char* keel_http_wire_slice(const char* text, int64_t start, int64_t end);
int64_t keel_http_wire_octet(const char* text, int64_t offset);
int64_t keel_http_wire_find_octet(const char* text, int64_t start, int64_t end, int32_t octet);
int32_t keel_http_wire_copy_chunk(int64_t buffer, int64_t at, const char* text, int64_t start, int64_t size);
const char* keel_http_wire_chunk_text(int64_t buffer, int64_t bytes);

/* Decode exactly one complete counted chunked body. Input and output must
 * be disjoint. An empty decoded body returns zero. */
int64_t keel_http_chunk_decode(const char* wire, int64_t bytes, char* out, int64_t capacity);

/* Encode one payload chunk and its terminating empty chunk. */
int64_t keel_http_chunk_encode(const char* data, int64_t bytes, char* out, int64_t capacity);

#ifdef __cplusplus
}
#endif
