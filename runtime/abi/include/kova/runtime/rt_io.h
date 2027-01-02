#pragma once

#include "kova/runtime/rt_conc.h"
#include "kova/runtime/rt_mem.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* A pool has one allocating worker. Returned records and the final pool
 * reference may come from any worker. The cleanup reserve is disjoint. */
typedef struct kova_completion_pool kova_completion_pool_t;
typedef struct kova_io_completion kova_io_completion_t;
kova_completion_pool_t *kova_completion_pool_create(uint16_t worker, uint32_t cleanup_lanes);
void kova_completion_pool_destroy(kova_completion_pool_t *pool);
kova_io_completion_t *kova_completion_alloc(kova_completion_pool_t *pool, uint64_t slot_gen,
                                             uint64_t wait_gen, bool cleanup);
void completion_retain(kova_io_completion_t *c);
void completion_release(kova_io_completion_t *c);
bool kova_completion_read(kova_io_completion_t *c, int32_t *status, int64_t *result);
void kova_completion_detach(kova_io_completion_t *c);

/* Install before exposing a producer. Ownership of the target and scheduler
 * leases transfers to the binding. validate checks slot, incarnation and
 * attachment. drop clears that attachment and releases both leases.
 * Keep this table live through drop. Each successful pin needs an unpin
 * before releasing the reference that covers it. */
typedef struct {
    bool (*validate)(kova_io_completion_t *, void *);
    void (*drop)(kova_io_completion_t *, void *);
    /* Null selects the 48-bit ctrl protocol. Gated schedulers provide
     * their own validation and delivery under the scheduler gate. */
    bool (*deliver)(kova_io_completion_t *, void *);
} kova_completion_binding_t;
void kova_completion_bind(kova_io_completion_t *c, void *task, void *scheduler,
                          uint32_t slot, const kova_completion_binding_t *binding);
void *kova_completion_pin(kova_io_completion_t *c);
void kova_completion_unpin(kova_io_completion_t *c);

int64_t keel_stdio_transfer(int32_t stream, uintptr_t address, int64_t length);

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
    KEEL_IO_INVALID_DATA = 15, /* 11-14 are filesystem stream statuses. */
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
/* The caller keeps the arena handle live during allocation. The buffer's
 * pin keeps storage live through user ownership and kernel completion. */
keel_iobuf_t* keel_iobuf_alloc_arena(keel_chunk_mgr_t* arena, size_t size);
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
// Async IoEngine backed by Linux epoll / macOS kqueue / Windows watcher with shielded cleanup
typedef struct keel_reactor keel_reactor_t;
enum { KEEL_REACTOR_READ = 1, KEEL_REACTOR_WRITE = 2 };

/* A non-null handle retains the supplied record. The caller keeps its
 * original reference. Release closes delivery without waiting for a driver.
 * A null handle returns an immediate status and leaves the record untouched. */
int32_t kova_reactor_wait_fd_completion(void *reactor, int64_t fd, uint32_t events,
    void *cancel, uint64_t deadline_ns, kova_io_completion_t *c, void **out);
int32_t kova_reactor_sleep_completion(void *reactor, uint64_t ns, void *cancel,
    kova_io_completion_t *c, void **out);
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
void keel_tcp_close(int64_t fd);

int64_t keel_udp_bind_loopback(int64_t port_hint);
int64_t keel_udp_local_port(int64_t fd);
int64_t keel_udp_send_to_loopback(int64_t fd, int64_t port, const char* data, int64_t len);
const char* keel_udp_recv_from(int64_t fd, int64_t max_bytes);
int64_t keel_udp_recv_bytes(int64_t fd, char* data, int64_t len);
void keel_udp_close(int64_t fd);

// Blocking C FFI offload wrapper
typedef int64_t (*keel_blocking_fn_t)(void* arg);
typedef struct keel_offload_pool keel_offload_pool_t;

/* Capacity counts queued jobs, in addition to the running jobs. Both
 * dimensions must be nonzero. Admission waits default to min(capacity,
 * 1024), pending storage to 64 MiB and time in either queue to 100 ms.
 * The explicit constructor accepts the internal kova_offload_limits_t. */
keel_offload_pool_t* kova_offload_pool_create_with_limits(const void *limits);
keel_offload_pool_t* keel_offload_pool_create(size_t workers, size_t capacity);
/* Success transfers arg to the job. drop_input runs after the last worker
 * access. Poll with a result destination to take a successful owned result,
 * otherwise drop_result handles it on retirement. Release once per success.
 * The caller retains its original completion reference. */
int32_t kova_offload_submit_sized(keel_offload_pool_t *pool, keel_blocking_fn_t fn,
    void *arg, void *cancel, bool wait_admission, uint64_t bytes, uint64_t deadline_ns,
    void (*drop_input)(void *), void (*drop_result)(int64_t),
    kova_io_completion_t *completion, void **out_job);
bool kova_offload_poll_async(void *job, int32_t *status, int64_t *result);
bool kova_offload_cancel_async(void *job);
void kova_offload_release_async(void *job);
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


/* W-Time (KOV-1318-ext / KOV-1323-ext): Tiered OS PAL non-zero minimum 1-tick timeout clamping. */
int keel_pal_clamp_legacy_ms(uint64_t ns);
void keel_pal_clamp_timespec_ns(uint64_t ns, int64_t* out_sec, int64_t* out_nsec);
#if defined(__linux__)
struct epoll_event;
int keel_pal_epoll_wait_tiered(int epfd, struct epoll_event* events, int maxevents, uint64_t ns);
#endif

#ifdef __cplusplus
}
#endif
