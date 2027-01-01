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

#include "kova/runtime/rt_internal.h"
#include "rt_resource_internal.h"
#include <stdlib.h>
extern int32_t kova_rg_current_checked(kova_resource_group_t **);
extern kova_resource_txn_t *kova_txn_new(kova_resource_group_t *, const kova_resource_request_t *);
extern void kova_txn_end(kova_resource_txn_t *);
extern kova_resource_ticket_t *kova_txn_ticket(kova_resource_txn_t *, unsigned);
extern int kova_io_reserve(kova_resource_group_t *, int32_t *, bool, bool, void **);
extern void kova_rg_put(uint64_t, uint64_t);
extern int64_t kova_io_end(void *, int64_t);

typedef struct fd_owner {
    int64_t fd;
    uint64_t generation;
    uint64_t close_generation;
    kova_resource_txn_t *ticket;
    struct fd_owner *next;
} fd_owner_t;
static fd_owner_t *owners[256];
static _Atomic size_t owned_count;
static keel_lightlock_t fd_gate = KEEL_LIGHTLOCK_INIT;

// The submitter holds an internal group pin through offload execution.
// Successful preparation transfers an independent pin to the FD ticket.
bool kova_fd_prepare_for_owner(kova_resource_group_t *g, void **out) {
    *out = NULL;
    if (!g)
        return true;
    fd_owner_t *o = malloc(sizeof(*o));
    if (!o)
        return false;
    o->ticket = kova_txn_new(g, &(kova_resource_request_t){.amount = {[KOVA_RES_FD_HANDLE] = 1}});
    if (!o->ticket) {
        free(o);
        return false;
    }
    o->generation = kova_txn_ticket(o->ticket, KOVA_RES_FD_HANDLE)->serial;
    *out = o;
    return true;
}
bool kova_fd_prepare(void **out) {
    kova_resource_group_t *g;
    return !kova_rg_current_checked(&g) && kova_fd_prepare_for_owner(g, out);
}
int64_t kova_fd_publish_gen(void *pending, int64_t fd, uint64_t *issued) {
    if (issued)
        *issued = 0;
    fd_owner_t *o = pending;
    if (!o)
        return fd;
    if (fd < 0) {
        kova_txn_end(o->ticket);
        free(o);
        return fd;
    }
    o->fd = fd;
    o->close_generation = 0;
    kova_resource_commit(o->ticket);
    keel_lightlock_lock(&fd_gate);
    o->next = owners[fd & 255];
    owners[fd & 255] = o;
    if (issued)
        *issued = o->generation;
    atomic_fetch_add(&owned_count, 1);
    keel_lightlock_unlock(&fd_gate);
    return fd;
}
int64_t kova_fd_publish(void *pending, int64_t fd) {
    return kova_fd_publish_gen(pending, fd, NULL);
}
static fd_owner_t **fd_link(int64_t fd) {
    fd_owner_t **link = &owners[fd & 255];
    while (*link && (*link)->fd != fd)
        link = &(*link)->next;
    return link;
}
uint64_t kova_fd_generation(int64_t fd) {
    keel_lightlock_lock(&fd_gate);
    fd_owner_t *o = *fd_link(fd);
    uint64_t gen = o ? o->generation : 0;
    keel_lightlock_unlock(&fd_gate);
    return gen;
}

// A detached worker may have no task context. Borrow the descriptor's
// issuing group under the registry gate until the I/O ticket takes over.
static int io_begin(int64_t fd, int32_t *size, bool datagram, bool probe, void **out) {
    kova_resource_group_t *g;
    if (kova_rg_current_checked(&g))
        return -1;
    if (g || !atomic_load(&owned_count))
        return kova_io_reserve(g, size, datagram, probe, out);
    keel_lightlock_lock(&fd_gate);
    fd_owner_t *o = *fd_link(fd);
    if (o) {
        g = kova_txn_ticket(o->ticket, KOVA_RES_FD_HANDLE)->owner;
        atomic_fetch_add(&g->refs, 1);
    }
    keel_lightlock_unlock(&fd_gate);
    int status = kova_io_reserve(g, size, datagram, probe, out);
    if (g)
        kova_rg_put(g->id, g->generation);
    return status;
}

int kova_io_begin(int64_t fd, int32_t *size, bool datagram, void **out) {
    return io_begin(fd, size, datagram, false, out);
}

static struct sockaddr_in loopback(int64_t port) {
    struct sockaddr_in address = {0};
    address.sin_family = AF_INET;
    address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    address.sin_port = htons((uint16_t)port);
    return address;
}

