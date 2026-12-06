#pragma once

#include "keel/runtime/rt_conc.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef enum {
    KEEL_IO_OK = 0,
    KEEL_IO_EOF = 1,
    KEEL_IO_CLOSED = 2,
    KEEL_IO_LIMIT_EXCEEDED = 3,
    KEEL_IO_CANCELED = 4,
    KEEL_IO_PERMISSION_DENIED = 5,
    KEEL_IO_NOT_FOUND = 6,
    KEEL_IO_READ_ONLY = 7,
    KEEL_IO_INVALID_PATH = 8,
    KEEL_IO_WOULD_BLOCK = 9,
    KEEL_IO_OTHER = 10,
} keel_io_err_t;

typedef struct keel_iobuf keel_iobuf_t;
typedef struct keel_inflight_io keel_inflight_io_t;
typedef struct keel_io_loop keel_io_loop_t;

typedef enum {
    KEEL_IOBUF_OWNED_USER,
    KEEL_IOBUF_IN_FLIGHT_KERNEL,
    KEEL_IOBUF_ORPHANED_AWAITING_CQE,
    KEEL_IOBUF_FREED,
} keel_iobuf_state_t;

typedef struct {
    size_t transferred;
    keel_io_err_t error;
} keel_io_result_t;

typedef enum {
    KEEL_IO_BACKEND_EPOLL,
    KEEL_IO_BACKEND_IO_URING,
    KEEL_IO_BACKEND_KQUEUE,
    KEEL_IO_BACKEND_IOCP,
    KEEL_IO_BACKEND_SIMULATED,
} keel_io_backend_t;

/* Only runtime-allocated buffers can be submitted. A data borrow ends at
 * submission or free. The state accessor is intended for diagnostics. */
keel_iobuf_t* keel_iobuf_alloc(size_t size);
bool keel_iobuf_free(keel_iobuf_t* buf);
void* keel_iobuf_data(keel_iobuf_t* buf);
size_t keel_iobuf_size(const keel_iobuf_t* buf);
keel_iobuf_state_t keel_iobuf_state(const keel_iobuf_t* buf);
size_t keel_iobuf_live_count(void);

keel_io_loop_t* keel_io_loop_create(void);
keel_io_backend_t keel_io_loop_backend(const keel_io_loop_t* loop);
/* Call after consuming all user-owned in-flight handles and excluding new
 * API calls. Waits for orphan completions. Returns false if user handles or
 * uncompleted simulated requests still exist. */
bool keel_io_loop_destroy(keel_io_loop_t* loop);

/* Positional I/O on a regular file. On Windows, fd is a file HANDLE opened
 * with sharing for the requested access. The loop retains its own file
 * reference. Null return leaves *buf owned by the caller. Success moves
 * *buf and sets it to NULL.
 * The resulting handle belongs to this execution's cleanup chain. */
keel_inflight_io_t* keel_io_submit_read(keel_io_loop_t* loop, intptr_t fd, keel_iobuf_t** buf, uint64_t offset);
keel_inflight_io_t* keel_io_submit_write(keel_io_loop_t* loop, intptr_t fd, keel_iobuf_t** buf, uint64_t offset);

/* Await and cancel consume the handle on its owning execution. A successful
 * wait returns the operation's result (including I/O errors) and the buffer.
 * An interrupted wait cancels and returns no buffer. A submitted write may
 * still take effect after cancellation. Outputs are required. */
keel_io_err_t keel_io_await_inflight(keel_inflight_io_t* io, keel_io_result_t* out_res, keel_iobuf_t** out_iobuf);
void keel_io_cancel_inflight(keel_inflight_io_t* io);

size_t keel_io_orphan_count(keel_io_loop_t* loop);
/* Dispatches any queued simulated completions and reports the orphans reaped
 * since the last call. Native loops also dispatch on their driver threads. */
size_t keel_io_reap_orphans(keel_io_loop_t* loop);

/* Deterministic completion source for runtime tests and simulation. It does
 * not use fd. Posting a CQE does not dispatch it until the next reap. */
keel_io_loop_t* keel_io_loop_create_simulated(void);
uint64_t keel_io_inflight_id(const keel_inflight_io_t* io);
bool keel_io_sim_post_cqe(keel_io_loop_t* loop, uint64_t id, keel_io_result_t result);

// Partial-transfer progress error (std.io.TransferErr)
typedef struct {
    size_t transferred;
    keel_io_err_t cause;
} keel_transfer_err_t;

// Async IoEngine backed by Linux epoll / macOS kqueue / Windows watcher with shielded cleanup
#if defined(_WIN32)
typedef struct {
    int fd;
    void* tag;
} keel_io_watch_entry_t;
#endif

typedef struct {
    int epoll_fd;
    uint64_t submitted_ops;
    uint64_t shielded_closes;
#if defined(_WIN32)
    keel_io_watch_entry_t watches[32];
    int watch_count;
#endif
} keel_io_engine_t;

