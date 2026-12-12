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
#endif
