#ifdef KOVA_BOOTSTRAP_NET_STUBS
#include "keel/runtime/rt_net_public.h"
#include <stdlib.h>

/* The seed and Stage-1 build tools do not perform public network I/O. */
bool keel_net_egress_check(const char* host, int64_t port) { (void)host; (void)port; abort(); }
int64_t keel_tcp_listen_addr(const char* host, int64_t port) { (void)host; (void)port; abort(); }
int64_t keel_tcp_connect_addr(const char* host, int64_t port) { (void)host; (void)port; abort(); }
int64_t keel_net_local_port(int64_t fd) { (void)fd; abort(); }
const char* keel_net_resolve_host(const char* host, int64_t port) { (void)host; (void)port; abort(); }
int64_t keel_net_send_buffer(int64_t fd, int64_t buf) { (void)fd; (void)buf; abort(); }
int64_t keel_net_recv_buffer(int64_t fd, int64_t buf) { (void)fd; (void)buf; abort(); }
#else
#if !defined(_WIN32)
#define _POSIX_C_SOURCE 200809L
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#define _DARWIN_C_SOURCE
#endif
#include "kova_pal_net.h"
#include "keel/runtime/rt_internal.h"
#include <string.h>

struct addrinfo* kova_pal_net_lookup(const char* host, const char* service, bool udp, bool numeric) {
    struct addrinfo hints = {.ai_socktype = udp ? SOCK_DGRAM : SOCK_STREAM};
    hints.ai_flags = numeric ? AI_NUMERICHOST : 0;
#ifndef _WIN32
    hints.ai_flags |= AI_NUMERICSERV;
#endif
    struct addrinfo* result = NULL;
    return getaddrinfo(host, service, &hints, &result) == 0 ? result : NULL;
}

struct addrinfo* kova_pal_net_next(const struct addrinfo* addr) { return addr->ai_next; }
int32_t kova_pal_net_literal(const char* text, uint8_t* bytes) {
    if (KOVA_INET_PTON(AF_INET, text, bytes) == 1) return 4;
    return KOVA_INET_PTON(AF_INET6, text, bytes) == 1 ? 6 : 0;
}

int32_t kova_pal_net_address(const struct addrinfo* addr, uint8_t* bytes) {
    if (addr->ai_family == AF_INET && addr->ai_addrlen >= sizeof(struct sockaddr_in)) {
        memcpy(bytes, &((const struct sockaddr_in*)addr->ai_addr)->sin_addr, 4);
        return 4;
    }
    if (addr->ai_family == AF_INET6 && addr->ai_addrlen >= sizeof(struct sockaddr_in6)) {
        memcpy(bytes, &((const struct sockaddr_in6*)addr->ai_addr)->sin6_addr, 16);
        return 6;
    }
    return 0;
}

bool kova_pal_net_name(const struct addrinfo* addr, char* text, int32_t capacity) {
    return getnameinfo(addr->ai_addr, (keel_socklen_t)addr->ai_addrlen, text, capacity,
                       NULL, 0, NI_NUMERICHOST) == 0;
}

int64_t kova_pal_net_open(const struct addrinfo* addr, bool udp) {
    if (addr->ai_family != AF_INET && addr->ai_family != AF_INET6) return -1;
    keel_socket_t fd = socket(addr->ai_family, udp ? SOCK_DGRAM : SOCK_STREAM, addr->ai_protocol);
    if (fd == KEEL_INVALID_SOCKET) return -1;
    if (socket_nonblocking(fd) && socket_disable_sigpipe(fd) &&
        (udp || socket_set_option(fd, IPPROTO_TCP, TCP_NODELAY))) return (int64_t)fd;
    socket_close_native(fd);
    return -1;
}

bool kova_pal_net_bind(int64_t handle, const struct addrinfo* addr, bool udp) {
    keel_socket_t fd = (keel_socket_t)handle;
    return socket_set_option(fd, SOL_SOCKET, KOVA_BIND_OPTION) &&
           (addr->ai_family != AF_INET6 || socket_set_option(fd, IPPROTO_IPV6, IPV6_V6ONLY)) &&
           bind(fd, addr->ai_addr, (keel_socklen_t)addr->ai_addrlen) == 0 &&
           (udp || listen(fd, SOMAXCONN) == 0);
}

bool kova_pal_net_connect(int64_t fd, const struct addrinfo* addr) {
    return socket_connect((keel_socket_t)fd, addr->ai_addr, (keel_socklen_t)addr->ai_addrlen);
}

int64_t kova_pal_net_local(int64_t fd, const struct addrinfo* addr) {
    struct sockaddr_storage local;
    keel_socklen_t length = sizeof(local);
    if (fd < 0 || getsockname((keel_socket_t)fd, (struct sockaddr*)&local, &length) != 0 ||
        (addr && addr->ai_family != local.ss_family)) return -1;
    if (local.ss_family == AF_INET) return ntohs(((struct sockaddr_in*)&local)->sin_port);
    if (local.ss_family == AF_INET6) return ntohs(((struct sockaddr_in6*)&local)->sin6_port);
    return -1;
}

int64_t kova_pal_net_send(int64_t fd, const char* data, int32_t length, const struct addrinfo* addr) {
    return socket_send_once((keel_socket_t)fd, data, length, addr ? addr->ai_addr : NULL,
                            addr ? (keel_socklen_t)addr->ai_addrlen : 0, true);
}

bool kova_pal_net_start_worker(keel_os_thread_fn_t entry, void* context) {
    keel_os_thread_t worker;
    if (!keel_os_thread_start(&worker, entry, context)) return false;
    keel_os_thread_detach(worker);
    return true;
}

void* kova_pal_net_dns_cell(void) { static _Atomic uintptr_t cell; return &cell; }
#endif
