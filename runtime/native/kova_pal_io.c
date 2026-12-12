#ifdef KOVA_SEED_IO_STUBS
/* The compiler-only seed link has no native Kova I/O archive yet. */
#include <stdlib.h>
#include "keel/runtime/rt_io.h"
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
SEED_IO(keel_io_err_t, keel_reactor_watch_fd_async, (keel_reactor_t* r, intptr_t fd, unsigned e,
        uint64_t d, keel_io_waker_cb_t cb, void* ctx))
SEED_IO(keel_offload_pool_t*, keel_offload_pool_create, (size_t workers, size_t capacity))
SEED_IO(void, keel_offload_pool_destroy, (keel_offload_pool_t* pool))
SEED_IO(keel_io_err_t, keel_offload_pool_run, (keel_offload_pool_t* pool, keel_blocking_fn_t fn,
        void* arg, keel_cancel_state_t* cancel, int64_t* out))
/* Compiler filesystem calls can run synchronously before the native pack. */
int64_t keel_ffi_offload_blocking(keel_blocking_fn_t fn, void* arg) { return fn ? fn(arg) : 0; }
#else
#if !defined(_WIN32) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#include "kova_pal_io.h"
#include "rt_socket_internal.h"

#if defined(_WIN32)
#include <ws2tcpip.h>
#else
#include <arpa/inet.h>
#include <netinet/tcp.h>
#include <sys/ioctl.h>
#endif

static struct sockaddr_in loopback(int64_t port) {
    struct sockaddr_in address = {0};
    address.sin_family = AF_INET;
    address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    address.sin_port = htons((uint16_t)port);
    return address;
}

static int socket_status(int error) {
    if (socket_interrupted(error)) return -2;
    return socket_would_block(error) ? -3 : -1;
}

static bool configure_stream(keel_socket_t fd) {
    return socket_disable_sigpipe(fd) && socket_set_option(fd, IPPROTO_TCP, TCP_NODELAY);
}

int64_t kova_pal_socket_open(bool datagram) {
    keel_socket_t fd = socket(AF_INET, datagram ? SOCK_DGRAM : SOCK_STREAM, 0);
    if (fd == KEEL_INVALID_SOCKET) return -1;
    if (socket_nonblocking(fd)) return (int64_t)fd;
    socket_close_native(fd);
    return -1;
}

bool kova_pal_socket_bind(int64_t fd, int64_t port, bool listener) {
    struct sockaddr_in address = loopback(port);
    return (!listener || socket_set_option((keel_socket_t)fd, SOL_SOCKET, SO_REUSEADDR)) &&
           bind((keel_socket_t)fd, (struct sockaddr*)&address, sizeof(address)) == 0 &&
           (!listener || listen((keel_socket_t)fd, SOMAXCONN) == 0);
}

int64_t kova_pal_socket_port(int64_t fd) {
    struct sockaddr_in address;
    keel_socklen_t size = sizeof(address);
    return getsockname((keel_socket_t)fd, (struct sockaddr*)&address, &size) == 0
        ? ntohs(address.sin_port) : -1;
}

int64_t kova_pal_socket_connect(int64_t fd, int64_t port) {
    if (!configure_stream((keel_socket_t)fd)) return -1;
    struct sockaddr_in address = loopback(port);
    if (connect((keel_socket_t)fd, (struct sockaddr*)&address, sizeof(address)) == 0) return 0;
    int error = socket_error();
    return socket_connecting(error) || socket_interrupted(error) ? -3 : socket_status(error);
}

bool kova_pal_socket_connected(int64_t fd) {
    int error;
    keel_socklen_t size = sizeof(error);
    return getsockopt((keel_socket_t)fd, SOL_SOCKET, SO_ERROR, (char*)&error, &size) == 0 && error == 0;
}

int64_t kova_pal_socket_accept(int64_t fd) {
    keel_socket_t accepted = accept((keel_socket_t)fd, NULL, NULL);
    if (accepted == KEEL_INVALID_SOCKET) return socket_status(socket_error());
    if (socket_nonblocking(accepted) && configure_stream(accepted)) return (int64_t)accepted;
    socket_close_native(accepted);
    return -1;
}

int64_t kova_pal_socket_send(int64_t fd, const char* data, int32_t size, int64_t port) {
    struct sockaddr_in address = loopback(port);
    int64_t count = port > 0
        ? sendto((keel_socket_t)fd, data, size, KEEL_SEND_FLAGS, (struct sockaddr*)&address, sizeof(address))
        : send((keel_socket_t)fd, data, size, KEEL_SEND_FLAGS);
    return count >= 0 ? count : socket_status(socket_error());
}