bool keel_io_engine_init(keel_io_engine_t* eng);
void keel_io_engine_destroy(keel_io_engine_t* eng);
bool keel_io_engine_watch_read(keel_io_engine_t* eng, int fd, void* tag);
int keel_io_engine_poll(keel_io_engine_t* eng, void** ready_tags, int max_events, int timeout_ms);
// Shielded close: succeeds even when caller's CancelState is already canceled
keel_io_err_t keel_io_engine_close_shielded(keel_io_engine_t* eng, int* fd_slot);

typedef struct keel_reactor keel_reactor_t;
enum { KEEL_REACTOR_READ = 1, KEEL_REACTOR_WRITE = 2 };

keel_reactor_t* keel_reactor_create(void);
/* Closes admission, wakes existing waits with CLOSED, and joins the driver.
 * The owner must exclude new API calls while destroying the reactor. */
void keel_reactor_destroy(keel_reactor_t* reactor);
/* Absolute monotonic deadline, or zero for no deadline. Readiness is advisory
 * and includes peer EOF. On Windows fd is a Winsock SOCKET. */
keel_io_err_t keel_reactor_wait_fd(keel_reactor_t* reactor, intptr_t fd, unsigned events,
                                  keel_cancel_state_t* cancel, uint64_t deadline_ns);
keel_io_err_t keel_reactor_sleep_ns(keel_reactor_t* reactor, uint64_t ns,
                                   keel_cancel_state_t* cancel);
/* Non-blocking watch for stackless (Tier 4) consumers. The callback runs
 * exactly once after the registration is unlinked. Asynchronous results are
 * delivered on the reactor driver thread; a result that is already final at
 * registration time (closed shard, expired deadline, watch failure) is
 * delivered on the calling thread. Closing the fd or destroying the reactor
 * reports KEEL_IO_CLOSED; an expired deadline reports KEEL_IO_WOULD_BLOCK. */
typedef void (*keel_io_waker_cb_t)(void* ctx, keel_io_err_t status);
keel_io_err_t keel_reactor_watch_fd_async(keel_reactor_t* reactor, intptr_t fd, unsigned events,
                                         uint64_t deadline_ns, keel_io_waker_cb_t cb, void* ctx);
typedef struct keel_reactor_timer keel_reactor_timer_t;
/* A non-null output handle means the callback can run on the reactor driver,
 * possibly before this call returns. Otherwise the return value is the final
 * sleep result and there is no callback. Keep the token alive until release.
 * Release withdraws the timer and synchronizes with its callback, including
 * after reactor destruction. Callbacks must return without waiting on reactor
 * work or releasing their own handle. */
keel_io_err_t keel_reactor_sleep_async(keel_reactor_t* reactor, uint64_t ns,
                                       keel_cancel_state_t* cancel, keel_io_waker_cb_t cb, void* ctx,
                                       keel_reactor_timer_t** out);
/* Returns true and writes the result once the driver has published it.
 * The caller must still own the handle. */
bool keel_reactor_timer_poll(keel_reactor_timer_t* timer, keel_io_err_t* result);
void keel_reactor_timer_release(keel_reactor_timer_t* timer);

/* Native stackless sleep ABI. Arm and poll return KEEL_SL_PENDING or a final
 * sleep status. The frame owns the pending timer. A ready poll releases and
 * clears it, and destroying a suspended frame releases it directly. */
int32_t keel_sl_reactor_sleep_arm(int64_t reactor, int64_t ns, int64_t cancel,
                                   keel_reactor_timer_t** timer);
int32_t keel_sl_reactor_sleep_poll(keel_reactor_timer_t** timer);
/* Retire all watches before releasing the descriptor number to the OS. Use
 * this instead of a raw close on a watched fd, and serialize ownership of the
 * fd against new waits and replacement (including dup2). */
keel_io_err_t keel_reactor_close_fd(keel_reactor_t* reactor, intptr_t fd);

/* Borrowed process-wide reactor. Each socket uses a single backend shard. */
keel_reactor_t* keel_default_reactor(void);

int64_t keel_tcp_listen_loopback(int64_t port_hint);
int64_t keel_tcp_local_port(int64_t fd);
int64_t keel_tcp_connect_loopback(int64_t port);
int64_t keel_tcp_accept(int64_t listen_fd);
int64_t keel_tcp_send_str(int64_t fd, const char* text);
int64_t keel_tcp_send_bytes(int64_t fd, const char* data, int64_t len);
/* Read a single available chunk. Peek leaves the bytes in the receive queue. */
int64_t keel_tcp_recv_bytes(int64_t fd, char* data, int64_t len, int32_t peek);
const char* keel_tcp_recv_str(int64_t fd, int64_t max_bytes);
const char* keel_tcp_recv_chunk(int64_t fd, int64_t max_bytes);
/* Read one Content-Length-framed HTTP/1.1 message. An empty string marks
 * clean EOF before a message. NULL marks a framing, allocation, or I/O error.
 * Serialize reads and discard the stream after a framing error. */