static int socket_status(int error) {
    if (socket_interrupted(error))
        return -2;
    return socket_would_block(error) ? -3 : -1;
}

static bool configure_stream(keel_socket_t fd) {
    return socket_disable_sigpipe(fd) && socket_set_option(fd, IPPROTO_TCP, TCP_NODELAY);
}

int64_t kova_pal_socket_open(bool datagram) {
    void *pending;
    if (!kova_fd_prepare(&pending))
        return -1;
    keel_socket_t fd = socket_create_nonblocking(AF_INET, datagram ? SOCK_DGRAM : SOCK_STREAM, 0);
    return kova_fd_publish(pending, fd == KEEL_INVALID_SOCKET ? -1 : (int64_t)fd);
}

bool kova_pal_socket_bind(int64_t fd, int64_t port, bool listener) {
    struct sockaddr_in address = loopback(port);
    return (!listener || socket_set_option((keel_socket_t)fd, SOL_SOCKET, SO_REUSEADDR)) &&
           bind((keel_socket_t)fd, (struct sockaddr *)&address, sizeof(address)) == 0 &&
           (!listener || listen((keel_socket_t)fd, SOMAXCONN) == 0);
}

int64_t kova_pal_socket_port(int64_t fd) {
    struct sockaddr_in address;
    keel_socklen_t size = sizeof(address);
    return getsockname((keel_socket_t)fd, (struct sockaddr *)&address, &size) == 0 ? ntohs(address.sin_port)
                                                                                   : -1;
}

int64_t kova_pal_socket_connect(int64_t fd, int64_t port) {
    if (!configure_stream((keel_socket_t)fd))
        return -1;
    struct sockaddr_in address = loopback(port);
    if (connect((keel_socket_t)fd, (struct sockaddr *)&address, sizeof(address)) == 0)
        return 0;
    int error = socket_error();
    return socket_connecting(error) || socket_interrupted(error) ? -3 : socket_status(error);
}

bool kova_pal_socket_connected(int64_t fd) {
    int error;
    keel_socklen_t size = sizeof(error);
    return getsockopt((keel_socket_t)fd, SOL_SOCKET, SO_ERROR, (char *)&error, &size) == 0 && error == 0;
}

int64_t kova_pal_socket_accept(int64_t fd) {
    void *pending;
    if (!kova_fd_prepare(&pending))
        return -1;
    keel_socket_t accepted = socket_accept_nonblocking((keel_socket_t)fd);
    if (accepted == KEEL_INVALID_SOCKET)
        return kova_fd_publish(pending, socket_status(socket_error()));
    if (configure_stream(accepted))
        return kova_fd_publish(pending, (int64_t)accepted);
    socket_close_native(accepted);
    return kova_fd_publish(pending, -1);
}

int64_t kova_pal_socket_send(int64_t fd, const char *data, int32_t size, int64_t port) {
    struct sockaddr_in address = loopback(port);
    void *io;
    int status = kova_io_begin(fd, &size, port > 0, &io);
    if (status)
        return status;
    int64_t count = port > 0 ? sendto((keel_socket_t)fd, data, size, KEEL_SEND_FLAGS,
                                      (struct sockaddr *)&address, sizeof(address))
                             : send((keel_socket_t)fd, data, size, KEEL_SEND_FLAGS);
    return kova_io_end(io, count >= 0 ? count : socket_status(socket_error()));
}

// Serialize the peek/consume pair with other PAL readers on the same
// nonblocking socket. A short packet must not truncate a competing reader's
// larger packet. The probe never writes unadmitted bytes to the caller.
static keel_lightlock_t packet_gates[256];

static int packet_size(keel_socket_t fd, int32_t *size) {
    if (*size <= 0)
        return *size < 0 ? -1 : 0;
#if defined(__linux__)
    char byte;
    int64_t n = recv(fd, &byte, 1, MSG_PEEK | MSG_TRUNC | MSG_DONTWAIT);
    if (n < 0)
        return socket_status(socket_error());
#else
    // Darwin's FIONREAD may include multiple datagrams. A bounded peek
    // works there and on Winsock, including zero-length packets.
    char local[2048];
    int32_t cap = *size > 65536 ? 65536 : *size;
    char *buf = cap <= (int32_t)sizeof(local) ? local : malloc(cap);
    if (!buf)
        return -1;
    int64_t n = recv(fd, buf, cap, MSG_PEEK);
    int error = n < 0 ? socket_error() : 0;
    if (buf != local)
        free(buf);
#if defined(_WIN32)
    if (n < 0 && error == WSAEMSGSIZE)
        n = cap;
#endif
    if (n < 0)
        return socket_status(error);
#endif
    if (n < *size)
        *size = (int32_t)n;
    return 0;
}

