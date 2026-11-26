#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif

#include "keel/runtime/rt_net_public.h"
#include "keel/runtime/rt_collections.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_io.h"

#include <limits.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#include <ws2tcpip.h>
typedef SOCKET net_socket_t;
typedef int net_socklen_t;
#define NET_INVALID_SOCKET INVALID_SOCKET
#define NET_INTERRUPTED WSAEINTR
#define NET_WOULD_BLOCK WSAEWOULDBLOCK
#define NET_IN_PROGRESS WSAEINPROGRESS
#define NET_ALREADY WSAEALREADY
static int net_error(void) { return WSAGetLastError(); }
static bool net_nonblocking(net_socket_t fd) {
    u_long enabled = 1;
    return ioctlsocket(fd, FIONBIO, &enabled) == 0;
}
#else
#include <errno.h>
#include <fcntl.h>
#include <netdb.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sys/socket.h>
typedef int net_socket_t;
typedef socklen_t net_socklen_t;
#define NET_INVALID_SOCKET (-1)
#define NET_INTERRUPTED EINTR
#define NET_WOULD_BLOCK EWOULDBLOCK
#define NET_IN_PROGRESS EINPROGRESS
#define NET_ALREADY EALREADY
static int net_error(void) { return errno; }
static bool net_nonblocking(net_socket_t fd) {
    int flags = fcntl(fd, F_GETFL);
    return flags >= 0 && fcntl(fd, F_SETFL, flags | O_NONBLOCK) == 0;
}
#endif

#ifdef MSG_NOSIGNAL
#define NET_SEND_FLAGS MSG_NOSIGNAL
#else
#define NET_SEND_FLAGS 0
#endif

enum { DNS_WORKERS = 2, DNS_QUEUE_CAPACITY = 64, DNS_HOST_CAPACITY = 1025 };

typedef struct dns_job {
    atomic_uint refs;
    atomic_bool abandoned;
    keel_completion_t done;
    char host[DNS_HOST_CAPACITY];
    char service[6];
    int socket_type;
    struct addrinfo* addresses;
} dns_job_t;

static keel_offload_pool_t* dns_pool;
static keel_os_mutex_t dns_gate;
static keel_os_cond_t dns_available;
static dns_job_t* dns_queue[DNS_QUEUE_CAPACITY];
static size_t dns_head;
static size_t dns_count;

static void dns_release(dns_job_t* job) {
    if (atomic_fetch_sub_explicit(&job->refs, 1, memory_order_acq_rel) == 1) {
        if (job->addresses) freeaddrinfo(job->addresses);
        free(job);
    }
}

static struct addrinfo* lookup(const char* host, const char* service, int type, int flags) {
#if !defined(_WIN32)
    flags |= AI_NUMERICSERV;
#endif
    /* The service is always a decimal port. Winsock providers do not
     * support AI_NUMERICSERV. */
    const struct addrinfo hints = {
        .ai_flags = flags,
        .ai_family = AF_UNSPEC,
        .ai_socktype = type,
    };
    struct addrinfo* addresses = NULL;
    return getaddrinfo(host, service, &hints, &addresses) == 0 ? addresses : NULL;
}

static int64_t dns_run(void* arg) {
    dns_job_t* job = arg;
    if (!atomic_load_explicit(&job->abandoned, memory_order_acquire)) {
        job->addresses = lookup(job->host, job->service, job->socket_type, 0);
    }
    return 0;
}

static void dns_dispatch(void* unused) {
    (void)unused;
    for (;;) {
        keel_os_mutex_lock(&dns_gate);
        while (!dns_count) keel_os_cond_wait(&dns_available, &dns_gate, 0);
        dns_job_t* job = dns_queue[dns_head];
        dns_head = (dns_head + 1) % DNS_QUEUE_CAPACITY;
        --dns_count;
        keel_os_mutex_unlock(&dns_gate);

        if (!atomic_load_explicit(&job->abandoned, memory_order_acquire)) {
            (void)keel_offload_pool_run(dns_pool, dns_run, job, NULL, NULL);
        }
        /* Publication happens before the completion latch releases the caller.
         * The dispatcher still owns a reference if the caller has left. */
        keel_completion_complete(&job->done);
        dns_release(job);
    }
}