const char* keel_tcp_recv_http(int64_t fd, int64_t max_bytes);
/* The response to HEAD has no wire body even when it advertises a length. */
const char* keel_tcp_recv_http_response(int64_t fd, int64_t max_bytes, int32_t head_request);
/* std.http header classification. Returns -1 for invalid fields and 0 for extension fields. */
int32_t keel_http_header_kind(const char* headers, int64_t start, int64_t colon, int64_t end);
/* One owner per HTTP connection. The handle owns the socket. */
int64_t keel_http_conn_create(int64_t fd);
/* Copy the host into the connection's HTTP Host header prefix. */
int64_t keel_http_conn_create_for_host(int64_t fd, const char* host);
const char* keel_http_conn_host_header(int64_t handle);
int64_t keel_http_conn_fd(int64_t handle);
int64_t keel_http_conn_request_flags(int64_t handle);
void keel_http_conn_set_request_flags(int64_t handle, int64_t flags);
void keel_http_conn_disconnect(int64_t handle);
void keel_http_conn_destroy(int64_t handle);
/* Same return convention as keel_tcp_recv_http, with pipelined bytes retained
 * in the handle. After a protocol or I/O error, discard the connection. */
const char* keel_http_conn_recv_http(int64_t handle, int64_t max_bytes);
const char* keel_http_conn_recv_http_response(int64_t handle, int64_t max_bytes, int32_t head_request);
/* Read buffered or new bytes for a close-delimited response body. */
const char* keel_http_conn_recv_chunk(int64_t handle, int64_t max_bytes);
/* Return wire bytes sent, -2 for an oversized head, or -1 on other errors. */
int64_t keel_http_conn_send_response(int64_t handle, int64_t status, const char* status_text,
                                     const char* content_type, const char* body, int32_t keep_alive);
void keel_tcp_close(int64_t fd);

int64_t keel_udp_bind_loopback(int64_t port_hint);
int64_t keel_udp_local_port(int64_t fd);
int64_t keel_udp_send_to_loopback(int64_t fd, int64_t port, const char* data, int64_t len);
const char* keel_udp_recv_from(int64_t fd, int64_t max_bytes);
void keel_udp_close(int64_t fd);

// Stream Reader / Writer vtable + bounded read + write_all with TransferErr
typedef struct keel_reader {
    void* ctx;
    keel_io_err_t (*read)(void* ctx, uint8_t* buf, size_t len, size_t* out_n);
} keel_reader_t;

typedef struct keel_writer {
    void* ctx;
    keel_io_err_t (*write)(void* ctx, const uint8_t* buf, size_t len, size_t* out_n);
} keel_writer_t;

// Enforces hard max_bytes ceiling (returns KEEL_IO_LIMIT_EXCEEDED if exceeded)
keel_io_err_t keel_io_read_all_bounded(keel_reader_t r, uint8_t* out_buf, size_t max_bytes, size_t* out_len);

// Writes all bytes, returning exact `transferred` count on partial write / cancel
keel_transfer_err_t keel_io_write_all(keel_writer_t w, const uint8_t* data, size_t len, const keel_cancel_state_t* cancel);

// ConnPool[C] with Tainted Eviction state machine
#define KEEL_CONN_POOL_MAX 16
typedef struct {
    int fd;
    bool in_use;
    bool tainted;
    bool alive;
} keel_conn_slot_t;

typedef struct {
    keel_conn_slot_t slots[KEEL_CONN_POOL_MAX];
    size_t cap;
    uint64_t evicted_tainted_count;
    uint64_t reused_count;
} keel_conn_pool_t;

void keel_conn_pool_init(keel_conn_pool_t* pool, size_t cap);
int keel_conn_pool_acquire(keel_conn_pool_t* pool, int (*factory)(void));
void keel_conn_pool_mark_tainted(keel_conn_pool_t* pool, int slot_idx);
void keel_conn_pool_release(keel_conn_pool_t* pool, int slot_idx, void (*destroy_fn)(int fd));

// Blocking C FFI offload wrapper
typedef int64_t (*keel_blocking_fn_t)(void* arg);
typedef struct keel_offload_pool keel_offload_pool_t;

/* Capacity counts queued jobs, in addition to the running jobs. Both
 * dimensions must be nonzero. */
keel_offload_pool_t* keel_offload_pool_create(size_t workers, size_t capacity);
/* Close admission and drain accepted work. Exclude new API calls during
 * destruction and call from outside the pool and its waiting tasks. */
void keel_offload_pool_destroy(keel_offload_pool_t* pool);
/* Parks the current carrier after admission. Returns WOULD_BLOCK if the
 * queue is full. Cancellation removes queued work promptly, but waits for
 * running work to finish before returning so fn can safely borrow arg.
 * Writes out_res only on success. */
keel_io_err_t keel_offload_pool_run(keel_offload_pool_t* pool, keel_blocking_fn_t fn, void* arg,
                                   keel_cancel_state_t* cancel, int64_t* out_res);
/* Virtual threads park for admission and completion on the process-wide
 * pool. Raw threads and callers without an available pool run inline. */
int64_t keel_ffi_offload_blocking(keel_blocking_fn_t fn, void* arg);

#ifdef __cplusplus
}
#endif
