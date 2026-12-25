#pragma once

#include "kova/runtime/rt_io.h"
#include "kova/runtime/rt_sync.h"

#if defined(_WIN32)
#include <winsock2.h>
typedef SOCKET keel_socket_t;
typedef int keel_socklen_t;
#define KEEL_INVALID_SOCKET INVALID_SOCKET
static inline int socket_error(void) { return WSAGetLastError(); }
static inline bool socket_interrupted(int error) { return error == WSAEINTR; }
static inline bool socket_would_block(int error) { return error == WSAEWOULDBLOCK; }
static inline bool socket_connecting(int error) { return error == WSAEINPROGRESS || error == WSAEALREADY; }
static inline void socket_close_native(keel_socket_t fd) { closesocket(fd); }
static inline bool socket_nonblocking(keel_socket_t fd) {
    u_long enabled = 1;
    return ioctlsocket(fd, FIONBIO, &enabled) == 0;
}
static inline keel_socket_t socket_create_nonblocking(int domain, int type, int protocol) {
    keel_socket_t fd = socket(domain, type, protocol);
    if (fd == KEEL_INVALID_SOCKET) return KEEL_INVALID_SOCKET;
    if (socket_nonblocking(fd)) return fd;
    socket_close_native(fd);
    return KEEL_INVALID_SOCKET;
}
static inline keel_socket_t socket_accept_nonblocking(keel_socket_t listener) {
    keel_socket_t fd = accept(listener, NULL, NULL);
    if (fd == KEEL_INVALID_SOCKET) return KEEL_INVALID_SOCKET;
    if (socket_nonblocking(fd)) return fd;
    socket_close_native(fd);
    return KEEL_INVALID_SOCKET;
}
#else
#include <errno.h>
#include <fcntl.h>
#include <sys/socket.h>
#include <unistd.h>
typedef int keel_socket_t;
typedef socklen_t keel_socklen_t;
#define KEEL_INVALID_SOCKET (-1)
static inline int socket_error(void) { return errno; }
static inline bool socket_interrupted(int error) { return error == EINTR; }
static inline bool socket_would_block(int error) { return error == EAGAIN || error == EWOULDBLOCK; }
static inline bool socket_connecting(int error) { return error == EINPROGRESS || error == EALREADY; }
static inline void socket_close_native(keel_socket_t fd) { close(fd); }
static inline bool socket_nonblocking(keel_socket_t fd) {
    int flags = fcntl(fd, F_GETFL);
    return flags >= 0 && fcntl(fd, F_SETFL, flags | O_NONBLOCK) == 0;
}
static inline keel_socket_t socket_create_nonblocking(int domain, int type, int protocol) {
#if defined(SOCK_CLOEXEC) && defined(SOCK_NONBLOCK)
    return socket(domain, type | SOCK_NONBLOCK | SOCK_CLOEXEC, protocol);
#else
    keel_socket_t fd = socket(domain, type, protocol);
    if (fd == KEEL_INVALID_SOCKET) return KEEL_INVALID_SOCKET;
    if (fcntl(fd, F_SETFD, FD_CLOEXEC) == 0 && socket_nonblocking(fd)) return fd;
    int saved = errno;
    socket_close_native(fd);
    errno = saved;
    return KEEL_INVALID_SOCKET;
#endif
}
static inline keel_socket_t socket_accept_nonblocking(keel_socket_t listener) {
#if defined(SOCK_CLOEXEC) && defined(SOCK_NONBLOCK) && (defined(_GNU_SOURCE) || defined(__FreeBSD__) || defined(__OpenBSD__) || defined(__NetBSD__))
    return accept4(listener, NULL, NULL, SOCK_NONBLOCK | SOCK_CLOEXEC);
#else
    keel_socket_t fd = accept(listener, NULL, NULL);
    if (fd == KEEL_INVALID_SOCKET) return KEEL_INVALID_SOCKET;
    if (fcntl(fd, F_SETFD, FD_CLOEXEC) == 0 && socket_nonblocking(fd)) return fd;
    int saved = errno;
    socket_close_native(fd);
    errno = saved;
    return KEEL_INVALID_SOCKET;
#endif
}
#endif

#if defined(MSG_NOSIGNAL)
#define KEEL_SEND_FLAGS MSG_NOSIGNAL
#else
#define KEEL_SEND_FLAGS 0
#endif

static inline bool socket_wait(keel_socket_t fd, unsigned events) {
    // The reactor uses the current cancellation token's deadline when set.
    return keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)fd, events,
                                keel_cancel_current(), 0) == KEEL_IO_OK;
}

static inline bool socket_retry(keel_socket_t fd, unsigned events, int error) {
    return socket_interrupted(error) || (socket_would_block(error) && socket_wait(fd, events));
}

static inline int64_t socket_send_once(keel_socket_t fd, const char* data, int length,
                                       const struct sockaddr* address, keel_socklen_t address_length,
                                       bool check_cancel) {
    do {
        if (check_cancel && keel_cancel_is_canceled(keel_cancel_current())) return -1;
        int64_t count = address ? sendto(fd, data, length, KEEL_SEND_FLAGS, address, address_length)
                                : send(fd, data, length, KEEL_SEND_FLAGS);
        if (count >= 0) return count;
    } while (socket_retry(fd, KEEL_REACTOR_WRITE, socket_error()));
    return -1;
}

static inline bool socket_set_option(keel_socket_t fd, int level, int option) {
    const int enabled = 1;
    return setsockopt(fd, level, option, (const char*)&enabled, sizeof(enabled)) == 0;
}

static inline bool socket_disable_sigpipe(keel_socket_t fd) {
#ifdef SO_NOSIGPIPE
    return socket_set_option(fd, SOL_SOCKET, SO_NOSIGPIPE);
#else
    (void)fd;
    return true;
#endif
}

static inline bool socket_connect(keel_socket_t fd, const struct sockaddr* address, keel_socklen_t length) {
    if (connect(fd, address, length) == 0) return true;
    int error = socket_error();
    if (!socket_connecting(error) && !socket_would_block(error) && !socket_interrupted(error)) {
        return false;
    }
    length = sizeof(error);
    return socket_wait(fd, KEEL_REACTOR_WRITE) &&
           getsockopt(fd, SOL_SOCKET, SO_ERROR, (char*)&error, &length) == 0 && error == 0;
}