int64_t kova_pal_socket_recv(int64_t fd, char* data, int32_t size, bool peek, bool datagram) {
    int64_t count = recv((keel_socket_t)fd, data, size, peek ? MSG_PEEK : 0);
    if (count >= 0) return count;
    int error = socket_error();
#if defined(_WIN32)
    if (datagram && error == WSAEMSGSIZE) return size;
#else
    (void)datagram;
#endif
    return socket_status(error);
}

size_t kova_pal_socket_readable(int64_t fd) {
#if defined(_WIN32)
    u_long pending;
    if (ioctlsocket((keel_socket_t)fd, FIONREAD, &pending) == 0 && pending > 0) return pending;
#else
    int pending;
    if (ioctl((keel_socket_t)fd, FIONREAD, &pending) == 0 && pending > 0) return (size_t)pending;
#endif
    return 1;
}

int32_t kova_pal_socket_close(int64_t fd) {
#if defined(_WIN32)
    return closesocket((keel_socket_t)fd);
#else
    return close((keel_socket_t)fd);
#endif
}

#include "keel/runtime/rt_internal.h"
#include "rt_stackless_internal.h"
#include <limits.h>

static KEEL_THREAD_LOCAL uintptr_t active_offload;
uintptr_t* kova_pal_active_offload(void) { return &active_offload; }
bool kova_pal_on_coroutine(void) { return keel_current_carrier().hooks->is_coro; }

static _Atomic(uintptr_t) io_singletons[3];
uintptr_t kova_pal_io_once(int32_t index, uintptr_t (*initialize)(void)) {
    _Atomic(uintptr_t)* cell = &io_singletons[index];
    uintptr_t value = atomic_load_explicit(cell, memory_order_acquire);
    if (value == 0 && atomic_compare_exchange_strong_explicit(
            cell, &value, 1, memory_order_acquire, memory_order_acquire)) {
        value = initialize();
        atomic_store_explicit(cell, value ? value : 2, memory_order_release);
        return value;
    }
    while (value == 1) {
        keel_wait_spin_yield();
        value = atomic_load_explicit(cell, memory_order_acquire);
    }
    return value == 2 ? 0 : value;
}

int64_t kova_pal_cancel_deadline(const keel_cancel_state_t* cancel) {
    return cancel ? cancel->deadline_ns : 0;
}

void kova_pal_io_record_poll(bool nonblocking, bool empty) {
    keel_carrier_hb128_record_io_poll(keel_carrier_hb128_current(), nonblocking, empty);
}

#if defined(_WIN32)
int32_t kova_pal_poll_kind(void) { return 3; }

bool kova_pal_poll_open(intptr_t handles[3]) {
    WSADATA data;
    if (WSAStartup(MAKEWORD(2, 2), &data) != 0) return false;
    SOCKET receiver = socket(AF_INET, SOCK_DGRAM, 0), sender = socket(AF_INET, SOCK_DGRAM, 0);
    struct sockaddr_in address = loopback(0);
    int size = sizeof(address);
    if (receiver != INVALID_SOCKET && sender != INVALID_SOCKET &&
        bind(receiver, (struct sockaddr*)&address, size) == 0 &&
        getsockname(receiver, (struct sockaddr*)&address, &size) == 0 &&
        connect(sender, (struct sockaddr*)&address, size) == 0 &&
        getsockname(sender, (struct sockaddr*)&address, &size) == 0 &&
        connect(receiver, (struct sockaddr*)&address, size) == 0 &&
        socket_nonblocking(receiver) && socket_nonblocking(sender)) {
        handles[1] = (intptr_t)receiver;
        handles[2] = (intptr_t)sender;
        return true;
    }
    if (receiver != INVALID_SOCKET) closesocket(receiver);
    if (sender != INVALID_SOCKET) closesocket(sender);
    WSACleanup();
    return false;
}

void kova_pal_poll_close(const intptr_t handles[3]) {
    closesocket((SOCKET)handles[1]);
    closesocket((SOCKET)handles[2]);
    WSACleanup();
}

bool kova_pal_poll_signal(const intptr_t handles[3]) { return send((SOCKET)handles[2], "w", 1, 0) == 1; }

int32_t kova_pal_poll_ctl(const intptr_t handles[3], intptr_t fd, uintptr_t generation,
                         uint32_t events, uint32_t enabled) {
    (void)handles; (void)generation;
    int type, size = sizeof(type);
    return !events || enabled || getsockopt((SOCKET)fd, SOL_SOCKET, SO_TYPE, (char*)&type, &size) == 0
        ? KEEL_IO_OK : KEEL_IO_CLOSED;
}