static void dns_init(void) {
    if (!keel_os_mutex_init(&dns_gate)) return;
    if (!keel_os_cond_init(&dns_available)) {
        keel_os_mutex_destroy(&dns_gate);
        return;
    }
    dns_pool = keel_offload_pool_create(DNS_WORKERS, DNS_WORKERS);
    unsigned started = 0;
    while (dns_pool && started < DNS_WORKERS) {
        keel_os_thread_t dispatcher;
        if (!keel_os_thread_start(&dispatcher, dns_dispatch, NULL)) break;
        keel_os_thread_detach(dispatcher);
        ++started;
    }
    if (!started) {
        if (dns_pool) keel_offload_pool_destroy(dns_pool);
        dns_pool = NULL;
        keel_os_cond_destroy(&dns_available);
        keel_os_mutex_destroy(&dns_gate);
    }
}

#if defined(_WIN32)
static INIT_ONCE dns_once = INIT_ONCE_STATIC_INIT;
static BOOL CALLBACK dns_init_once(PINIT_ONCE once, PVOID arg, PVOID* context) {
    (void)once; (void)arg; (void)context;
    dns_init();
    return TRUE;
}
static bool dns_ready(void) {
    return InitOnceExecuteOnce(&dns_once, dns_init_once, NULL, NULL) && dns_pool;
}
#else
static pthread_once_t dns_once = PTHREAD_ONCE_INIT;
static bool dns_ready(void) {
    return pthread_once(&dns_once, dns_init) == 0 && dns_pool;
}
#endif

static struct addrinfo* resolve(const char* host, int64_t port, int type, bool force_offload) {
    if (!host || !host[0] || port < 0 || port > UINT16_MAX || !keel_default_reactor()) return NULL;
    size_t host_length = 0;
    while (host_length < DNS_HOST_CAPACITY && host[host_length]) ++host_length;
    if (host_length == DNS_HOST_CAPACITY) return NULL;

    keel_cancel_state_t* cancel = keel_cancel_current();
    if (keel_cancel_is_canceled(cancel)) return NULL;
    char service[6];
    snprintf(service, sizeof(service), "%u", (unsigned)port);
    if (!force_offload) {
        struct addrinfo* numeric = lookup(host, service, type, AI_NUMERICHOST);
        if (numeric) return numeric;
    }
    if (!dns_ready()) return NULL;

    dns_job_t* job = calloc(1, sizeof(*job));
    if (!job) return NULL;
    atomic_init(&job->refs, 2);
    atomic_init(&job->abandoned, false);
    keel_completion_init(&job->done);
    memcpy(job->host, host, host_length + 1);
    memcpy(job->service, service, strlen(service) + 1);
    job->socket_type = type;

    keel_os_mutex_lock(&dns_gate);
    if (dns_count == DNS_QUEUE_CAPACITY) {
        keel_os_mutex_unlock(&dns_gate);
        free(job);
        return NULL;
    }
    dns_queue[(dns_head + dns_count) % DNS_QUEUE_CAPACITY] = job;
    ++dns_count;
    keel_os_cond_signal(&dns_available);
    keel_os_mutex_unlock(&dns_gate);

    struct addrinfo* addresses = NULL;
    if (keel_completion_wait(&job->done, cancel, 0) == KEEL_WAIT_OK) {
        addresses = job->addresses;
        job->addresses = NULL;
    } else {
        atomic_store_explicit(&job->abandoned, true, memory_order_release);
    }
    dns_release(job);
    return addresses;
}

static bool numeric_address(const struct addrinfo* address, char* text, net_socklen_t capacity) {
    return (address->ai_family == AF_INET || address->ai_family == AF_INET6) &&
        getnameinfo(address->ai_addr, (net_socklen_t)address->ai_addrlen,
                    text, capacity, NULL, 0, NI_NUMERICHOST) == 0;
}

