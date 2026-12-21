#ifdef KOVA_BOOTSTRAP_NET_STUBS
#include "keel/runtime/rt_net_public.h"
#include <stdlib.h>

/* The seed and Stage-1 build tools do not perform public network I/O. */
bool keel_net_egress_check(const char* host, int64_t port) { (void)host; (void)port; abort(); }
int64_t keel_tcp_listen_addr(const char* host, int64_t port) { (void)host; (void)port; abort(); }
int64_t keel_tcp_connect_addr(const char* host, int64_t port) { (void)host; (void)port; abort(); }
int64_t keel_net_socket_addr(int64_t fd, int32_t peer, uint8_t* bytes, uint32_t* scope_id) {
    (void)fd; (void)peer; (void)bytes; (void)scope_id; abort();
}
int64_t keel_net_local_port(int64_t fd) { (void)fd; abort(); }
void kova_pal_http_shutdown_write(int64_t fd) { (void)fd; abort(); }
const char* keel_net_resolve_host(const char* host, int64_t port) { (void)host; (void)port; abort(); }
int64_t keel_net_send_buffer(int64_t fd, int64_t buf) { (void)fd; (void)buf; abort(); }
int64_t keel_net_recv_buffer(int64_t fd, int64_t buf) { (void)fd; (void)buf; abort(); }
#else
#include "kova_pal_net.h"
#include "kova_pal_tls.h"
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
        if (bytes) memcpy(bytes, &((const struct sockaddr_in*)addr->ai_addr)->sin_addr, 4);
        return 4;
    }
    if (addr->ai_family == AF_INET6 && addr->ai_addrlen >= sizeof(struct sockaddr_in6)) {
        if (bytes) memcpy(bytes, &((const struct sockaddr_in6*)addr->ai_addr)->sin6_addr, 16);
        return 6;
    }
    return 0;
}

bool kova_pal_net_name(const struct addrinfo* addr, char* text, int32_t capacity) {
    return getnameinfo(addr->ai_addr, (keel_socklen_t)addr->ai_addrlen, text, capacity,
                       NULL, 0, NI_NUMERICHOST) == 0;
}

int64_t kova_pal_net_open(const struct addrinfo* addr, bool udp, int64_t listener) {
    int64_t failure = addr ? -1 : -5;
    if (addr && !kova_pal_net_address(addr, NULL)) return failure;
    keel_socket_t fd = addr ? socket(addr->ai_family, udp ? SOCK_DGRAM : SOCK_STREAM, addr->ai_protocol)
                            : accept((keel_socket_t)listener, NULL, NULL);
    if (fd == KEEL_INVALID_SOCKET) {
        int error = socket_error();
        return error == KOVA_ACCEPT_ABORTED || socket_would_block(error) ||
               socket_interrupted(error) ? -1 : failure;
    }
    if (socket_nonblocking(fd) && socket_disable_sigpipe(fd) &&
        (udp || socket_set_option(fd, IPPROTO_TCP, TCP_NODELAY))) return (int64_t)fd;
    socket_close_native(fd);
    return failure;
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

int64_t keel_net_socket_addr(int64_t fd, int32_t peer, uint8_t* bytes, uint32_t* scope_id) {
    struct sockaddr_storage endpoint;
    struct sockaddr* address = (struct sockaddr*)&endpoint;
    keel_socklen_t length = sizeof(endpoint);
    if (fd < 0) return -1;
    if (scope_id) *scope_id = 0;
    int status = peer ? getpeername((keel_socket_t)fd, address, &length)
                      : getsockname((keel_socket_t)fd, address, &length);
    if (status != 0) return -1;
    if (endpoint.ss_family == AF_INET) {
        const struct sockaddr_in* v4 = (const struct sockaddr_in*)address;
        if (bytes) memcpy(bytes, &v4->sin_addr, 4);
        return (4 << 16) | ntohs(v4->sin_port);
    }
    if (endpoint.ss_family == AF_INET6) {
        const struct sockaddr_in6* v6 = (const struct sockaddr_in6*)address;
        if (bytes) memcpy(bytes, &v6->sin6_addr, 16);
        if (scope_id) *scope_id = v6->sin6_scope_id;
        return (6 << 16) | ntohs(v6->sin6_port);
    }
    return -1;
}

int64_t kova_pal_net_local(int64_t fd) {
    return keel_net_socket_addr(fd, 0, NULL, NULL);
}

int64_t kova_pal_net_send(int64_t fd, const char* data, int32_t length, const struct addrinfo* addr) {
    return socket_send_once((keel_socket_t)fd, data, length, addr ? addr->ai_addr : NULL,
                            addr ? (keel_socklen_t)addr->ai_addrlen : 0, true);
}

void* kova_pal_net_dns_cell(void) { static _Atomic uintptr_t cell; return &cell; }
void* kova_pal_http_cell(void) { static _Atomic uintptr_t cell; return &cell; }

void* kova_pal_http_cache_cell(void (*destroy)(void*)) {
    static KEEL_THREAD_LOCAL uintptr_t cache;
    if (!cache) keel_tls_register(&cache, destroy);
    return &cache;
}

void kova_pal_http_shutdown_write(int64_t fd) {
    shutdown((keel_socket_t)fd, KOVA_SHUT_WR);
}

void kova_pal_http_interrupt(int64_t fd, bool both) {
    shutdown((keel_socket_t)fd, both ? KOVA_SHUT_BOTH : KOVA_SHUT_READ);
}

static int64_t transfer_result(int64_t count) {
    if (count >= 0) return count;
    int error = socket_error();
    if (socket_would_block(error)) return KOVA_SOCKET_PENDING;
    return socket_interrupted(error) ? KOVA_SOCKET_INTERRUPTED : KOVA_SOCKET_FAILED;
}

int64_t kova_pal_http_recv(int64_t fd, char* data, int32_t size) {
    return transfer_result(recv((keel_socket_t)fd, data, size, KOVA_RECV_FLAGS));
}

int64_t kova_pal_http_sendv(int64_t fd, const char* head, int32_t head_size,
                           const char* body, int32_t body_size) {
    if (!head_size) return transfer_result(send((keel_socket_t)fd, body, body_size, KEEL_SEND_FLAGS));
    if (!body_size) return transfer_result(send((keel_socket_t)fd, head, head_size, KEEL_SEND_FLAGS));
#if defined(_WIN32)
    WSABUF parts[] = {{(ULONG)head_size, (char*)head}, {(ULONG)body_size, (char*)body}};
    DWORD sent;
    return transfer_result(WSASend((SOCKET)fd, parts, 2, &sent, 0, NULL, NULL) == 0 ? sent : -INT64_C(1));
#else
    struct iovec parts[] = {{(void*)head, (size_t)head_size}, {(void*)body, (size_t)body_size}};
    struct msghdr message = {.msg_iov = parts, .msg_iovlen = 2};
    return transfer_result(sendmsg((keel_socket_t)fd, &message, KEEL_SEND_FLAGS));
#endif
}
#endif