size_t kova_pal_wsapoll_size(void) { return sizeof(WSAPOLLFD); }

int32_t kova_pal_wsapoll(void* storage, kova_pal_poll_event* events, uint32_t count, uint64_t ns) {
    WSAPOLLFD* fds = storage;
    for (uint32_t i = 0; i < count; ++i) {
        short mask = (events[i].events & KEEL_REACTOR_READ ? POLLRDNORM : 0) |
                     (events[i].events & KEEL_REACTOR_WRITE ? POLLWRNORM : 0);
        fds[i] = (WSAPOLLFD){(SOCKET)events[i].fd, mask, 0};
    }
    int result = WSAPoll(fds, count, keel_pal_clamp_legacy_ms(ns));
    if (result < 0) return WSAGetLastError() == WSAEINTR ? -2 : -1;
    if (fds[0].revents) {
        char bytes[64];
        while (recv(fds[0].fd, bytes, sizeof(bytes), 0) > 0) {}
    }
    for (uint32_t i = 1; i < count; ++i) {
        short mask = fds[i].revents;
        events[i].events = (mask & (POLLRDNORM | POLLERR | POLLHUP | POLLNVAL) ? KEEL_REACTOR_READ : 0) |
                           (mask & (POLLWRNORM | POLLERR | POLLHUP | POLLNVAL) ? KEEL_REACTOR_WRITE : 0);
        events[i].status = mask & POLLNVAL ? KEEL_IO_CLOSED : KEEL_IO_OK;
    }
    return result;
}

int32_t kova_pal_poll_wait(const intptr_t handles[3], const kova_pal_poll_change* changes,
                          int32_t count, kova_pal_poll_event* events, uint64_t ns) {
    (void)handles; (void)changes; (void)count; (void)events; (void)ns;
    return -1;
}
#else
size_t kova_pal_wsapoll_size(void) { return 0; }
int32_t kova_pal_wsapoll(void* storage, kova_pal_poll_event* events, uint32_t count, uint64_t ns) {
    (void)storage; (void)events; (void)count; (void)ns;
    return -1;
}

static int poll_error(int error) {
    return error == EBADF || error == ENOENT ? KEEL_IO_CLOSED : KEEL_IO_OTHER;
}
#if defined(__linux__)
#include <sys/epoll.h>
#include <sys/eventfd.h>
int32_t kova_pal_poll_kind(void) { return 1; }

static void eventfd_signal(int fd) {
    uint64_t one = 1;
    while (write(fd, &one, sizeof(one)) < 0 && errno == EINTR) {}
}

static void eventfd_drain(int fd) {
    uint64_t count;
    while (read(fd, &count, sizeof(count)) < 0 && errno == EINTR) {}
}

bool kova_pal_poll_open(intptr_t handles[3]) {
    int epoll = epoll_create1(EPOLL_CLOEXEC);
    if (epoll < 0) return false;
    int wake = eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
    struct epoll_event event = {.events = EPOLLIN, .data.u64 = 0};
    if (wake >= 0 && epoll_ctl(epoll, EPOLL_CTL_ADD, wake, &event) == 0) {
        handles[0] = epoll;
        handles[1] = wake;
        return true;
    }
    if (wake >= 0) close(wake);
    close(epoll);
    return false;
}

void kova_pal_poll_close(const intptr_t handles[3]) { close((int)handles[1]); close((int)handles[0]); }
bool kova_pal_poll_signal(const intptr_t handles[3]) { eventfd_signal((int)handles[1]); return true; }

int32_t kova_pal_poll_ctl(const intptr_t handles[3], intptr_t fd, uintptr_t generation,
                         uint32_t events, uint32_t enabled) {
    int op = events == 0 ? EPOLL_CTL_DEL : (enabled ? EPOLL_CTL_MOD : EPOLL_CTL_ADD);
    struct epoll_event event = {.events = EPOLLONESHOT, .data.u64 = generation};
    if (events & KEEL_REACTOR_READ) event.events |= EPOLLIN | EPOLLRDHUP;
    if (events & KEEL_REACTOR_WRITE) event.events |= EPOLLOUT;
    int rc;
    do { rc = epoll_ctl((int)handles[0], op, (int)fd, &event); } while (rc < 0 && errno == EINTR);
    return rc == 0 || (!events && errno == ENOENT) ? KEEL_IO_OK : poll_error(errno);
}