const char* keel_net_resolve_host(const char* host, int64_t port) {
    struct addrinfo* addresses = resolve(host, port, SOCK_STREAM, true);
    if (!addresses) return "";
    size_t capacity = 0;
    char text[DNS_HOST_CAPACITY];
    for (const struct addrinfo* addr = addresses; addr; addr = addr->ai_next) {
        if (numeric_address(addr, text, sizeof(text))) {
            size_t extra = strlen(text) + 1;
            if (extra > SIZE_MAX - capacity) {
                freeaddrinfo(addresses);
                return "";
            }
            capacity += extra;
        }
    }
    char* result = capacity ? keel_rt_alloc_cstr(capacity - 1) : NULL;
    if (result) {
        size_t used = 0;
        for (const struct addrinfo* addr = addresses; addr; addr = addr->ai_next) {
            if (!numeric_address(addr, text, sizeof(text))) continue;
            size_t length = strlen(text);
            if (length >= capacity - used) break;
            memcpy(result + used, text, length);
            used += length;
            result[used++] = '\n';
        }
        if (used) --used;
        result[used] = '\0';
    }
    freeaddrinfo(addresses);
    return result ? result : "";
}

static bool set_flag(net_socket_t fd, int level, int option) {
    const int enabled = 1;
    return setsockopt(fd, level, option, (const char*)&enabled, sizeof(enabled)) == 0;
}

static net_socket_t open_socket(const struct addrinfo* address, int type) {
    if (address->ai_family != AF_INET && address->ai_family != AF_INET6) return NET_INVALID_SOCKET;
    net_socket_t fd = socket(address->ai_family, type, address->ai_protocol);
    if (fd == NET_INVALID_SOCKET) return fd;
    if (!net_nonblocking(fd)) goto fail;
#if defined(SO_NOSIGPIPE)
    if (!set_flag(fd, SOL_SOCKET, SO_NOSIGPIPE)) goto fail;
#endif
    if (type == SOCK_STREAM && !set_flag(fd, IPPROTO_TCP, TCP_NODELAY)) goto fail;
    return fd;
fail:
    keel_tcp_close((int64_t)fd);
    return NET_INVALID_SOCKET;
}

static int64_t bind_socket(const char* host, int64_t port, int type) {
    struct addrinfo* addresses = resolve(host, port, type, false);
    if (!addresses) return -1;
    int64_t result = -1;
    for (const struct addrinfo* addr = addresses; addr; addr = addr->ai_next) {
        net_socket_t fd = open_socket(addr, type);
        if (fd == NET_INVALID_SOCKET) continue;
#if defined(_WIN32)
        /* Winsock SO_REUSEADDR permits another process to hijack this bind. */
        const int bind_option = SO_EXCLUSIVEADDRUSE;
#else
        const int bind_option = SO_REUSEADDR;
#endif
        if (set_flag(fd, SOL_SOCKET, bind_option) &&
            (addr->ai_family != AF_INET6 || set_flag(fd, IPPROTO_IPV6, IPV6_V6ONLY)) &&
            bind(fd, addr->ai_addr, (net_socklen_t)addr->ai_addrlen) == 0 &&
            (type != SOCK_STREAM || listen(fd, SOMAXCONN) == 0)) {
            result = (int64_t)fd;
            break;
        }
        keel_tcp_close((int64_t)fd);
    }
    freeaddrinfo(addresses);
    return result;
}

int64_t keel_tcp_listen_addr(const char* host, int64_t port) { return bind_socket(host, port, SOCK_STREAM); }
int64_t keel_udp_bind_addr(const char* host, int64_t port) { return bind_socket(host, port, SOCK_DGRAM); }

static bool wait_socket(net_socket_t fd, unsigned events) {
    return keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)fd, events,
                                keel_cancel_current(), 0) == KEEL_IO_OK;
}

static bool would_block(int error) {
#if !defined(_WIN32)
    if (error == EAGAIN) return true;
#endif
    return error == NET_WOULD_BLOCK;
}

static bool connect_socket(net_socket_t fd, const struct addrinfo* addr) {
    if (connect(fd, addr->ai_addr, (net_socklen_t)addr->ai_addrlen) == 0) return true;
    int error = net_error();
    if (!would_block(error) && error != NET_IN_PROGRESS &&
        error != NET_ALREADY && error != NET_INTERRUPTED) return false;
    net_socklen_t length = sizeof(error);
    return wait_socket(fd, KEEL_REACTOR_WRITE) &&
        getsockopt(fd, SOL_SOCKET, SO_ERROR, (char*)&error, &length) == 0 && error == 0;
}

