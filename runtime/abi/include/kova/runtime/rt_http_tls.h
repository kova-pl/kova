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
    KEEL_HTTP_CANCELED = -10, /* -8 and -9 are TLS step pending statuses. */
};

/* Creates a serialized, owning connection with an opaque, non-reused ID.
 * Destroy removes the ID before freeing storage; stale IDs fail lookup.
 * With tls > 0 the TLS stream already owns fd. On allocation failure the
 * input stream is closed. */
int64_t keel_http_wire_open(int64_t fd, int64_t tls, const char* host);
/* The checked form returns a negative KEEL_HTTP_* error code. */
int64_t keel_http_wire_try_open(int64_t fd, int64_t tls, const char* host);
void keel_http_wire_disconnect(int64_t handle);
void keel_http_wire_destroy(int64_t handle);
int64_t keel_http_wire_tcp_writer(int64_t handle);
const char* keel_http_wire_host(int64_t handle);
int64_t keel_http_wire_flags(int64_t handle);
void keel_http_wire_set_flags(int64_t handle, int64_t flags);
/* One serialized body writer per exchange. State belongs to the wire, not the
 * caller's arena. Copies share a generation; starting another writer retires
 * earlier copies. take reserves payload bytes (0 only checks completion),
 * returning zero or KEEL_HTTP_MALFORMED/KEEL_HTTP_TOO_LARGE. finish returns 1
 * only on the first completion of the current writer. Closed or destroyed
 * wires reject take and make finish a no-op. No extra allocation. */
uint64_t keel_http_wire_writer_begin(int64_t handle, int64_t limit);
int32_t keel_http_wire_writer_take(int64_t handle, uint64_t generation, int64_t size);
int32_t keel_http_wire_writer_finish(int64_t handle, uint64_t generation);
int32_t keel_http_wire_error(int64_t handle);
int32_t keel_http_wire_opened(int64_t handle);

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

/* One frame buffer for the pure-Kova HTTP/1.1 boundary scanner. The scanner
 * owns framing decisions; the transport owns buffering, pooling and deadlines.
 * The read calls return the buffered byte count, zero for clean EOF before a
 * frame, and a negative KEEL_HTTP_* error. The address is borrowed until
 * the next read, take, failure, or close on the handle. */
int64_t keel_http_wire_scan_begin(int64_t handle, int32_t track_progress, int64_t limit);
int64_t keel_http_wire_scan_next(int64_t handle, int32_t header, int64_t limit);
int64_t keel_http_wire_scan_data(int64_t handle);
const char* keel_http_wire_scan_take(int64_t handle, int64_t length);
/* Streaming body and chunk-line reads retain scan_begin's exchange deadline
 * and cumulative rate budget, including bytes already consumed by take. */
int64_t keel_http_wire_read_to_close(int64_t handle, int64_t max_bytes);
void keel_http_wire_scan_fail(int64_t handle, int32_t error);

/* Durations in monotonic nanoseconds. Zero disables the corresponding
 * configurable timeout. Idle bounds the wait for keep-alive traffic and
 * progress through the header and body.
 * The header budget starts with the initial read or the first byte of a later
 * request. It is never refreshed while reading that header. */
void keel_http_wire_timeouts(int64_t handle, uint64_t header_ns, uint64_t idle_ns);

int64_t keel_http_wire_send(int64_t handle, const char* wire, int64_t bytes);
int64_t keel_http_wire_send_parts(int64_t handle, const char* head, int64_t head_size,
                                  const char* body, int64_t body_size);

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

#ifdef __cplusplus
}
#endif