int32_t kova_pal_poll_wait(const intptr_t handles[3], const kova_pal_poll_change* changes,
                          int32_t count, kova_pal_poll_event* events, uint64_t ns) {
    (void)changes; (void)count;
    struct epoll_event ready[64];
    int rc = keel_pal_epoll_wait_tiered((int)handles[0], ready, 64, ns);
    if (rc < 0) return errno == EINTR ? -2 : -1;
    for (int i = 0; i < rc; ++i) {
        uint32_t flags = ready[i].events;
        uintptr_t generation = ready[i].data.u64;
        if (!generation) eventfd_drain((int)handles[1]);
        events[i] = (kova_pal_poll_event){0, generation,
            (flags & (EPOLLIN | EPOLLRDHUP | EPOLLERR | EPOLLHUP) ? KEEL_REACTOR_READ : 0) |
            (flags & (EPOLLOUT | EPOLLERR | EPOLLHUP) ? KEEL_REACTOR_WRITE : 0), KEEL_IO_OK};
    }
    return rc;
}
#else
#include <sys/event.h>
int32_t kova_pal_poll_kind(void) { return 2; }

static int kqueue_change(int fd, struct kevent* ev) {
    int rc;
    do { rc = kevent(fd, ev, 1, NULL, 0, NULL); } while (rc < 0 && errno == EINTR);
    return rc;
}

bool kova_pal_poll_open(intptr_t handles[3]) {
    int fd = kqueue();
    if (fd < 0) return false;
    struct kevent event;
    EV_SET(&event, 0, EVFILT_USER, EV_ADD | EV_CLEAR, 0, 0, NULL);
    if (fcntl(fd, F_SETFD, FD_CLOEXEC) == 0 && kqueue_change(fd, &event) == 0) {
        handles[0] = fd;
        return true;
    }
    close(fd);
    return false;
}

void kova_pal_poll_close(const intptr_t handles[3]) { close((int)handles[0]); }

bool kova_pal_poll_signal(const intptr_t handles[3]) {
    struct kevent event;
    EV_SET(&event, 0, EVFILT_USER, 0, NOTE_TRIGGER, 0, NULL);
    return kqueue_change((int)handles[0], &event) == 0;
}

static int kqueue_filters(struct kevent* out, const kova_pal_poll_change* change, bool remove) {
    int count = 0;
    for (uint32_t bit = KEEL_REACTOR_READ; bit <= KEEL_REACTOR_WRITE; bit <<= 1) {
        if (!(change->events & bit)) continue;
        unsigned flags = remove ? EV_DELETE | EV_RECEIPT :
            (change->enabled & bit ? EV_ENABLE : EV_ADD | EV_DISPATCH);
        EV_SET(&out[count], (uintptr_t)change->fd,
            bit == KEEL_REACTOR_READ ? EVFILT_READ : EVFILT_WRITE, flags, 0, 0, (void*)change->generation);
        ++count;
    }
    return count;
}

int32_t kova_pal_poll_ctl(const intptr_t handles[3], intptr_t fd, uintptr_t generation,
                         uint32_t events, uint32_t enabled) {
    struct kevent changes[2], receipts[2];
    bool remove = events == 0;
    kova_pal_poll_change change = {fd, generation, remove ? enabled : events, enabled};
    int count = kqueue_filters(changes, &change, remove);
    if (remove) {
        struct timespec zero = {0};
        while (kevent((int)handles[0], changes, count, receipts, count, &zero) < 0 && errno == EINTR) {}
        return KEEL_IO_OK;
    }
    return kqueue_change((int)handles[0], changes) == 0 ? KEEL_IO_OK : poll_error(errno);
}

int32_t kova_pal_poll_wait(const intptr_t handles[3], const kova_pal_poll_change* changes,
                          int32_t count, kova_pal_poll_event* events, uint64_t ns) {
    struct kevent pending[128], ready[256];
    int n = 0, rc;
    for (int32_t i = 0; i < count; ++i) n += kqueue_filters(pending + n, changes + i, false);
    uint64_t interval = ns > UINT64_C(86400000000000) ? UINT64_C(86400000000000) : ns;
    struct timespec timeout = {(time_t)(interval / 1000000000), (long)(interval % 1000000000)};
    do {
        rc = kevent((int)handles[0], n ? pending : NULL, n, ready, 256, ns == UINT64_MAX ? NULL : &timeout);
    } while (n && rc < 0 && errno == EINTR);
    if (rc < 0) return errno == EINTR ? -2 : -1;
    for (int i = 0; i < rc; ++i) {
        events[i] = (kova_pal_poll_event){0, (uintptr_t)ready[i].udata,
            ready[i].filter == EVFILT_READ ? KEEL_REACTOR_READ : KEEL_REACTOR_WRITE,
            ready[i].flags & EV_ERROR ? poll_error((int)ready[i].data) : KEEL_IO_OK};
    }
    return rc;
}
#endif
#endif
#endif