int64_t keel_tcp_connect_addr(const char* host, int64_t port) {
    if (port <= 0) return -1;
    struct addrinfo* addresses = resolve(host, port, SOCK_STREAM, false);
    if (!addresses) return -1;
    int64_t result = -1;
    for (const struct addrinfo* addr = addresses; addr; addr = addr->ai_next) {
        if (keel_cancel_is_canceled(keel_cancel_current())) break;
        net_socket_t fd = open_socket(addr, SOCK_STREAM);
        if (fd == NET_INVALID_SOCKET) continue;
        if (connect_socket(fd, addr)) {
            result = (int64_t)fd;
            break;
        }
        keel_tcp_close((int64_t)fd);
    }
    freeaddrinfo(addresses);
    return result;
}

static bool local_address(int64_t fd, struct sockaddr_storage* address) {
    net_socklen_t length = sizeof(*address);
    return fd >= 0 && getsockname((net_socket_t)fd, (struct sockaddr*)address, &length) == 0;
}

int64_t keel_net_local_port(int64_t fd) {
    struct sockaddr_storage address;
    if (!local_address(fd, &address)) return -1;
    if (address.ss_family == AF_INET) return ntohs(((struct sockaddr_in*)&address)->sin_port);
    if (address.ss_family == AF_INET6) return ntohs(((struct sockaddr_in6*)&address)->sin6_port);
    return -1;
}

static int64_t send_datagram(net_socket_t fd, const struct addrinfo* address, const char* data, int length) {
    for (;;) {
        if (keel_cancel_is_canceled(keel_cancel_current())) return -1;
        int64_t count = sendto(fd, data, length, NET_SEND_FLAGS, address->ai_addr,
                               (net_socklen_t)address->ai_addrlen);
        if (count >= 0) return count;
        int error = net_error();
        if (error == NET_INTERRUPTED) continue;
        if (!would_block(error) || !wait_socket(fd, KEEL_REACTOR_WRITE)) return -1;
    }
}

int64_t keel_udp_send_to_addr(int64_t fd, const char* host, int64_t port,
                              const char* data, int64_t length) {
    if (port <= 0 || !data || length < 0 || length > UINT16_MAX) return -1;
    struct sockaddr_storage local;
    if (!local_address(fd, &local)) return -1;
    struct addrinfo* addresses = resolve(host, port, SOCK_DGRAM, false);
    if (!addresses) return -1;
    int64_t count = -1;
    for (const struct addrinfo* addr = addresses; addr; addr = addr->ai_next) {
        if (addr->ai_family != local.ss_family) continue;
        count = send_datagram((net_socket_t)fd, addr, data, (int)length);
        if (count >= 0) break;
    }
    freeaddrinfo(addresses);
    return count;
}

int64_t keel_net_send_buffer(int64_t fd, int64_t buffer) {
    if (fd < 0 || !buffer) return -1;
    const char* data = keel_bytes_data(buffer);
    int64_t length = keel_bytes_len(buffer);
    if (!length) return 0;
    int count = length > INT_MAX ? INT_MAX : (int)length;
    for (;;) {
        if (keel_cancel_is_canceled(keel_cancel_current())) return -1;
        int64_t result = send((net_socket_t)fd, data, count, NET_SEND_FLAGS);
        if (result > 0) return result;
        if (result == 0) return -1;
        int error = net_error();
        if (error == NET_INTERRUPTED) continue;
        if (!would_block(error) || !wait_socket((net_socket_t)fd, KEEL_REACTOR_WRITE)) return -1;
    }
}

int64_t keel_net_recv_buffer(int64_t fd, int64_t buffer) {
    if (!buffer || keel_cancel_is_canceled(keel_cancel_current())) return -1;
    int64_t count = keel_tcp_recv_bytes(fd, keel_bytes_data(buffer), keel_bytes_capacity(buffer), 0);
    if (count >= 0) keel_bytes_commit(buffer, count);
    return count;
}
