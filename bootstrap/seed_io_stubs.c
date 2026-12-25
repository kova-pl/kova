/* The compiler-only seed link has no native Kova I/O archive yet. */
#include <stdlib.h>
#include "kova/runtime/rt_io.h"
#include "kova/runtime/rt_stackless.h"
#define SEED_IO(type, name, args) type name args { abort(); }
SEED_IO(int64_t, keel_tcp_listen_loopback, (int64_t port))
SEED_IO(int64_t, keel_tcp_local_port, (int64_t fd))
SEED_IO(int64_t, keel_tcp_connect_loopback, (int64_t port))
SEED_IO(int64_t, keel_tcp_accept, (int64_t fd))
SEED_IO(int64_t, keel_tcp_send_bytes, (int64_t fd, const char* data, int64_t len))
SEED_IO(int64_t, keel_tcp_send_str, (int64_t fd, const char* text))
SEED_IO(int64_t, keel_tcp_recv_bytes, (int64_t fd, char* data, int64_t len, int32_t peek))
SEED_IO(const char*, keel_tcp_recv_str, (int64_t fd, int64_t max))
SEED_IO(void, keel_tcp_close, (int64_t fd))
SEED_IO(int64_t, keel_udp_bind_loopback, (int64_t port))
SEED_IO(int64_t, keel_udp_local_port, (int64_t fd))
SEED_IO(int64_t, keel_udp_send_to_loopback, (int64_t fd, int64_t port, const char* data, int64_t len))
SEED_IO(const char*, keel_udp_recv_from, (int64_t fd, int64_t max))
SEED_IO(int64_t, keel_udp_recv_bytes, (int64_t fd, char* data, int64_t len))
SEED_IO(void, keel_udp_close, (int64_t fd))
SEED_IO(keel_reactor_t*, keel_default_reactor, (void))
SEED_IO(keel_reactor_t*, keel_reactor_create, (void))
SEED_IO(void, keel_reactor_destroy, (keel_reactor_t* reactor))
SEED_IO(keel_io_err_t, keel_reactor_wait_fd, (keel_reactor_t* r, intptr_t fd, unsigned e, keel_cancel_state_t* c, uint64_t d))
SEED_IO(keel_io_err_t, keel_reactor_close_fd, (keel_reactor_t* reactor, intptr_t fd))
SEED_IO(keel_io_err_t, keel_reactor_sleep_ns, (keel_reactor_t* r, uint64_t ns, keel_cancel_state_t* c))
SEED_IO(keel_io_err_t, keel_reactor_sleep_async, (keel_reactor_t* r, uint64_t ns, keel_cancel_state_t* c,
        keel_io_waker_cb_t cb, void* ctx, keel_reactor_timer_t** out))
SEED_IO(bool, keel_reactor_timer_poll, (keel_reactor_timer_t* timer, keel_io_err_t* result))
SEED_IO(void, keel_reactor_timer_release, (keel_reactor_timer_t* timer))
SEED_IO(int32_t, keel_reactor_wait_fd_async, (void* reactor, int64_t fd, uint32_t events,
        void* cancel, uint64_t deadline_ns, void (*cb)(void*, int32_t), void* ctx, void** out_handle))
SEED_IO(bool, keel_reactor_wait_fd_poll, (void* handle, int32_t* out_status))
SEED_IO(void, keel_reactor_wait_fd_release, (void* handle))
SEED_IO(keel_io_err_t, keel_reactor_watch_fd_async, (keel_reactor_t* r, intptr_t fd, unsigned e,
        uint64_t d, keel_io_waker_cb_t cb, void* ctx))
SEED_IO(keel_offload_pool_t*, keel_offload_pool_create, (size_t workers, size_t capacity))
SEED_IO(void, keel_offload_pool_destroy, (keel_offload_pool_t* pool))
SEED_IO(keel_io_err_t, keel_offload_pool_run, (keel_offload_pool_t* pool, keel_blocking_fn_t fn,
        void* arg, keel_cancel_state_t* cancel, int64_t* out))
/* Compiler filesystem calls can run synchronously before the native pack. */
int64_t keel_ffi_offload_blocking(keel_blocking_fn_t fn, void* arg) { return fn ? fn(arg) : 0; }