static int64_t socket_receive(int64_t fd, char *data, int32_t size, bool peek, bool datagram,
                              struct sockaddr *src, keel_socklen_t *srclen) {
    void *io;
    int status = datagram ? packet_size((keel_socket_t)fd, &size) : 0;
    if (!status)
        status = io_begin(fd, &size, datagram, peek, &io);
    if (status)
        return status;
    int flags = peek ? MSG_PEEK : 0;
    int64_t count = src ? recvfrom((keel_socket_t)fd, data, size, flags, src, srclen)
                        : recv((keel_socket_t)fd, data, size, flags);
    if (count < 0) {
        int error = socket_error();
#if defined(_WIN32)
        if (datagram && error == WSAEMSGSIZE)
            count = size;
        else
#endif
            count = socket_status(error);
    }
    // MSG_PEEK leaves the data queued for the consuming operation.
    kova_io_end(io, peek ? 0 : count);
    return count;
}

int64_t kova_pal_packet_recv(int64_t fd, char *data, int32_t size, bool peek,
                             struct sockaddr *src, keel_socklen_t *srclen) {
    keel_lightlock_t *gate = &packet_gates[fd & 255];
    keel_lightlock_lock(gate);
    int64_t n = socket_receive(fd, data, size, peek, true, src, srclen);
    keel_lightlock_unlock(gate);
    return n;
}

int64_t kova_pal_socket_recv(int64_t fd, char *data, int32_t size, bool peek, bool datagram) {
    return datagram ? kova_pal_packet_recv(fd, data, size, peek, NULL, NULL)
                    : socket_receive(fd, data, size, peek, false, NULL, NULL);
}

size_t kova_pal_socket_readable(int64_t fd) {
#if defined(_WIN32)
    u_long pending;
    if (ioctlsocket((keel_socket_t)fd, FIONREAD, &pending) == 0 && pending > 0)
        return pending;
#else
    int pending;
    if (ioctl((keel_socket_t)fd, FIONREAD, &pending) == 0 && pending > 0)
        return (size_t)pending;
#endif
    return 1;
}

// Transfer close ownership to the fd-only address/DNS ABI. Only sockets
// explicitly handed off by their issuer may be closed by the reactor leaf.
// The saved token dies with this owner, including on explicit checked close.
void kova_fd_handoff(int64_t fd, uint64_t issued) {
    if (!issued)
        return;
    keel_lightlock_lock(&fd_gate);
    fd_owner_t *o = *fd_link(fd);
    if (o && o->generation == issued)
        o->close_generation = issued;
    keel_lightlock_unlock(&fd_gate);
}

// Reactor retirement precedes this leaf. Serialize close with publication
// of a recycled integer. Settle only the detached generation outside the gate.
int32_t kova_pal_socket_close_gen(int64_t fd, uint64_t expected) {
    keel_lightlock_lock(&fd_gate);
    fd_owner_t **link = fd_link(fd);
    fd_owner_t *o = *link;
    // Zero denotes a raw descriptor, never a wildcard. Deferred callers must
    // save the issuing token before handing the descriptor to the reactor.
    if ((o ? o->generation : 0) != expected) {
        keel_lightlock_unlock(&fd_gate);
        return -1;
    }
#if defined(_WIN32)
    int rc = closesocket((keel_socket_t)fd);
#else
    int rc = close((keel_socket_t)fd);
#endif
    if (o && !rc) {
        *link = o->next;
        atomic_fetch_sub(&owned_count,1);
    }
    keel_lightlock_unlock(&fd_gate);
    if (o && !rc) {
        kova_txn_end(o->ticket);
        free(o);
    }
    return rc;
}
int32_t kova_fd_close_generation(int64_t fd, uint64_t expected) {
    return kova_pal_socket_close_gen(fd, expected);
}
int32_t kova_pal_socket_close(int64_t fd) {
    keel_lightlock_lock(&fd_gate);
    fd_owner_t *o = *fd_link(fd);
    uint64_t issued = o ? o->close_generation : 0;
    keel_lightlock_unlock(&fd_gate);
    return kova_pal_socket_close_gen(fd, issued);
}

#include "kova/runtime/rt_internal.h"
#include "rt_stackless_internal.h"
#include <limits.h>

static KEEL_THREAD_LOCAL uintptr_t active_offload;
uintptr_t *kova_pal_active_offload(void) { return &active_offload; }
bool kova_pal_on_coroutine(void) { return keel_current_carrier().hooks->is_coro; }

static _Atomic(uintptr_t) io_singletons[3];
uintptr_t kova_pal_io_once(int32_t index, uintptr_t (*initialize)(void)) {
    _Atomic(uintptr_t) *cell = &io_singletons[index];
    uintptr_t value = atomic_load_explicit(cell, memory_order_acquire);
    if (value == 0 && atomic_compare_exchange_strong_explicit(cell, &value, 1, memory_order_acquire,
                                                              memory_order_acquire)) {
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

uint64_t kova_pal_cancel_deadline(const keel_cancel_state_t* cancel) {
    return cancel && cancel->deadline_ns > 0 ? (uint64_t)cancel->deadline_ns : 0;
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
    if (!storage || !events || count == 0 || count > (uint32_t)INT32_MAX) return -1;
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
    /* Windows WSAPoll does not count POLLNVAL in its return value (it can even
     * return 0 while setting POLLNVAL on a closed handle), so scan all entries
     * up to count while compacting ready events into events[0..written).
     * Because i >= 1 and written increments at most once per i, written < i always. */
    uint32_t written = 0;
    for (uint32_t i = 1; i < count; ++i) {
        short mask = fds[i].revents;
        if (!mask) continue;
        uint32_t ready_events =
            (mask & (POLLRDNORM | POLLERR | POLLHUP | POLLNVAL) ? KEEL_REACTOR_READ : 0) |
            (mask & (POLLWRNORM | POLLERR | POLLHUP | POLLNVAL) ? KEEL_REACTOR_WRITE : 0);
        if (!ready_events) continue;
        events[written++] = (kova_pal_poll_event){
            events[i].fd,
            events[i].generation,
            ready_events,
            mask & POLLNVAL ? KEEL_IO_CLOSED : KEEL_IO_OK
        };
    }
    return (int32_t)written;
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
#define KOVA_POLL_READY_CAP 64
int32_t kova_pal_poll_kind(void) { return 1; }

static bool eventfd_signal(int fd) {
    uint64_t one = 1;
    ssize_t n;
    do { n = write(fd, &one, sizeof(one)); } while (n < 0 && errno == EINTR);
    /* The shard latches success for this poll epoch. Saturation means a
       wake is already readable. All other errors must allow a retry. */
    if (n < 0) return errno == EAGAIN;
    return (size_t)n == sizeof(one);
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
bool kova_pal_poll_signal(const intptr_t handles[3]) { return eventfd_signal((int)handles[1]); }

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
    struct epoll_event ready[KOVA_POLL_READY_CAP];
    int rc = keel_pal_epoll_wait_tiered((int)handles[0], ready, KOVA_POLL_READY_CAP, ns);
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
#define KOVA_POLL_READY_CAP 64
int32_t kova_pal_poll_kind(void) { return 2; }

enum {
    KOVA_KQUEUE_MAX_FILTERS_PER_CHANGE = 2,
    KOVA_KQUEUE_PENDING_CAP = 128,
    KOVA_KQUEUE_MAX_CHANGE_BATCH = KOVA_KQUEUE_PENDING_CAP / KOVA_KQUEUE_MAX_FILTERS_PER_CHANGE,
};

static int kqueue_changes(int fd, const struct kevent* ev, int count) {
    int rc;
    do { rc = kevent(fd, ev, count, NULL, 0, NULL); } while (rc < 0 && errno == EINTR);
    return rc;
}

static int kqueue_change(int fd, struct kevent* ev) {
    return kqueue_changes(fd, ev, 1);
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
            (change->enabled & bit ? EV_ENABLE | EV_DISPATCH : EV_ADD | EV_ENABLE | EV_DISPATCH);
        EV_SET(&out[count], (uintptr_t)change->fd,
            bit == KEEL_REACTOR_READ ? EVFILT_READ : EVFILT_WRITE, flags, 0, 0, (void*)change->generation);
        ++count;
    }
    return count;
}

static uint32_t kqueue_filter_events(int filter) {
    return filter == EVFILT_READ ? KEEL_REACTOR_READ
         : filter == EVFILT_WRITE ? KEEL_REACTOR_WRITE : 0;
}

static kova_pal_poll_event kqueue_event(const struct kevent* event) {
    return (kova_pal_poll_event){0, (uintptr_t)event->udata,
        kqueue_filter_events(event->filter),
        event->flags & EV_ERROR ? poll_error((int)event->data) : KEEL_IO_OK};
}

static void kqueue_record_receipt(kova_pal_poll_event* events, int* event_count,
                                  const struct kevent* event) {
    if (!(event->flags & EV_ERROR)) {
        if (*event_count < KOVA_POLL_READY_CAP) events[(*event_count)++] = kqueue_event(event);
        return;
    }
    if (event->data == 0) return;
    uint32_t mask = kqueue_filter_events(event->filter);
    uintptr_t generation = (uintptr_t)event->udata;
    for (int i = 0; i < *event_count; ++i) {
        if (events[i].generation != generation) continue;
        events[i].events |= mask;
        if (events[i].status == KEEL_IO_OK) events[i].status = poll_error((int)event->data);
        return;
    }
    if (*event_count < KOVA_POLL_READY_CAP) {
        events[*event_count] = (kova_pal_poll_event){0, generation, mask,
                                                     poll_error((int)event->data)};
        ++*event_count;
    }
}

static int kqueue_register(int fd, struct kevent* pending, int count,
                           kova_pal_poll_event* events, int* event_count) {
    struct kevent receipts[KOVA_POLL_READY_CAP];
    struct timespec zero = {0, 0};
    for (int offset = 0; offset < count; offset += KOVA_POLL_READY_CAP) {
        int chunk = count - offset;
        if (chunk > KOVA_POLL_READY_CAP) chunk = KOVA_POLL_READY_CAP;
        for (int i = 0; i < chunk; ++i) pending[offset + i].flags |= EV_RECEIPT;
        int rc;
        do {
            rc = kevent(fd, pending + offset, chunk, receipts, chunk, &zero);
        } while (rc < 0 && errno == EINTR);
        if (rc < 0) return -1;
        for (int i = 0; i < rc; ++i) {
            kqueue_record_receipt(events, event_count, &receipts[i]);
        }
    }
    return 0;
}

int32_t kova_pal_poll_ctl(const intptr_t handles[3], intptr_t fd, uintptr_t generation,
                         uint32_t events, uint32_t enabled) {
    struct kevent changes[KOVA_KQUEUE_MAX_FILTERS_PER_CHANGE],
                  receipts[KOVA_KQUEUE_MAX_FILTERS_PER_CHANGE];
    bool remove = events == 0;
    kova_pal_poll_change change = {fd, generation, remove ? enabled : events, enabled};
    int count = kqueue_filters(changes, &change, remove);
    if (remove) {
        if (count == 0) return KEEL_IO_OK;
        struct timespec zero = {0};
        while (kevent((int)handles[0], changes, count, receipts, count, &zero) < 0 && errno == EINTR) {}
        return KEEL_IO_OK;
    }
    if (count == 0) return KEEL_IO_OK;
    return kqueue_changes((int)handles[0], changes, count) == 0 ? KEEL_IO_OK : poll_error(errno);
}

int32_t kova_pal_poll_wait(const intptr_t handles[3], const kova_pal_poll_change* changes,
                          int32_t count, kova_pal_poll_event* events, uint64_t ns) {
    if (count < 0 || count > KOVA_KQUEUE_MAX_CHANGE_BATCH || (count > 0 && !changes)) {
        return -1;
    }
    struct kevent pending[KOVA_KQUEUE_PENDING_CAP], ready[KOVA_POLL_READY_CAP];
    int n = 0;
    for (int32_t i = 0; i < count; ++i) n += kqueue_filters(pending + n, changes + i, false);
    int event_count = 0;
    if (n && kqueue_register((int)handles[0], pending, n, events, &event_count) != 0) {
        return -1;
    }
    if (event_count >= KOVA_POLL_READY_CAP) return event_count;
    uint64_t wait_ns = event_count ? 0 : ns;
    uint64_t interval = wait_ns > UINT64_C(86400000000000) ? UINT64_C(86400000000000) : wait_ns;
    struct timespec timeout = {(time_t)(interval / 1000000000), (long)(interval % 1000000000)};
    int rc;
    do {
        rc = kevent((int)handles[0], NULL, 0, ready, KOVA_POLL_READY_CAP - event_count,
                    wait_ns == UINT64_MAX ? NULL : &timeout);
    } while (rc < 0 && errno == EINTR && wait_ns == 0);
    if (rc < 0) return errno == EINTR ? -2 : -1;
    for (int i = 0; i < rc; ++i) {
        events[event_count + i] = kqueue_event(&ready[i]);
    }
    return event_count + rc;
}
#endif
#endif
