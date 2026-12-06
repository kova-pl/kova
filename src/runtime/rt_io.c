#if defined(_WIN32)
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <winternl.h>
#include <io.h>
#endif

#include <errno.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include "keel/runtime/rt_io.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_net_public.h"
#if !defined(_WIN32)
#include <fcntl.h>
#include <sys/stat.h>
#endif
#if defined(__linux__)
#include <linux/io_uring.h>
#include <sys/epoll.h>
#include <sys/eventfd.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <unistd.h>
#elif !defined(_WIN32)
#include <aio.h>
#include <sys/event.h>
#define KEEL_REACTOR_KQUEUE 1
#include <unistd.h>
#endif

bool keel_io_engine_init(keel_io_engine_t* eng) {
    memset(eng, 0, sizeof(*eng));
#if defined(__linux__)
    eng->epoll_fd = epoll_create1(EPOLL_CLOEXEC);
    return eng->epoll_fd >= 0;
#elif defined(__APPLE__) || defined(__FreeBSD__)
    eng->epoll_fd = kqueue();
    if (eng->epoll_fd >= 0) {
        (void)fcntl(eng->epoll_fd, F_SETFD, FD_CLOEXEC);
    }
    return eng->epoll_fd >= 0;
#elif defined(_WIN32)
    eng->epoll_fd = 1;
    eng->watch_count = 0;
    return true;
#else
    eng->epoll_fd = -1;
    return false;
#endif
}

void keel_io_engine_destroy(keel_io_engine_t* eng) {
    if (!eng) return;
#if defined(_WIN32)
    eng->epoll_fd = -1;
    eng->watch_count = 0;
#else
    if (eng->epoll_fd >= 0) {
        close(eng->epoll_fd);
        eng->epoll_fd = -1;
    }
#endif
}

bool keel_io_engine_watch_read(keel_io_engine_t* eng, int fd, void* tag) {
    if (!eng || eng->epoll_fd < 0 || fd < 0) return false;
#if defined(__linux__)
    struct epoll_event ev;
    memset(&ev, 0, sizeof(ev));
    ev.events = EPOLLIN;
    ev.data.ptr = tag;
    eng->submitted_ops++;
    return epoll_ctl(eng->epoll_fd, EPOLL_CTL_ADD, fd, &ev) == 0;
#elif defined(__APPLE__) || defined(__FreeBSD__)
    struct kevent ev;
    EV_SET(&ev, (uintptr_t)fd, EVFILT_READ, EV_ADD | EV_ENABLE, 0, 0, tag);
    eng->submitted_ops++;
    return kevent(eng->epoll_fd, &ev, 1, NULL, 0, NULL) == 0;
#elif defined(_WIN32)
    if (eng->watch_count >= 32) return false;
    eng->watches[eng->watch_count].fd = fd;
    eng->watches[eng->watch_count].tag = tag;
    eng->watch_count++;
    eng->submitted_ops++;
    return true;
#else
    (void)tag;
    return false;
#endif
}

int keel_io_engine_poll(keel_io_engine_t* eng, void** ready_tags, int max_events, int timeout_ms) {
    if (!eng || eng->epoll_fd < 0 || max_events <= 0) return -1;
#if defined(__linux__)
    struct epoll_event evs[32];
    int cap = max_events < 32 ? max_events : 32;
    int n = epoll_wait(eng->epoll_fd, evs, cap, timeout_ms);
    for (int i = 0; i < n; ++i) {
        if (ready_tags) ready_tags[i] = evs[i].data.ptr;
    }
    return n;
#elif defined(__APPLE__) || defined(__FreeBSD__)
    struct kevent evs[32];
    int cap = max_events < 32 ? max_events : 32;
    struct timespec ts;
    struct timespec* tsp = NULL;
    if (timeout_ms >= 0) {
        ts.tv_sec = timeout_ms / 1000;
        ts.tv_nsec = (timeout_ms % 1000) * 1000000L;
        tsp = &ts;
    }
    int n = kevent(eng->epoll_fd, NULL, 0, evs, cap, tsp);
    for (int i = 0; i < n; ++i) {
        if (ready_tags) ready_tags[i] = evs[i].udata;
    }
    return n;
#elif defined(_WIN32)
    int cap = max_events < 32 ? max_events : 32;
    int elapsed = 0;
    for (;;) {
        int found = 0;
        for (int i = 0; i < eng->watch_count && found < cap; ++i) {
            int fd = eng->watches[i].fd;
            HANDLE h = (HANDLE)_get_osfhandle(fd);
            if (h != INVALID_HANDLE_VALUE) {
                DWORD avail = 0;
                if (PeekNamedPipe(h, NULL, 0, NULL, &avail, NULL)) {
                    if (avail > 0) {
                        if (ready_tags) ready_tags[found] = eng->watches[i].tag;
                        found++;
                    }
                } else {
                    if (ready_tags) ready_tags[found] = eng->watches[i].tag;
                    found++;
                }
            }
        }
        if (found > 0 || timeout_ms == 0 || (timeout_ms > 0 && elapsed >= timeout_ms)) {
            return found;
        }
        Sleep(1);
        elapsed += 1;
    }
#else
    (void)ready_tags;
    (void)timeout_ms;
    return -1;
#endif
}

keel_io_err_t keel_io_engine_close_shielded(keel_io_engine_t* eng, int* fd_slot) {
    if (!fd_slot || *fd_slot < 0) return KEEL_IO_OK;  // Idempotent close!
#if defined(_WIN32)
    if (eng) {
        int remaining = 0;
        for (int i = 0; i < eng->watch_count; ++i) {
            if (eng->watches[i].fd != *fd_slot) eng->watches[remaining++] = eng->watches[i];
        }
        eng->watch_count = remaining;
    }
    _close(*fd_slot);
#else
    close(*fd_slot);
#endif
    *fd_slot = -1;
    if (eng) eng->shielded_closes++;
    return KEEL_IO_OK;
}

keel_io_err_t keel_io_read_all_bounded(keel_reader_t r, uint8_t* out_buf, size_t max_bytes, size_t* out_len) {
    size_t total = 0;
    for (;;) {
        uint8_t tmp[64];
        size_t chunk_cap = sizeof(tmp);
        size_t n = 0;
        keel_io_err_t err = r.read(r.ctx, tmp, chunk_cap, &n);
        if (err == KEEL_IO_EOF || (err == KEEL_IO_OK && n == 0)) {
            if (out_len) *out_len = total;
            return KEEL_IO_OK;
        }
        if (err != KEEL_IO_OK) {
            if (out_len) *out_len = total;
            return err;
        }
        if (total + n > max_bytes) {
            if (out_len) *out_len = total;
            return KEEL_IO_LIMIT_EXCEEDED;
        }
        if (out_buf) memcpy(out_buf + total, tmp, n);
        total += n;
    }
}

keel_transfer_err_t keel_io_write_all(keel_writer_t w, const uint8_t* data, size_t len, const keel_cancel_state_t* cancel) {
    keel_transfer_err_t res = {0, KEEL_IO_OK};
    while (res.transferred < len) {
        if (cancel && keel_cancel_is_canceled(cancel)) {
            res.cause = KEEL_IO_CANCELED;
            return res;
        }
        size_t n = 0;
        keel_io_err_t err = w.write(w.ctx, data + res.transferred, len - res.transferred, &n);
        res.transferred += n;
        if (err != KEEL_IO_OK) {
            res.cause = err;
            return res;
        }
        if (n == 0) {
            res.cause = KEEL_IO_CLOSED;
            return res;
        }
    }
    return res;
}

void keel_conn_pool_init(keel_conn_pool_t* pool, size_t cap) {
    memset(pool, 0, sizeof(*pool));
    pool->cap = cap <= KEEL_CONN_POOL_MAX ? cap : KEEL_CONN_POOL_MAX;
}

int keel_conn_pool_acquire(keel_conn_pool_t* pool, int (*factory)(void)) {
    for (size_t i = 0; i < pool->cap; ++i) {
        if (pool->slots[i].alive && !pool->slots[i].in_use && !pool->slots[i].tainted) {
            pool->slots[i].in_use = true;
            pool->reused_count++;
            return (int)i;
        }
    }
    for (size_t i = 0; i < pool->cap; ++i) {
        if (!pool->slots[i].alive) {
            int fd = factory ? factory() : (int)(100 + i);
            if (fd < 0) return -1;
            pool->slots[i].fd = fd;
            pool->slots[i].alive = true;
            pool->slots[i].in_use = true;
            pool->slots[i].tainted = false;
            return (int)i;
        }
    }
    return -1;
}

void keel_conn_pool_mark_tainted(keel_conn_pool_t* pool, int slot_idx) {
    if (slot_idx >= 0 && (size_t)slot_idx < pool->cap) {
        pool->slots[slot_idx].tainted = true;
    }
}

void keel_conn_pool_release(keel_conn_pool_t* pool, int slot_idx, void (*destroy_fn)(int fd)) {
    if (slot_idx < 0 || (size_t)slot_idx >= pool->cap) return;
    keel_conn_slot_t* s = &pool->slots[slot_idx];
    s->in_use = false;
    if (s->tainted) {
        if (destroy_fn && s->fd >= 0) destroy_fn(s->fd);
        s->fd = -1;
        s->alive = false;
        s->tainted = false;
        pool->evicted_tainted_count++;
    }
}

#if defined(_WIN32)
typedef SOCKET keel_socket_t;
typedef int keel_socklen_t;
#define KEEL_INVALID_SOCKET INVALID_SOCKET
static int socket_error(void) { return WSAGetLastError(); }
static bool socket_interrupted(int error) { return error == WSAEINTR; }
static bool socket_would_block(int error) { return error == WSAEWOULDBLOCK; }
static bool socket_connecting(int error) { return error == WSAEINPROGRESS || error == WSAEALREADY; }
static void socket_close_native(keel_socket_t fd) { closesocket(fd); }
static bool socket_nonblocking(keel_socket_t fd) {
    u_long enabled = 1;
    return ioctlsocket(fd, FIONBIO, &enabled) == 0;
}
#else
#include <arpa/inet.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
typedef int keel_socket_t;
typedef socklen_t keel_socklen_t;
#define KEEL_INVALID_SOCKET (-1)
static int socket_error(void) { return errno; }
static bool socket_interrupted(int error) { return error == EINTR; }
static bool socket_would_block(int error) { return error == EAGAIN || error == EWOULDBLOCK; }
static bool socket_connecting(int error) { return error == EINPROGRESS || error == EALREADY; }
static void socket_close_native(keel_socket_t fd) { close(fd); }
static bool socket_nonblocking(keel_socket_t fd) {
    int flags = fcntl(fd, F_GETFL);
    return flags >= 0 && fcntl(fd, F_SETFL, flags | O_NONBLOCK) == 0;
}
#endif

#if defined(MSG_NOSIGNAL)
#define KEEL_SEND_FLAGS MSG_NOSIGNAL
#else
#define KEEL_SEND_FLAGS 0
#endif

#define KEEL_SOCKET_READ_LIMIT (16 * 1024 * 1024)
#define KEEL_UDP_PAYLOAD_LIMIT 65507

#if defined(__APPLE__)
/* Two kqueue shards gave lower P99 at 64 persistent connections. */
enum { DEFAULT_REACTOR_SHARDS = 2 };
#else
enum { DEFAULT_REACTOR_SHARDS = 4 };
#endif
static keel_reactor_t* default_reactor;
static keel_reactor_t* reactor_create_shards(size_t count);

#if defined(_WIN32)
static INIT_ONCE default_reactor_once = INIT_ONCE_STATIC_INIT;
static BOOL CALLBACK init_default_reactor(PINIT_ONCE once, PVOID arg, PVOID* context) {
    (void)once; (void)arg; (void)context;
    default_reactor = reactor_create_shards(DEFAULT_REACTOR_SHARDS);
    return TRUE;
}
keel_reactor_t* keel_default_reactor(void) {
    return InitOnceExecuteOnce(&default_reactor_once, init_default_reactor, NULL, NULL)
           ? default_reactor : NULL;
}
#else
static pthread_once_t default_reactor_once = PTHREAD_ONCE_INIT;
static void init_default_reactor(void) { default_reactor = reactor_create_shards(DEFAULT_REACTOR_SHARDS); }
keel_reactor_t* keel_default_reactor(void) {
    return pthread_once(&default_reactor_once, init_default_reactor) == 0 ? default_reactor : NULL;
}
#endif

static bool socket_wait(keel_socket_t fd, unsigned events) {
    // The reactor uses the current cancellation token's deadline when set.
    return keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)fd, events,
                                keel_cancel_current(), 0) == KEEL_IO_OK;
}

static bool socket_set_option(keel_socket_t fd, int level, int option) {
    const int enabled = 1;
    return setsockopt(fd, level, option, (const char*)&enabled, sizeof(enabled)) == 0;
}

static bool socket_configure_stream(keel_socket_t fd) {
#if defined(SO_NOSIGPIPE)
    if (!socket_set_option(fd, SOL_SOCKET, SO_NOSIGPIPE)) return false;
#endif
    return socket_set_option(fd, IPPROTO_TCP, TCP_NODELAY);
}

static struct sockaddr_in loopback_address(int64_t port) {
    struct sockaddr_in addr = {0};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = htons((uint16_t)port);
    return addr;
}

static keel_socket_t open_loopback_socket(int type) {
    if (!keel_default_reactor()) return KEEL_INVALID_SOCKET;
    keel_socket_t fd = socket(AF_INET, type, 0);
    if (fd != KEEL_INVALID_SOCKET && !socket_nonblocking(fd)) {
        socket_close_native(fd);
        return KEEL_INVALID_SOCKET;
    }
    return fd;
}

int64_t keel_tcp_listen_loopback(int64_t port_hint) {
    if (!keel_cap_require(KEEL_CAP_NET_LISTEN)) return -1;
    (void)port_hint;  // The legacy TCP listener always chooses an ephemeral port.
    keel_socket_t fd = open_loopback_socket(SOCK_STREAM);
    if (fd == KEEL_INVALID_SOCKET) return -1;
    struct sockaddr_in addr = loopback_address(0);
    if (socket_set_option(fd, SOL_SOCKET, SO_REUSEADDR) &&
        bind(fd, (struct sockaddr*)&addr, sizeof(addr)) == 0 && listen(fd, SOMAXCONN) == 0) {
        return (int64_t)fd;
    }
    socket_close_native(fd);
    return -1;
}

int64_t keel_tcp_local_port(int64_t fd) {
    struct sockaddr_in addr;
    keel_socklen_t len = sizeof(addr);
    if (fd < 0 || getsockname((keel_socket_t)fd, (struct sockaddr*)&addr, &len) != 0) return -1;
    return (int64_t)ntohs(addr.sin_port);
}

int64_t keel_tcp_connect_loopback(int64_t port) {
    if (port <= 0 || !keel_net_egress_check("127.0.0.1", port)) return -1;
    keel_socket_t fd = open_loopback_socket(SOCK_STREAM);
    if (fd == KEEL_INVALID_SOCKET) return -1;
    struct sockaddr_in addr = loopback_address(port);
    if (!socket_configure_stream(fd)) goto failed;
    if (connect(fd, (struct sockaddr*)&addr, sizeof(addr)) == 0) return (int64_t)fd;
    int error = socket_error();
    if (socket_connecting(error) || socket_would_block(error) || socket_interrupted(error)) {
        keel_socklen_t len = sizeof(error);
        if (socket_wait(fd, KEEL_REACTOR_WRITE) &&
            getsockopt(fd, SOL_SOCKET, SO_ERROR, (char*)&error, &len) == 0 && error == 0) {
            return (int64_t)fd;
        }
    }
failed:
    keel_tcp_close((int64_t)fd);
    return -1;
}

int64_t keel_tcp_accept(int64_t listen_fd) {
    if (listen_fd < 0) return -1;
    keel_socket_t fd = (keel_socket_t)listen_fd;
    for (;;) {
        keel_socket_t accepted = accept(fd, NULL, NULL);
        if (accepted != KEEL_INVALID_SOCKET) {
            if (socket_nonblocking(accepted) && socket_configure_stream(accepted)) {
                return (int64_t)accepted;
            }
            socket_close_native(accepted);
            return -1;
        }
        int error = socket_error();
        if (socket_interrupted(error)) continue;
        if (!socket_would_block(error) || !socket_wait(fd, KEEL_REACTOR_READ)) return -1;
    }
}

int64_t keel_tcp_send_bytes(int64_t fd, const char* data, int64_t len) {
    if (fd < 0 || len < 0 || (uint64_t)len > SIZE_MAX || (!data && len > 0)) return -1;
    int64_t sent = 0;
    while (sent < len) {
        int count = len - sent > INT_MAX ? INT_MAX : (int)(len - sent);
        int64_t n = send((keel_socket_t)fd, data + sent, count, KEEL_SEND_FLAGS);
        if (n > 0) {
            sent += n;
        } else {
            if (n == 0) return -1;
            int error = socket_error();
            if (socket_interrupted(error)) continue;
            if (!socket_would_block(error) || !socket_wait((keel_socket_t)fd, KEEL_REACTOR_WRITE)) {
                return -1;
            }
        }
    }
    return sent;
}

int64_t keel_tcp_send_str(int64_t fd, const char* text) {
    return text ? keel_tcp_send_bytes(fd, text, (int64_t)strlen(text)) : -1;
}

int64_t keel_tcp_recv_bytes(int64_t fd, char* data, int64_t len, int32_t peek) {
    if (fd < 0 || len < 0 || (!data && len > 0)) return -1;
    if (len == 0) return 0;
    int count = len > INT_MAX ? INT_MAX : (int)len;
    for (;;) {
        int64_t n = recv((keel_socket_t)fd, data, count, peek ? MSG_PEEK : 0);
        if (n >= 0) return n;
        int error = socket_error();
        if (socket_interrupted(error)) continue;
        if (!socket_would_block(error) || !socket_wait((keel_socket_t)fd, KEEL_REACTOR_READ)) return -1;
    }
}

static size_t socket_readable_size(keel_socket_t fd) {
#if defined(_WIN32)
    u_long pending;
    if (ioctlsocket(fd, FIONREAD, &pending) == 0 && pending > 0) return (size_t)pending;
#else
    int pending;
    if (ioctl(fd, FIONREAD, &pending) == 0 && pending > 0) return (size_t)pending;
#endif
    return 1;
}

const char* keel_tcp_recv_chunk(int64_t fd, int64_t max_bytes) {
    if (fd < 0 || max_bytes <= 0) return "";
    if (max_bytes > KEEL_SOCKET_READ_LIMIT) max_bytes = KEEL_SOCKET_READ_LIMIT;
    // Probe before allocating. This avoids a full budget charge for a small
    // chunk or for EOF, even when the caller passes a large bound.
    char first;
    if (keel_tcp_recv_bytes(fd, &first, 1, 1) <= 0) return "";
    size_t capacity = socket_readable_size((keel_socket_t)fd);
    if (capacity > (size_t)max_bytes) capacity = (size_t)max_bytes;
    char* out = keel_rt_alloc_cstr(capacity);
    if (!out) return "";
    int64_t n = keel_tcp_recv_bytes(fd, out, (int64_t)capacity, 0);
    if (n <= 0) {
        if (!keel_mem_has_scoped_arena()) free(out);
        return "";
    }
    out[n] = '\0';
    return out;
}

const char* keel_tcp_recv_str(int64_t fd, int64_t max_bytes) {
    return keel_tcp_recv_chunk(fd, max_bytes);
}

#define KEEL_HTTP_HEAD_LIMIT (32 * 1024)

static bool tcp_read_exact(int64_t fd, char* data, size_t size) {
    while (size) {
        int64_t n = keel_tcp_recv_bytes(fd, data, (int64_t)size, 0);
        if (n <= 0) return false;
        data += n;
        size -= (size_t)n;
    }
    return true;
}

static bool http_field_is(const char* name, size_t size, const char* lower) {
    if (size != strlen(lower)) return false;
    for (size_t i = 0; i < size; ++i) {
        char c = name[i];
        if (c >= 'A' && c <= 'Z') c += 'a' - 'A';
        if (c != lower[i]) return false;
    }
    return true;
}

static const char http_token_chars[] =
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!#$%&'*+-.^_`|~";

static bool http_field_value_valid(const char* value, size_t size) {
    for (size_t i = 0; i < size; ++i) {
        unsigned char c = (unsigned char)value[i];
        if ((c < 32 && c != '\t') || c == 127) return false;
    }
    return true;
}

int32_t keel_http_field_value_valid(const char* value) {
    return !value || http_field_value_valid(value, strlen(value));
}

/* Numeric codes are shared with std.http's header inspection. */
enum {
    HTTP_FIELD_INVALID = -1,
    HTTP_FIELD_OTHER = 0,
    HTTP_FIELD_CONTENT_LENGTH,
    HTTP_FIELD_TRANSFER_ENCODING,
    HTTP_FIELD_HOST,
    HTTP_FIELD_CONTENT_TYPE,
    HTTP_FIELD_CONNECTION,
};

int32_t keel_http_header_kind(const char* headers, int64_t start, int64_t colon, int64_t end) {
    if (!headers || start < 0 || colon <= start || end <= colon ||
        (uint64_t)end > strlen(headers) || headers[colon] != ':') return HTTP_FIELD_INVALID;
    const char* name = headers + start;
    size_t size = (size_t)(colon - start);
    if (strspn(name, http_token_chars) != size ||
        !http_field_value_valid(headers + colon + 1, (size_t)(end - colon - 1))) {
        return HTTP_FIELD_INVALID;
    }
    if (http_field_is(name, size, "content-length")) return HTTP_FIELD_CONTENT_LENGTH;
    if (http_field_is(name, size, "transfer-encoding")) return HTTP_FIELD_TRANSFER_ENCODING;
    if (http_field_is(name, size, "host")) return HTTP_FIELD_HOST;
    if (http_field_is(name, size, "content-type")) return HTTP_FIELD_CONTENT_TYPE;
    if (http_field_is(name, size, "connection")) return HTTP_FIELD_CONNECTION;
    return HTTP_FIELD_OTHER;
}

static bool http_content_length(const char* first, const char* end, size_t* out) {
    while (first < end && (*first == ' ' || *first == '\t')) ++first;
    while (end > first && (end[-1] == ' ' || end[-1] == '\t')) --end;
    if (first == end) return false;
    size_t length = 0;
    for (const char* p = first; p < end; ++p) {
        unsigned digit = (unsigned)(*p - '0');
        if (digit > 9 || length > (SIZE_MAX - digit) / 10) return false;
        length = length * 10 + digit;
    }
    *out = length;
    return true;
}

static bool http_body_size(const char* head, size_t size, bool head_request, size_t* body) {
    const char* end = head + size;
    const char* line_end = memchr(head, '\r', size);
    if (!line_end || line_end[1] != '\n') return false;
    bool response = line_end - head >= 12 && memcmp(head, "HTTP/1.1 ", 9) == 0;
    if (!response && (line_end - head < 9 || memcmp(line_end - 9, " HTTP/1.1", 9) != 0)) {
        return false;
    }
    size_t length = 0;
    bool has_length = false;
    for (const char* line = line_end + 2; line < end - 2; line = line_end + 2) {
        line_end = memchr(line, '\r', (size_t)(end - line));
        if (!line_end || line_end[1] != '\n') return false;
        if (memchr(line, '\n', (size_t)(line_end - line))) return false;
        const char* colon = memchr(line, ':', (size_t)(line_end - line));
        if (!colon || colon == line) return false;
        size_t name_size = (size_t)(colon - line);
        if (http_field_is(line, name_size, "transfer-encoding")) return false;
        if (http_field_is(line, name_size, "content-length")) {
            if (has_length || !http_content_length(colon + 1, line_end, &length)) return false;
            has_length = true;
        }
    }
    if (response) {
        int status = (head[9] - '0') * 100 + (head[10] - '0') * 10 + (head[11] - '0');
        if (head_request || status < 200 || status == 204 || status == 205 || status == 304) {
            length = 0;
        }
    }
    *body = length;
    return true;
}

static const char* tcp_recv_http_frame(int64_t fd, int64_t max_bytes, bool head_request) {
    if (fd < 0 || max_bytes <= 0) return NULL;
    if (max_bytes > KEEL_SOCKET_READ_LIMIT) max_bytes = KEEL_SOCKET_READ_LIMIT;
    char head[KEEL_HTTP_HEAD_LIMIT];
    size_t max_head = (size_t)max_bytes < sizeof(head) ? (size_t)max_bytes : sizeof(head);
    size_t used = 0;
    bool complete = false;
    while (used < max_head && !complete) {
        int64_t n = keel_tcp_recv_bytes(fd, head + used, (int64_t)(max_head - used), 1);
        if (n <= 0) return n == 0 && used == 0 ? "" : NULL;
        size_t end = used + (size_t)n;
        size_t scan = used > 3 ? used - 3 : 0;
        for (; scan + 4 <= end; ++scan) {
            if (memcmp(head + scan, "\r\n\r\n", 4) == 0) {
                end = scan + 4;
                complete = true;
                break;
            }
        }
        // Consume only the header prefix. Body reads then request exactly
        // Content-Length bytes, leaving pipelined messages in the socket.
        if (!tcp_read_exact(fd, head + used, end - used)) return NULL;
        used = end;
    }
    size_t body;
    if (!complete || memchr(head, '\0', used) ||
        !http_body_size(head, used, head_request, &body) || body > (size_t)max_bytes - used) {
        return NULL;
    }
    char* out = keel_rt_alloc_cstr(used + body);
    if (!out) return NULL;
    memcpy(out, head, used);
    if (!tcp_read_exact(fd, out + used, body) || memchr(out + used, '\0', body)) {
        if (!keel_mem_has_scoped_arena()) free(out);
        return NULL;
    }
    out[used + body] = '\0';
    return out;
}

const char* keel_tcp_recv_http(int64_t fd, int64_t max_bytes) {
    return tcp_recv_http_frame(fd, max_bytes, false);
}

const char* keel_tcp_recv_http_response(int64_t fd, int64_t max_bytes, int32_t head_request) {
    return tcp_recv_http_frame(fd, max_bytes, head_request != 0);
}

extern void keel_trap(const char* message);

/* HTTP parsing returns independent strings with the same lifetime as
 * concatenation and receive buffers. */
const char* keel_http_slice(const char* text, int64_t start, int64_t end) {
    if (!text || start < 0 || start >= end || (uint64_t)end > strlen(text)) return "";
    size_t len = (size_t)(end - start);
    char* out = keel_rt_alloc_cstr(len);
    if (!out) {
        keel_trap("out of memory slicing HTTP message");
        return "";
    }
    memcpy(out, text + start, len);
    out[len] = '\0';
    return out;
}

typedef struct {
    int64_t fd;
    int64_t request_flags;
    size_t rpos;
    size_t rlen;
    char rbuf[16384];
    char wbuf[KEEL_HTTP_HEAD_LIMIT + 1];
    char host_header[];
} http_conn_t;

int64_t keel_http_conn_create_for_host(int64_t fd, const char* host) {
    const size_t host_len = host ? strlen(host) : 0;
    if (host_len > KEEL_HTTP_HEAD_LIMIT - sizeof("Host: []:")) {
        keel_tcp_close(fd);
        return 0;
    }
    const size_t header_size = host ? host_len + sizeof("Host: []:") : 1;
    http_conn_t* conn = malloc(sizeof(*conn) + header_size);
    if (conn) {
        conn->fd = fd;
        conn->request_flags = 1;
        conn->rpos = conn->rlen = 0;
        if (host) {
            snprintf(conn->host_header, header_size, strchr(host, ':') ? "Host: [%s]:" : "Host: %s:", host);
        } else {
            conn->host_header[0] = '\0';
        }
    } else {
        keel_tcp_close(fd);
    }
    return (int64_t)(intptr_t)conn;
}

int64_t keel_http_conn_create(int64_t fd) {
    return keel_http_conn_create_for_host(fd, NULL);
}

/* An empty buffer is normalized when consuming it. Compact only when the
 * unconsumed suffix reaches the end of the inline buffer. */
static int64_t http_conn_fill(http_conn_t* conn) {
    if (conn->rlen == sizeof(conn->rbuf) && conn->rpos) {
        conn->rlen -= conn->rpos;
        memmove(conn->rbuf, conn->rbuf + conn->rpos, conn->rlen);
        conn->rpos = 0;
    }
    int64_t n = keel_tcp_recv_bytes(conn->fd, conn->rbuf + conn->rlen,
                                    (int64_t)(sizeof(conn->rbuf) - conn->rlen), 0);
    if (n > 0) conn->rlen += (size_t)n;
    return n;
}

static void http_conn_consume(http_conn_t* conn, size_t used) {
    conn->rpos += used;
    if (conn->rpos == conn->rlen) conn->rpos = conn->rlen = 0;
}

/* Keep scanning offsets relative to the start of the frame so compaction
 * and promotion to a spill buffer don't restart the search. */
static bool http_conn_scan_head(const char* data, size_t size, size_t* scan,
                                size_t* line_start, size_t* head_size) {
    while (*scan < size) {
        const char* lf = memchr(data + *scan, '\n', size - *scan);
        if (!lf) break;
        size_t at = (size_t)(lf - data);
        if (at == *line_start || lf[-1] != '\r') return false;
        size_t line_size = at - *line_start - 1;
        if (*line_start) {
            if (!line_size) {
                *head_size = at + 1;
                return true;
            }
            const char* line = data + *line_start;
            size_t name = strspn(line, http_token_chars); /* Stops at or before the CR. */
            if (!name || line[name] != ':') return false;
        } else if (line_size >= 9 && memcmp(data, "HTTP/1.1 ", 9) == 0) {
            if (line_size < 12) return false;
            for (size_t i = 9; i < 12; ++i) {
                if (data[i] < '0' || data[i] > '9') return false;
            }
        }
        *line_start = *scan = at + 1;
    }
    *scan = size;
    return true;
}

static const char* http_conn_recv_frame(http_conn_t* conn, int64_t max_bytes, bool head_request) {
    if (!conn || conn->fd < 0 || max_bytes <= 0) return NULL;
    if (max_bytes > KEEL_SOCKET_READ_LIMIT) max_bytes = KEEL_SOCKET_READ_LIMIT;
    size_t limit = (size_t)max_bytes;
    size_t head_limit = limit < KEEL_HTTP_HEAD_LIMIT ? limit : KEEL_HTTP_HEAD_LIMIT;
    size_t head = 0;
    size_t scan = 0, line_start = 0, used = 0;
    char* spill = NULL;
    const char* data;
    for (;;) {
        data = spill ? spill : conn->rbuf + conn->rpos;
        if (!spill) used = conn->rlen - conn->rpos;
        size_t scan_end = used < head_limit ? used : head_limit;
        if (!http_conn_scan_head(data, scan_end, &scan, &line_start, &head)) goto fail;
        if (head) break;
        if (used >= head_limit) goto fail;

        if (!spill && used == sizeof(conn->rbuf)) {
            spill = malloc(head_limit);
            if (!spill) goto fail;
            memcpy(spill, data, used);
        }
        if (spill) {
            int64_t n = keel_tcp_recv_bytes(conn->fd, spill + used, (int64_t)(head_limit - used), 0);
            if (n <= 0) goto fail;
            used += (size_t)n;
        } else {
            int64_t n = http_conn_fill(conn);
            if (n <= 0) return n == 0 && used == 0 ? "" : NULL;
        }
    }

    size_t body;
    if (memchr(data, '\0', head) || !http_body_size(data, head, head_request, &body) ||
        body > limit - head) goto fail;
    size_t total = head + body;
    if (!spill && total <= sizeof(conn->rbuf)) {
        while (used < total) {
            if (http_conn_fill(conn) <= 0) goto fail;
            used = conn->rlen - conn->rpos;
        }
        data = conn->rbuf + conn->rpos;
    }

    /* For large bodies, read the rest straight into the final allocation.
     * Exact-size reads stop at the next message boundary. */
    char* out = keel_rt_alloc_cstr(total);
    if (!out) goto fail;
    size_t from_buffer = used < total ? used : total;
    memcpy(out, data, from_buffer);
    if ((from_buffer < total && !tcp_read_exact(conn->fd, out + from_buffer, total - from_buffer)) ||
        memchr(out + head, '\0', body)) {
        if (!keel_mem_has_scoped_arena()) free(out);
        goto fail;
    }
    out[total] = '\0';
    if (spill) {
        /* Spill starts after a full inline buffer with no separator. The
         * suffix after that separator always fits back into the inline buffer. */
        conn->rpos = 0;
        conn->rlen = used - from_buffer;
        memcpy(conn->rbuf, spill + from_buffer, conn->rlen);
        free(spill);
    } else {
        http_conn_consume(conn, from_buffer);
    }
    return out;

fail:
    free(spill);
    return NULL;
}

const char* keel_http_conn_recv_http(int64_t handle, int64_t max_bytes) {
    return http_conn_recv_frame((http_conn_t*)(intptr_t)handle, max_bytes, false);
}

const char* keel_http_conn_recv_http_response(int64_t handle, int64_t max_bytes, int32_t head_request) {
    return http_conn_recv_frame((http_conn_t*)(intptr_t)handle, max_bytes, head_request != 0);
}

const char* keel_http_conn_recv_chunk(int64_t handle, int64_t max_bytes) {
    http_conn_t* conn = (http_conn_t*)(intptr_t)handle;
    if (!conn || conn->fd < 0 || max_bytes <= 0) return NULL;
    if (conn->rpos == conn->rlen) {
        int64_t n = http_conn_fill(conn);
        if (n <= 0) return n == 0 ? "" : NULL;
    }
    size_t count = conn->rlen - conn->rpos;
    if ((uint64_t)max_bytes < count) count = (size_t)max_bytes;
    const char* data = conn->rbuf + conn->rpos;
    if (memchr(data, '\0', count)) return NULL;
    char* out = keel_rt_alloc_cstr(count);
    if (!out) return NULL;
    memcpy(out, data, count);
    out[count] = '\0';
    http_conn_consume(conn, count);
    return out;
}

int64_t keel_http_conn_send_response(int64_t handle, int64_t status, const char* status_text,
                                     const char* content_type, const char* body, int32_t keep_alive) {
    http_conn_t* conn = (http_conn_t*)(intptr_t)handle;
    if (!conn || conn->fd < 0 || !status_text || !content_type || !body ||
        status < 100 || status > 599 || !keel_http_field_value_valid(status_text) ||
        !keel_http_field_value_valid(content_type)) {
        return -1;
    }
    size_t length = strlen(body);
    bool no_body = status < 200 || status == 204 || status == 205 || status == 304;
    if (no_body && length) return -1;

    const char* type_prefix = *content_type ? "Content-Type: " : "";
    const char* type_end = *content_type ? "\r\n" : "";
    const char* connection = keep_alive ? "keep-alive" : "close";
    int head;
    if (no_body && status != 205) {
        head = snprintf(conn->wbuf, sizeof(conn->wbuf), "HTTP/1.1 %d %s\r\n%s%s%sConnection: %s\r\n\r\n",
                        (int)status, status_text, type_prefix, content_type, type_end, connection);
    } else {
        head = snprintf(conn->wbuf, sizeof(conn->wbuf),
                        "HTTP/1.1 %d %s\r\n%s%s%sContent-Length: %zu\r\nConnection: %s\r\n\r\n",
                        (int)status, status_text, type_prefix, content_type, type_end, length, connection);
    }
    if (head < 0) return -1;
    if ((size_t)head >= sizeof(conn->wbuf)) return -2;
    if (conn->request_flags & 2) length = 0; /* HEAD advertises the corresponding GET length. */
    if ((uint64_t)length > (uint64_t)(INT64_MAX - head)) return -1;
    if (length <= sizeof(conn->wbuf) - (size_t)head) {
        memcpy(conn->wbuf + head, body, length);
        return keel_tcp_send_bytes(conn->fd, conn->wbuf, head + (int64_t)length);
    }
    if (keel_tcp_send_bytes(conn->fd, conn->wbuf, head) < 0 ||
        keel_tcp_send_bytes(conn->fd, body, (int64_t)length) < 0) return -1;
    return head + (int64_t)length;
}

int64_t keel_http_conn_fd(int64_t handle) {
    const http_conn_t* conn = (const http_conn_t*)(intptr_t)handle;
    return conn ? conn->fd : -1;
}

const char* keel_http_conn_host_header(int64_t handle) {
    const http_conn_t* conn = (const http_conn_t*)(intptr_t)handle;
    return conn && conn->host_header[0] ? conn->host_header : "Host: 127.0.0.1:";
}

int64_t keel_http_conn_request_flags(int64_t handle) {
    const http_conn_t* conn = (const http_conn_t*)(intptr_t)handle;
    return conn ? conn->request_flags : 0;
}

void keel_http_conn_set_request_flags(int64_t handle, int64_t flags) {
    http_conn_t* conn = (http_conn_t*)(intptr_t)handle;
    if (conn) conn->request_flags = flags;
}

void keel_http_conn_disconnect(int64_t handle) {
    http_conn_t* conn = (http_conn_t*)(intptr_t)handle;
    if (conn && conn->fd >= 0) {
        keel_tcp_close(conn->fd);
        conn->fd = -1;
    }
}

void keel_http_conn_destroy(int64_t handle) {
    keel_http_conn_disconnect(handle);
    free((http_conn_t*)(intptr_t)handle);
}

void keel_tcp_close(int64_t fd) {
    if (fd < 0) return;
    keel_reactor_t* reactor = keel_default_reactor();
    if (reactor) (void)keel_reactor_close_fd(reactor, (intptr_t)fd);
    else socket_close_native((keel_socket_t)fd);
}

int64_t keel_udp_bind_loopback(int64_t port_hint) {
    if (port_hint < 0 || port_hint > UINT16_MAX || !keel_cap_require(KEEL_CAP_NET_LISTEN)) return -1;
    keel_socket_t fd = open_loopback_socket(SOCK_DGRAM);
    if (fd == KEEL_INVALID_SOCKET) return -1;
    struct sockaddr_in addr = loopback_address(port_hint);
    if (bind(fd, (struct sockaddr*)&addr, sizeof(addr)) == 0) return (int64_t)fd;
    socket_close_native(fd);
    return -1;
}

int64_t keel_udp_local_port(int64_t fd) {
    return keel_tcp_local_port(fd);
}

int64_t keel_udp_send_to_loopback(int64_t fd, int64_t port, const char* data, int64_t len) {
    if (fd < 0 || port <= 0 || !data || len < 0 || len > KEEL_UDP_PAYLOAD_LIMIT ||
        !keel_net_egress_check("127.0.0.1", port)) {
        return -1;
    }
    struct sockaddr_in addr = loopback_address(port);
    for (;;) {
        int64_t n = sendto((keel_socket_t)fd, data, (int)len, KEEL_SEND_FLAGS,
                           (struct sockaddr*)&addr, sizeof(addr));
        if (n >= 0) return n;
        int error = socket_error();
        if (socket_interrupted(error)) continue;
        if (!socket_would_block(error) || !socket_wait((keel_socket_t)fd, KEEL_REACTOR_WRITE)) return -1;
    }
}

const char* keel_udp_recv_from(int64_t fd, int64_t max_bytes) {
    if (fd < 0 || max_bytes <= 0) return "";
    if (max_bytes > KEEL_UDP_PAYLOAD_LIMIT) max_bytes = KEEL_UDP_PAYLOAD_LIMIT;
    char scratch[2048];
    char* data = max_bytes <= (int64_t)sizeof(scratch) ? scratch : malloc((size_t)max_bytes);
    if (!data) return "";
    int64_t n;
    for (;;) {
        n = recvfrom((keel_socket_t)fd, data, (int)max_bytes, 0, NULL, NULL);
        if (n >= 0) break;
        int error = socket_error();
#if defined(_WIN32)
        if (error == WSAEMSGSIZE) { n = max_bytes; break; }
#endif
        if (socket_interrupted(error)) continue;
        if (!socket_would_block(error) || !socket_wait((keel_socket_t)fd, KEEL_REACTOR_READ)) break;
    }
    char* out = n > 0 ? keel_rt_alloc_cstr((size_t)n) : NULL;
    if (out) {
        memcpy(out, data, (size_t)n);
        out[n] = '\0';
    }
    if (data != scratch) free(data);
    return out ? out : "";
}

void keel_udp_close(int64_t fd) {
    keel_tcp_close(fd);
}

/* The service gate protects the user count and the single destroyer's waker.
 * The owning caller must serialize destruction with other destroy calls. */
static void io_wait_for_users(keel_os_mutex_t* gate, const size_t* users,
                              keel_carrier_waker_t* drain_waker) {
    while (*users) {
        keel_carrier_waker_t waker = keel_coro_arm_waker();
        if (!waker.target) abort();
        *drain_waker = waker;
        keel_os_mutex_unlock(gate);
        keel_coro_park_with_waker(waker, 0);
        keel_coro_disarm_waker(waker);
        keel_os_mutex_lock(gate);
        *drain_waker = (keel_carrier_waker_t){0};
        keel_waker_release(waker);
    }
}

/* Driver state and all registrations are serialized by gate. Kernel events
 * carry numeric identities, so queued events never hold pointers to waiters. */
typedef struct reactor_shard reactor_shard_t;
typedef struct reactor_watch reactor_watch_t;
typedef struct reactor_wait reactor_wait_t;

struct reactor_wait {
    keel_carrier_waker_t waker;
    keel_io_waker_cb_t async_cb;
    void* async_ctx;
    keel_reactor_timer_t* async_timer;
    reactor_shard_t* shard;
    reactor_watch_t* watch;
    reactor_wait_t* watch_next;
    reactor_wait_t* timer_next;
    reactor_wait_t* timer_prev;
    reactor_wait_t* wake_next;
    uint64_t deadline;
    unsigned events;
    keel_io_err_t result;
    keel_io_err_t timer_result;
};

struct keel_reactor_timer {
    reactor_wait_t wait;
    /* Protects the callback and the shard pointer across driver shutdown.
     * When both gates are needed, take this one first. */
    keel_os_mutex_t gate;
    keel_os_cond_t callback_done;
    bool callback_in_flight;
    keel_cancel_subscription_t* subscription;
};

struct reactor_watch {
    reactor_wait_t* waiters;
    intptr_t fd;
    uintptr_t generation;
    unsigned events;
    unsigned ready_events;
    bool registered;
    bool armed;
    reactor_watch_t* fd_next;
    reactor_watch_t* generation_next;
#if defined(KEEL_REACTOR_KQUEUE)
    unsigned installed;
    reactor_watch_t* change_next;
    reactor_watch_t** change_link;
#endif
};

#if defined(_WIN32)
typedef struct reactor_close_wait {
    struct reactor_close_wait* next;
    intptr_t fd;
    int rc;
    bool done;
} reactor_close_wait_t;
#endif

struct reactor_shard {
    keel_os_mutex_t gate;
    keel_carrier_waker_t drain_waker;
    keel_os_thread_t thread;
    bool stopping;
    size_t users;
    uintptr_t generation;
    reactor_watch_t** watch_index;
    reactor_watch_t** generation_index;
    size_t watch_buckets;
    size_t watch_count;
    reactor_wait_t* timers;
    reactor_wait_t* timers_tail;
    reactor_wait_t* canceled_timers;
#if defined(_WIN32)
    keel_os_cond_t close_done;
    reactor_close_wait_t* pending_closes;
    bool driver_alive;
    bool poll_in_flight;
    SOCKET control_read;
    SOCKET control_write;
    WSAPOLLFD* poll_fds;
    uintptr_t* poll_generations;
    size_t poll_capacity;
#else
    int poll_fd;
#if defined(__linux__)
    int control_fd;
#else
    reactor_watch_t* changes;
    reactor_watch_t** change_tail;
    bool polling;
    bool control_pending;
#endif
#endif
};

struct keel_reactor {
    size_t count;
    reactor_shard_t shards[];
};

/* A descriptor and all of its generations use the same shard. WinSock
 * handles commonly reserve their two low bits, so fold in the next bits. */
static reactor_shard_t* reactor_shard_for(keel_reactor_t* reactor, intptr_t fd) {
    uintptr_t key = (uintptr_t)fd;
#if defined(_WIN32)
    key ^= key >> 2;
#endif
    return &reactor->shards[key % reactor->count];
}

static bool reactor_valid_fd(intptr_t fd) {
#if defined(_WIN32)
    return (SOCKET)fd != INVALID_SOCKET;
#else
    return fd >= 0 && fd <= INT_MAX;
#endif
}

static void reactor_timer_free(keel_reactor_timer_t* timer) {
    keel_os_cond_destroy(&timer->callback_done);
    keel_os_mutex_destroy(&timer->gate);
    free(timer);
}

static void reactor_timer_notify(keel_reactor_timer_t* timer) {
    keel_os_mutex_lock(&timer->gate);
    reactor_wait_t* wait = &timer->wait;
    wait->shard = NULL;
    keel_io_waker_cb_t cb = wait->async_cb;
    timer->callback_in_flight = cb != NULL;
    keel_os_mutex_unlock(&timer->gate);
    if (!cb) {
        reactor_timer_free(timer);
        return;
    }

    /* The callback can trigger its own token and reenter reactor_cancel_timer. */
    cb(wait->async_ctx, wait->result);
    keel_os_mutex_lock(&timer->gate);
    timer->callback_in_flight = false;
    keel_os_cond_broadcast(&timer->callback_done);
    keel_os_mutex_unlock(&timer->gate);
}

static void reactor_wake_waiters(reactor_wait_t* list) {
    if (!list) return;
    /* Completion prepends, so the head is the oldest completion. Preserve
     * that order: an older waiter must be published before a newer callback
     * can run and wait on it. */
    keel_sched_wake_batch_begin();
    while (list) {
        reactor_wait_t* wait = list;
        list = list->wake_next;
        if (wait->async_timer) {
            keel_sched_wake_batch_end();
            reactor_timer_notify(wait->async_timer);
            keel_sched_wake_batch_begin();
        } else if (wait->async_cb) {
            keel_io_waker_cb_t cb = wait->async_cb;
            void* ctx = wait->async_ctx;
            keel_io_err_t result = wait->result;
            free(wait);
            keel_sched_wake_batch_end();
            cb(ctx, result);
            keel_sched_wake_batch_begin();
        } else {
            keel_carrier_waker_t waker = wait->waker;
            keel_waker_retain(waker);
            keel_waker_wake(waker);
            keel_waker_release(waker);
        }
    }
    keel_sched_wake_batch_end();
}

static void reactor_add_timer(reactor_shard_t* shard, reactor_wait_t* wait) {
    /* Relative sleeps usually arrive in deadline order. Start at the tail
     * so a burst of equal-duration sleeps does not scan earlier waiters. */
    reactor_wait_t* prev = shard->timers_tail;
    while (prev && prev->deadline > wait->deadline) prev = prev->timer_prev;
    reactor_wait_t** link = prev ? &prev->timer_next : &shard->timers;
    wait->timer_prev = prev;
    wait->timer_next = *link;
    if (*link) (*link)->timer_prev = wait;
    else shard->timers_tail = wait;
    *link = wait;
}

static bool reactor_has_timer(const reactor_wait_t* wait) {
    return wait->timer_prev || wait->shard->timers == wait;
}

static void reactor_remove_timer(reactor_wait_t* wait) {
    reactor_shard_t* shard = wait->shard;
    if (wait->timer_prev) wait->timer_prev->timer_next = wait->timer_next;
    else shard->timers = wait->timer_next;
    if (wait->timer_next) wait->timer_next->timer_prev = wait->timer_prev;
    else shard->timers_tail = wait->timer_prev;
    wait->timer_prev = wait->timer_next = NULL;
}

static void reactor_complete(reactor_wait_t* wait, keel_io_err_t result, reactor_wait_t** wakes) {
    if (reactor_has_timer(wait)) reactor_remove_timer(wait);
    if (wait->watch) {
        reactor_wait_t** link = &wait->watch->waiters;
        while (*link != wait) link = &(*link)->watch_next;
        *link = wait->watch_next;
        wait->watch = NULL;
    }
    wait->result = result;
    wait->wake_next = *wakes;
    *wakes = wait;
}

#if defined(_WIN32) || defined(__linux__)
static int reactor_timeout_ms(uint64_t ns) {
    if (ns == UINT64_MAX) return -1;
    uint64_t ms = ns / 1000000 + (ns % 1000000 != 0);
    return ms > INT_MAX ? INT_MAX : (int)ms;
}
#endif

#if defined(_WIN32)
static bool reactor_control_pair(SOCKET* receiver, SOCKET* sender) {
    struct sockaddr_in addr = {0};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    int size = sizeof(addr);
    u_long nonblocking = 1;
    *receiver = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    *sender = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    return *receiver != INVALID_SOCKET && *sender != INVALID_SOCKET &&
           bind(*receiver, (struct sockaddr*)&addr, size) == 0 &&
           getsockname(*receiver, (struct sockaddr*)&addr, &size) == 0 &&
           connect(*sender, (struct sockaddr*)&addr, size) == 0 &&
           getsockname(*sender, (struct sockaddr*)&addr, &size) == 0 &&
           connect(*receiver, (struct sockaddr*)&addr, size) == 0 &&
           ioctlsocket(*receiver, FIONBIO, &nonblocking) == 0 &&
           ioctlsocket(*sender, FIONBIO, &nonblocking) == 0;
}

static bool reactor_backend_init(reactor_shard_t* shard) {
    WSADATA data;
    if (!keel_os_cond_init(&shard->close_done)) return false;
    if (WSAStartup(MAKEWORD(2, 2), &data) != 0) {
        keel_os_cond_destroy(&shard->close_done);
        return false;
    }
    if (reactor_control_pair(&shard->control_read, &shard->control_write)) return true;
    if (shard->control_read != INVALID_SOCKET) closesocket(shard->control_read);
    if (shard->control_write != INVALID_SOCKET) closesocket(shard->control_write);
    WSACleanup();
    keel_os_cond_destroy(&shard->close_done);
    return false;
}

static void reactor_backend_destroy(reactor_shard_t* shard) {
    closesocket(shard->control_read);
    closesocket(shard->control_write);
    free(shard->poll_fds);
    free(shard->poll_generations);
    WSACleanup();
    keel_os_cond_destroy(&shard->close_done);
}

static bool reactor_fd_closing(const reactor_shard_t* shard, intptr_t fd) {
    for (const reactor_close_wait_t* wait = shard->pending_closes; wait; wait = wait->next) {
        if (wait->fd == fd) return true;
    }
    return false;
}

/* Called by the driver under gate, after any WSAPoll snapshot has retired. */
static void reactor_finish_closes(reactor_shard_t* shard) {
    if (!shard->pending_closes) return;
    while (shard->pending_closes) {
        reactor_close_wait_t* wait = shard->pending_closes;
        shard->pending_closes = wait->next;
        wait->rc = closesocket((SOCKET)wait->fd);
        wait->done = true;
    }
    keel_os_cond_broadcast(&shard->close_done);
}

static void reactor_signal(reactor_shard_t* shard) {
    send(shard->control_write, "w", 1, 0);
}

static keel_io_err_t reactor_watch_update(reactor_shard_t* shard, reactor_watch_t* watch,
                                          unsigned events) {
    (void)shard;
    if (events && !watch->registered) {
        int type;
        int size = sizeof(type);
        if (getsockopt((SOCKET)watch->fd, SOL_SOCKET, SO_TYPE, (char*)&type, &size) != 0)
            return KEEL_IO_CLOSED;
    }
    return KEEL_IO_OK;
}

#elif defined(__linux__)
static bool reactor_backend_init(reactor_shard_t* shard) {
    shard->poll_fd = epoll_create1(EPOLL_CLOEXEC);
    if (shard->poll_fd < 0) return false;
    shard->control_fd = eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
    struct epoll_event control = {.events = EPOLLIN, .data.u64 = 0};
    if (shard->control_fd >= 0 &&
        epoll_ctl(shard->poll_fd, EPOLL_CTL_ADD, shard->control_fd, &control) == 0)
        return true;
    if (shard->control_fd >= 0) close(shard->control_fd);
    close(shard->poll_fd);
    return false;
}

static void reactor_backend_destroy(reactor_shard_t* shard) {
    close(shard->control_fd);
    close(shard->poll_fd);
}

static void reactor_signal(reactor_shard_t* shard) {
    uint64_t one = 1;
    while (write(shard->control_fd, &one, sizeof(one)) < 0 && errno == EINTR) {}
}

static keel_io_err_t reactor_watch_update(reactor_shard_t* shard, reactor_watch_t* watch,
                                          unsigned events) {
    const int op = !events ? EPOLL_CTL_DEL
                          : (watch->registered ? EPOLL_CTL_MOD : EPOLL_CTL_ADD);
    struct epoll_event ev = {.data.u64 = watch->generation};
    if (events & KEEL_REACTOR_READ) ev.events |= EPOLLIN | EPOLLRDHUP;
    if (events & KEEL_REACTOR_WRITE) ev.events |= EPOLLOUT;
    /* One-shot registration: an event disarms the fd until the next waiter
     * explicitly rearms it, so idle keep-alive sockets never spin. */
    ev.events |= EPOLLONESHOT;
    int rc;
    do {
        rc = epoll_ctl(shard->poll_fd, op, (int)watch->fd, &ev);
    } while (rc < 0 && errno == EINTR);
    if (rc == 0) return KEEL_IO_OK;
    if (!events && errno == ENOENT) return KEEL_IO_OK;
    return errno == EBADF || errno == ENOENT ? KEEL_IO_CLOSED : KEEL_IO_OTHER;
}

#else
enum { REACTOR_KQUEUE_BATCH = 256, REACTOR_KQUEUE_CHANGES = 128, REACTOR_KQUEUE_INLINE_WATCHES = 4096 };

static int reactor_kqueue_change(reactor_shard_t* shard, struct kevent* ev, int count) {
    int rc;
    do {
        rc = kevent(shard->poll_fd, ev, count, NULL, 0, NULL);
    } while (rc < 0 && errno == EINTR);
    return rc;
}

static bool reactor_backend_init(reactor_shard_t* shard) {
    shard->poll_fd = kqueue();
    if (shard->poll_fd < 0) return false;
    shard->change_tail = &shard->changes;
    struct kevent control;
    EV_SET(&control, 0, EVFILT_USER, EV_ADD | EV_CLEAR, 0, 0, NULL);
    if (fcntl(shard->poll_fd, F_SETFD, FD_CLOEXEC) == 0 &&
        reactor_kqueue_change(shard, &control, 1) == 0) return true;
    close(shard->poll_fd);
    return false;
}

static void reactor_backend_destroy(reactor_shard_t* shard) {
    close(shard->poll_fd);
}

/* The driver rechecks registrations and timers under gate before sleeping.
 * At most one trigger is needed while it is outside the gate in kevent. */
static void reactor_signal(reactor_shard_t* shard) {
    if (!shard->polling || shard->control_pending) return;
    struct kevent control;
    EV_SET(&control, 0, EVFILT_USER, 0, NOTE_TRIGGER, 0, NULL);
    shard->control_pending = reactor_kqueue_change(shard, &control, 1) == 0;
}

static void reactor_queue_change(reactor_shard_t* shard, reactor_watch_t* watch) {
    if (watch->change_link) return;
    watch->change_link = shard->change_tail;
    *shard->change_tail = watch;
    shard->change_tail = &watch->change_next;
    reactor_signal(shard);
}

static void reactor_remove_change(reactor_shard_t* shard, reactor_watch_t* watch) {
    if (!watch->change_link) return;
    *watch->change_link = watch->change_next;
    if (watch->change_next) watch->change_next->change_link = watch->change_link;
    else shard->change_tail = watch->change_link;
    watch->change_next = NULL;
    watch->change_link = NULL;
}

static int reactor_kqueue_filters(const reactor_watch_t* watch, unsigned events, uint16_t flags,
                                  struct kevent* out) {
    int count = 0;
    if (events & KEEL_REACTOR_READ) {
        EV_SET(&out[count], (uintptr_t)watch->fd, EVFILT_READ, flags, 0, 0, (void*)watch->generation);
        ++count;
    }
    if (events & KEEL_REACTOR_WRITE) {
        EV_SET(&out[count], (uintptr_t)watch->fd, EVFILT_WRITE, flags, 0, 0, (void*)watch->generation);
        ++count;
    }
    return count;
}

static int reactor_kqueue_arm(const reactor_watch_t* watch, unsigned arm, struct kevent* out) {
    /* EV_DISPATCH leaves the filter disabled after delivery. Reenable its
     * existing registration and retain the original generation in udata. */
    int count = reactor_kqueue_filters(watch, arm & watch->installed, EV_ENABLE, out);
    return count + reactor_kqueue_filters(watch, arm & ~watch->installed,
                                          EV_ADD | EV_DISPATCH, out + count);
}

#endif

static size_t reactor_watch_bucket(uintptr_t key, size_t buckets) {
    key ^= key >> 33;
    key *= (uintptr_t)UINT64_C(0xff51afd7ed558ccd);
    key ^= key >> 33;
    return (size_t)(key & (buckets - 1));
}

static void reactor_index_link(reactor_shard_t* shard, reactor_watch_t* watch) {
    size_t bucket = reactor_watch_bucket((uintptr_t)watch->fd, shard->watch_buckets);
    watch->fd_next = shard->watch_index[bucket];
    shard->watch_index[bucket] = watch;
    bucket = reactor_watch_bucket(watch->generation, shard->watch_buckets);
    watch->generation_next = shard->generation_index[bucket];
    shard->generation_index[bucket] = watch;
}

static bool reactor_watch_rehash(reactor_shard_t* shard, size_t buckets) {
    reactor_watch_t** index = calloc(buckets, sizeof(*index));
    reactor_watch_t** generations = calloc(buckets, sizeof(*generations));
    if (!index || !generations) {
        free(index);
        free(generations);
        return false;
    }
    for (size_t i = 0; i < shard->watch_buckets; ++i) {
        for (reactor_watch_t* watch = shard->watch_index[i]; watch;) {
            reactor_watch_t* next = watch->fd_next;
            size_t bucket = reactor_watch_bucket((uintptr_t)watch->fd, buckets);
            watch->fd_next = index[bucket];
            index[bucket] = watch;
            watch = next;
        }
    }
    for (size_t i = 0; i < shard->watch_buckets; ++i) {
        for (reactor_watch_t* watch = shard->generation_index[i]; watch;) {
            reactor_watch_t* next = watch->generation_next;
            size_t bucket = reactor_watch_bucket(watch->generation, buckets);
            watch->generation_next = generations[bucket];
            generations[bucket] = watch;
            watch = next;
        }
    }
    free(shard->watch_index);
    free(shard->generation_index);
    shard->watch_index = index;
    shard->generation_index = generations;
    shard->watch_buckets = buckets;
    return true;
}

static reactor_watch_t* reactor_find_fd(reactor_shard_t* shard, intptr_t fd) {
    if (!shard->watch_buckets) return NULL;
    size_t bucket = reactor_watch_bucket((uintptr_t)fd, shard->watch_buckets);
    for (reactor_watch_t* watch = shard->watch_index[bucket]; watch; watch = watch->fd_next) {
        if (watch->fd == fd) return watch;
    }
    return NULL;
}

static reactor_watch_t* reactor_find_generation(reactor_shard_t* shard, uintptr_t generation) {
    if (!shard->watch_buckets) return NULL;
    size_t bucket = reactor_watch_bucket(generation, shard->watch_buckets);
    for (reactor_watch_t* watch = shard->generation_index[bucket]; watch;
         watch = watch->generation_next) {
        if (watch->generation == generation) return watch;
    }
    return NULL;
}

static void reactor_index_unlink(reactor_shard_t* shard, reactor_watch_t* watch) {
    size_t bucket = reactor_watch_bucket((uintptr_t)watch->fd, shard->watch_buckets);
    reactor_watch_t** link = &shard->watch_index[bucket];
    while (*link && *link != watch) link = &(*link)->fd_next;
    if (*link) *link = watch->fd_next;
    bucket = reactor_watch_bucket(watch->generation, shard->watch_buckets);
    link = &shard->generation_index[bucket];
    while (*link && *link != watch) link = &(*link)->generation_next;
    if (*link) *link = watch->generation_next;
    watch->fd_next = watch->generation_next = NULL;
}

static void reactor_drop_watch(reactor_shard_t* shard, reactor_watch_t* watch) {
#if defined(KEEL_REACTOR_KQUEUE)
    reactor_remove_change(shard, watch);
    if (watch->installed && !shard->stopping) {
        struct kevent changes[2];
        int count = reactor_kqueue_filters(watch, watch->installed, EV_DELETE | EV_RECEIPT, changes);
        /* A failed add may have installed only part of a batch. Give each
         * delete its own receipt so ENOENT cannot skip the next. */
        struct kevent receipts[2];
        struct timespec zero = {0};
        while (kevent(shard->poll_fd, changes, count, receipts, count, &zero) < 0 && errno == EINTR) {}
    }
#else
    if (watch->registered) {
        (void)reactor_watch_update(shard, watch, 0);
        watch->registered = false;
    }
#endif
    reactor_index_unlink(shard, watch);
    --shard->watch_count;
    free(watch);
}

static void reactor_fail_watch(reactor_shard_t* shard, reactor_watch_t* watch,
                               keel_io_err_t result, reactor_wait_t** wakes) {
    while (watch->waiters) reactor_complete(watch->waiters, result, wakes);
    reactor_drop_watch(shard, watch);
}

static unsigned reactor_watch_events(const reactor_watch_t* watch) {
    unsigned events = 0;
    for (const reactor_wait_t* wait = watch->waiters; wait; wait = wait->watch_next)
        events |= wait->events;
    return events;
}

static void reactor_refresh_watch(reactor_shard_t* shard, reactor_watch_t* watch,
                                  reactor_wait_t** wakes) {
    unsigned events = reactor_watch_events(watch);
#if defined(KEEL_REACTOR_KQUEUE)
    unsigned arm = events & ~watch->events;
    if (!arm) return;
    /* A single direct add lets the blocked driver stay asleep until the fd
     * is ready. Defer to the changelist once a shard has enough watches to
     * amortize that extra wake or already has pending changes. */
    if (shard->watch_count <= REACTOR_KQUEUE_INLINE_WATCHES && !shard->changes &&
        (arm == KEEL_REACTOR_READ || arm == KEEL_REACTOR_WRITE)) {
        struct kevent change;
        reactor_kqueue_arm(watch, arm, &change);
        if (reactor_kqueue_change(shard, &change, 1) == 0) {
            watch->installed |= arm;
            watch->events |= arm;
        } else {
            reactor_fail_watch(shard, watch, errno == EBADF || errno == ENOENT
                               ? KEEL_IO_CLOSED : KEEL_IO_OTHER, wakes);
        }
    } else {
        reactor_queue_change(shard, watch);
    }
#else
    if (!events) {
#if defined(_WIN32)
        /* WSAPoll has no persistent registration, so drop the interest mask
         * while keeping the indexed entry for the next keep-alive request. */
        watch->events = 0;
#endif
        return;
    }
    if (watch->registered && watch->armed && watch->events == events) return;
    keel_io_err_t result = reactor_watch_update(shard, watch, events);
    if (result == KEEL_IO_OK) {
        watch->events = events;
        watch->registered = true;
        watch->armed = true;
    } else {
        reactor_fail_watch(shard, watch, result, wakes);
    }
#endif
}

static void reactor_ready(reactor_shard_t* shard, uintptr_t generation, unsigned events,
                          keel_io_err_t result, reactor_wait_t** wakes) {
    reactor_watch_t* watch = reactor_find_generation(shard, generation);
    if (!watch) return;
#if defined(KEEL_REACTOR_KQUEUE)
    watch->events &= ~events;
#else
    watch->armed = false;
#endif
    bool matched = false;
    for (reactor_wait_t* wait = watch->waiters; wait;) {
        reactor_wait_t* next = wait->watch_next;
        if (wait->events & events) {
            reactor_complete(wait, result, wakes);
            matched = true;
        }
        wait = next;
    }
    /* Preserve readiness observed while nobody was waiting; the next waiter
     * can consume it immediately instead of relying on a re-armed filter. */
    if (!matched && result == KEEL_IO_OK) watch->ready_events |= events;
    reactor_refresh_watch(shard, watch, wakes);
}

static void reactor_expire(reactor_shard_t* shard, uint64_t now, reactor_wait_t** wakes) {
    while (shard->timers && shard->timers->deadline <= now) {
        reactor_wait_t* wait = shard->timers;
        reactor_watch_t* watch = wait->watch;
        reactor_complete(wait, wait->timer_result, wakes);
        if (watch) reactor_refresh_watch(shard, watch, wakes);
    }
}

/* Called with gate held and returns with it held. Expire deadlines before
 * processing the returned readiness batch. */
static bool reactor_poll(reactor_shard_t* shard, uint64_t ns, reactor_wait_t** wakes) {
#if defined(_WIN32)
    size_t count = 1;
    for (size_t bucket = 0; bucket < shard->watch_buckets; ++bucket) {
        for (reactor_watch_t* watch = shard->watch_index[bucket]; watch; watch = watch->fd_next) {
            if (watch->events) ++count;
        }
    }
    if (count > shard->poll_capacity) {
        if (count > ULONG_MAX || count > SIZE_MAX / sizeof(WSAPOLLFD) ||
            count > SIZE_MAX / sizeof(uintptr_t)) return false;
        WSAPOLLFD* fds = realloc(shard->poll_fds, count * sizeof(*fds));
        if (!fds) return false;
        shard->poll_fds = fds;
        uintptr_t* ids = realloc(shard->poll_generations, count * sizeof(*ids));
        if (!ids) return false;
        shard->poll_generations = ids;
        shard->poll_capacity = count;
    }
    WSAPOLLFD* fds = shard->poll_fds;
    fds[0] = (WSAPOLLFD){shard->control_read, POLLIN, 0};
    size_t i = 1;
    for (size_t bucket = 0; bucket < shard->watch_buckets; ++bucket) {
        for (reactor_watch_t* watch = shard->watch_index[bucket]; watch; watch = watch->fd_next) {
            if (!watch->events) continue;
            short events = 0;
            if (watch->events & KEEL_REACTOR_READ) events |= POLLRDNORM;
            if (watch->events & KEEL_REACTOR_WRITE) events |= POLLWRNORM;
            fds[i] = (WSAPOLLFD){(SOCKET)watch->fd, events, 0};
            shard->poll_generations[i] = watch->generation;
            ++i;
        }
    }
    shard->poll_in_flight = true;
    keel_os_mutex_unlock(&shard->gate);
    int ready = WSAPoll(fds, (ULONG)count, reactor_timeout_ms(ns));
    int error = ready < 0 ? WSAGetLastError() : 0;
    keel_os_mutex_lock(&shard->gate);
    shard->poll_in_flight = false;
    reactor_finish_closes(shard);
    if (shard->stopping) return false;
    if (ready < 0) return error == WSAEINTR;
    reactor_expire(shard, keel_monotonic_now_ns(), wakes);
    if (fds[0].revents & POLLIN) {
        char bytes[64];
        while (recv(shard->control_read, bytes, sizeof(bytes), 0) > 0) {}
    }
    for (i = 1; ready > 0 && i < count; ++i) {
        short revents = fds[i].revents;
        if (!revents) continue;
        --ready;
        unsigned events = 0;
        if (revents & (POLLRDNORM | POLLERR | POLLHUP | POLLNVAL)) events |= KEEL_REACTOR_READ;
        if (revents & (POLLWRNORM | POLLERR | POLLHUP | POLLNVAL)) events |= KEEL_REACTOR_WRITE;
        reactor_ready(shard, shard->poll_generations[i], events,
                      revents & POLLNVAL ? KEEL_IO_CLOSED : KEEL_IO_OK, wakes);
    }
#elif defined(__linux__)
    struct epoll_event events[64];
    keel_os_mutex_unlock(&shard->gate);
    int ready = epoll_wait(shard->poll_fd, events, 64, reactor_timeout_ms(ns));
    int error = errno;
    keel_os_mutex_lock(&shard->gate);
    if (shard->stopping) return false;
    if (ready < 0) return error == EINTR;
    reactor_expire(shard, keel_monotonic_now_ns(), wakes);
    for (int i = 0; i < ready; ++i) {
        uintptr_t generation = (uintptr_t)events[i].data.u64;
        if (!generation) {
            uint64_t counter;
            while (read(shard->control_fd, &counter, sizeof(counter)) < 0 && errno == EINTR) {}
            continue;
        }
        uint32_t flags = events[i].events;
        unsigned mask = 0;
        if (flags & (EPOLLIN | EPOLLRDHUP | EPOLLERR | EPOLLHUP)) mask |= KEEL_REACTOR_READ;
        if (flags & (EPOLLOUT | EPOLLERR | EPOLLHUP)) mask |= KEEL_REACTOR_WRITE;
        reactor_ready(shard, generation, mask, KEEL_IO_OK, wakes);
    }
#else
    struct kevent events[REACTOR_KQUEUE_BATCH];
    struct kevent changes[REACTOR_KQUEUE_CHANGES];
    int count = 0;
    while (shard->changes && count <= REACTOR_KQUEUE_CHANGES - 2) {
        reactor_watch_t* watch = shard->changes;
        reactor_remove_change(shard, watch);
        unsigned arm = reactor_watch_events(watch) & ~watch->events;
        count += reactor_kqueue_arm(watch, arm, changes + count);
        watch->installed |= arm;
        watch->events |= arm;
    }
    /* Cap a single kernel wait so the conversion also fits narrow time_t. */
    if (ns != UINT64_MAX && ns > UINT64_C(86400000000000)) ns = UINT64_C(86400000000000);
    struct timespec timeout = {0};
    int ready;
    if (count) {
        /* Keep the fd generation stable until the kernel has applied the
         * batch. Drain readiness in the same call, with room for every error. */
        do {
            ready = kevent(shard->poll_fd, changes, count, events, REACTOR_KQUEUE_BATCH, &timeout);
        } while (ready < 0 && errno == EINTR);
    } else {
        timeout.tv_sec = (time_t)(ns / UINT64_C(1000000000));
        timeout.tv_nsec = (long)(ns % UINT64_C(1000000000));
        shard->polling = true;
        keel_os_mutex_unlock(&shard->gate);
        ready = kevent(shard->poll_fd, NULL, 0, events, REACTOR_KQUEUE_BATCH,
                       ns == UINT64_MAX ? NULL : &timeout);
        int error = errno;
        keel_os_mutex_lock(&shard->gate);
        shard->polling = false;
        shard->control_pending = false;
        if (shard->stopping) return false;
        if (ready < 0 && error == EINTR) return true;
    }
    if (ready < 0) return false;
    reactor_expire(shard, keel_monotonic_now_ns(), wakes);
    for (int i = 0; i < ready; ++i) {
        if (events[i].filter == EVFILT_USER) continue;
        uintptr_t generation = (uintptr_t)events[i].udata;
        if (events[i].flags & EV_ERROR) {
            reactor_watch_t* watch = reactor_find_generation(shard, generation);
            if (watch) {
                intptr_t error = events[i].data;
                reactor_fail_watch(shard, watch, error == EBADF || error == ENOENT
                                   ? KEEL_IO_CLOSED : KEEL_IO_OTHER, wakes);
            }
            continue;
        }
        unsigned mask = events[i].filter == EVFILT_READ ? KEEL_REACTOR_READ : KEEL_REACTOR_WRITE;
        reactor_ready(shard, generation, mask, KEEL_IO_OK, wakes);
    }
#endif
    return true;
}

static void reactor_fail_all_watches(reactor_shard_t* shard, reactor_wait_t** wakes) {
    for (size_t bucket = 0; bucket < shard->watch_buckets; ++bucket) {
        reactor_watch_t* watch = shard->watch_index[bucket];
        while (watch) {
            reactor_watch_t* next = watch->fd_next;
            reactor_fail_watch(shard, watch, KEEL_IO_CLOSED, wakes);
            watch = next;
        }
    }
}

static void reactor_driver(void* arg) {
    reactor_shard_t* shard = arg;
    keel_os_mutex_lock(&shard->gate);
    while (!shard->stopping) {
        reactor_wait_t* wakes = shard->canceled_timers;
        shard->canceled_timers = NULL;
        uint64_t now = keel_monotonic_now_ns();
        reactor_expire(shard, now, &wakes);
        if (!wakes) {
            uint64_t interval = shard->timers ? shard->timers->deadline - now : UINT64_MAX;
            if (!reactor_poll(shard, interval, &wakes)) shard->stopping = true;
        }
        keel_os_mutex_unlock(&shard->gate);
        reactor_wake_waiters(wakes);
        keel_os_mutex_lock(&shard->gate);
    }
    reactor_wait_t* wakes = shard->canceled_timers;
    shard->canceled_timers = NULL;
    reactor_fail_all_watches(shard, &wakes);
    while (shard->timers) reactor_complete(shard->timers, KEEL_IO_CLOSED, &wakes);
#if defined(_WIN32)
    reactor_finish_closes(shard);
    shard->driver_alive = false;
#endif
    keel_os_mutex_unlock(&shard->gate);
    reactor_wake_waiters(wakes);
}

static bool reactor_shard_init(reactor_shard_t* shard) {
    if (!keel_os_mutex_init(&shard->gate)) return false;
    if (!reactor_backend_init(shard)) goto destroy_gate;
    if (!reactor_watch_rehash(shard, 64)) {
        reactor_backend_destroy(shard);
        goto destroy_gate;
    }
#if defined(_WIN32)
    shard->driver_alive = true;
#endif
    if (keel_os_thread_start(&shard->thread, reactor_driver, shard)) return true;
    reactor_backend_destroy(shard);
    free(shard->watch_index);
    free(shard->generation_index);
destroy_gate:
    keel_os_mutex_destroy(&shard->gate);
    return false;
}

static void reactor_shard_destroy(reactor_shard_t* shard) {
    keel_os_mutex_lock(&shard->gate);
    shard->stopping = true;
    reactor_signal(shard);
    io_wait_for_users(&shard->gate, &shard->users, &shard->drain_waker);
    keel_os_mutex_unlock(&shard->gate);
    keel_os_thread_join(shard->thread);
    reactor_backend_destroy(shard);
    free(shard->watch_index);
    free(shard->generation_index);
    keel_os_mutex_destroy(&shard->gate);
}

static keel_reactor_t* reactor_create_shards(size_t count) {
    keel_reactor_t* reactor = calloc(1, sizeof(*reactor) + count * sizeof(reactor_shard_t));
    if (!reactor) return NULL;
    for (; reactor->count < count; ++reactor->count) {
        if (!reactor_shard_init(&reactor->shards[reactor->count])) {
            keel_reactor_destroy(reactor);
            return NULL;
        }
    }
    return reactor;
}

keel_reactor_t* keel_reactor_create(void) {
    return reactor_create_shards(1);
}

void keel_reactor_destroy(keel_reactor_t* reactor) {
    if (!reactor) return;
    for (size_t i = 0; i < reactor->count; ++i) reactor_shard_destroy(&reactor->shards[i]);
    free(reactor);
}

static reactor_watch_t* reactor_add_watch(reactor_shard_t* shard, intptr_t fd) {
    if (shard->generation == UINTPTR_MAX || !shard->watch_buckets) return NULL;
    if (shard->watch_count >= shard->watch_buckets * 2 &&
        !reactor_watch_rehash(shard, shard->watch_buckets * 2)) return NULL;
    reactor_watch_t* watch = calloc(1, sizeof(*watch));
    if (!watch) return NULL;
    watch->fd = fd;
    watch->generation = ++shard->generation;
    reactor_index_link(shard, watch);
    ++shard->watch_count;
    return watch;
}

static void reactor_cancel_wait(void* arg) {
    reactor_wait_t* wait = arg;
    reactor_shard_t* shard = wait->shard;
    reactor_wait_t* wakes = NULL;
    keel_os_mutex_lock(&shard->gate);
    if (wait->watch || reactor_has_timer(wait)) {
        reactor_watch_t* watch = wait->watch;
        reactor_complete(wait, KEEL_IO_CANCELED, &wakes);
        if (watch) reactor_refresh_watch(shard, watch, &wakes);
        reactor_signal(shard);
    }
    keel_os_mutex_unlock(&shard->gate);
    reactor_wake_waiters(wakes);
}

static keel_io_err_t reactor_wait(reactor_shard_t* shard, intptr_t fd, unsigned events,
                                  keel_cancel_state_t* cancel, uint64_t deadline) {
    keel_io_err_t timer_result = events ? KEEL_IO_WOULD_BLOCK : KEEL_IO_OK;
    if (cancel && cancel->deadline_ns > 0 &&
        (!deadline || (uint64_t)cancel->deadline_ns < deadline)) {
        deadline = (uint64_t)cancel->deadline_ns;
        timer_result = KEEL_IO_WOULD_BLOCK;
    }
    /* A waiting coroutine may freeze its stack. The shard's timer and watch
     * lists are reachable from the driver thread, so a coroutine's wait state
     * lives on the heap instead of inside the freezable slice. */
    bool may_freeze = keel_carrier_may_freeze();
    /* A cancellation token can live on the coroutine stack, so a freezable
     * caller keeps its fixed-VA stack instead of copying it away. */
    bool pin = may_freeze && cancel;
    bool heap = may_freeze && !pin;
    reactor_wait_t local;
    reactor_wait_t* wait = heap ? calloc(1, sizeof(*wait)) : &local;
    if (!wait) return KEEL_IO_OTHER;
    *wait = (reactor_wait_t){
        .shard = shard, .deadline = deadline, .events = events, .timer_result = timer_result
    };
    if (pin) keel_coro_pin_freeze();
    wait->waker = keel_coro_arm_waker();
    if (!wait->waker.target) {
        if (pin) keel_coro_unpin_freeze();
        if (heap) free(wait);
        return KEEL_IO_OTHER;
    }

    reactor_wait_t* wakes = NULL;
    keel_os_mutex_lock(&shard->gate);
    if (shard->stopping) {
        keel_os_mutex_unlock(&shard->gate);
        keel_coro_disarm_waker(wait->waker);
        keel_waker_release(wait->waker);
        if (pin) keel_coro_unpin_freeze();
        if (heap) free(wait);
        return KEEL_IO_CLOSED;
    }
    ++shard->users;
    /* Publish the wait before releasing the gate. A close cannot retire
     * this descriptor and replace its generation halfway through admission. */
    if (cancel && keel_cancel_is_canceled(cancel)) {
        reactor_complete(wait, KEEL_IO_CANCELED, &wakes);
    } else if (deadline && deadline <= keel_monotonic_now_ns()) {
        reactor_complete(wait, timer_result, &wakes);
#if defined(_WIN32)
    } else if (events && reactor_fd_closing(shard, fd)) {
        reactor_complete(wait, KEEL_IO_CLOSED, &wakes);
#endif
    } else if (events) {
        reactor_watch_t* watch = reactor_find_fd(shard, fd);
        if (!watch) watch = reactor_add_watch(shard, fd);
        if (watch) {
            wait->watch = watch;
            wait->watch_next = watch->waiters;
            watch->waiters = wait;
            if (watch->ready_events & events) {
                watch->ready_events &= ~events;
                reactor_complete(wait, KEEL_IO_OK, &wakes);
            } else {
                if (deadline) reactor_add_timer(shard, wait);
                reactor_refresh_watch(shard, watch, &wakes);
            }
        } else {
            reactor_complete(wait, KEEL_IO_OTHER, &wakes);
        }
    } else {
        reactor_add_timer(shard, wait);
    }
    bool pending = wait->watch || reactor_has_timer(wait);
#if defined(_WIN32)
    /* A WSAPoll snapshot must be rebuilt for new interest. */
    if (pending) reactor_signal(shard);
#else
    /* Registration already handles its own notification. Wake the driver
     * here only if its next timer moved earlier. */
    if (wait == shard->timers) reactor_signal(shard);
#endif
    keel_os_mutex_unlock(&shard->gate);
    reactor_wake_waiters(wakes);

    /* Subscribe observes cancellation that raced with publishing the wait.
     * A concurrent readiness or close may already own the outcome. */
    keel_cancel_subscription_t* subscription = pending && cancel
        ? keel_cancel_subscribe(cancel, reactor_cancel_wait, wait) : NULL;
    keel_coro_park_with_waker(wait->waker, 0);
    keel_coro_disarm_waker(wait->waker);
    keel_waker_release(wait->waker);
    keel_cancel_unsubscribe(subscription);
    keel_os_mutex_lock(&shard->gate);
    if (--shard->users == 0) keel_waker_wake(shard->drain_waker);
    keel_os_mutex_unlock(&shard->gate);
    keel_io_err_t result = wait->result;
    if (heap) free(wait);
    if (pin) keel_coro_unpin_freeze();
    return result;
}

keel_io_err_t keel_reactor_wait_fd(keel_reactor_t* reactor, intptr_t fd, unsigned events,
                                  keel_cancel_state_t* cancel, uint64_t deadline_ns) {
    if (!reactor || !events || events & ~(KEEL_REACTOR_READ | KEEL_REACTOR_WRITE)) return KEEL_IO_OTHER;
    if (!reactor_valid_fd(fd)) return KEEL_IO_CLOSED;
    return reactor_wait(reactor_shard_for(reactor, fd), fd, events, cancel, deadline_ns);
}

keel_io_err_t keel_reactor_sleep_ns(keel_reactor_t* reactor, uint64_t ns,
                                   keel_cancel_state_t* cancel) {
    if (!reactor) return KEEL_IO_OTHER;
    uint64_t now = keel_monotonic_now_ns();
    uint64_t deadline = ns > UINT64_MAX - now ? UINT64_MAX : now + ns;
    return reactor_wait(&reactor->shards[0], -1, 0, cancel, deadline ? deadline : 1);
}

static void reactor_cancel_timer(void* arg) {
    keel_reactor_timer_t* timer = arg;
    keel_os_mutex_lock(&timer->gate);
    reactor_wait_t* wait = &timer->wait;
    reactor_shard_t* shard = wait->shard;
    if (shard) {
        keel_os_mutex_lock(&shard->gate);
        if (!shard->stopping && reactor_has_timer(wait)) {
            /* Leave notification to the driver. The cancellation callback
             * must return before its subscription can be released. */
            reactor_complete(wait, KEEL_IO_CANCELED, &shard->canceled_timers);
            reactor_signal(shard);
        }
        keel_os_mutex_unlock(&shard->gate);
    }
    keel_os_mutex_unlock(&timer->gate);
}

keel_io_err_t keel_reactor_sleep_async(keel_reactor_t* reactor, uint64_t ns,
                                       keel_cancel_state_t* cancel, keel_io_waker_cb_t cb, void* ctx,
                                       keel_reactor_timer_t** out) {
    if (!out) return KEEL_IO_OTHER;
    *out = NULL;
    if (!reactor || !cb) return KEEL_IO_OTHER;

    uint64_t now = keel_monotonic_now_ns();
    uint64_t deadline = ns > UINT64_MAX - now ? UINT64_MAX : now + ns;
    keel_io_err_t timeout = KEEL_IO_OK;
    if (cancel && cancel->deadline_ns > 0 && (uint64_t)cancel->deadline_ns < deadline) {
        deadline = (uint64_t)cancel->deadline_ns;
        timeout = KEEL_IO_WOULD_BLOCK;
    }
    reactor_shard_t* shard = &reactor->shards[0];
    keel_os_mutex_lock(&shard->gate);
    keel_io_err_t status;
    if (shard->stopping) status = KEEL_IO_CLOSED;
    else if (keel_cancel_is_canceled(cancel)) status = KEEL_IO_CANCELED;
    else if (timeout == KEEL_IO_WOULD_BLOCK && deadline <= keel_monotonic_now_ns()) {
        status = KEEL_IO_WOULD_BLOCK;
    } else if (!ns) {
        status = KEEL_IO_OK;
    } else {
        keel_reactor_timer_t* timer = calloc(1, sizeof(*timer));
        if (timer && keel_os_mutex_init(&timer->gate)) {
            if (keel_os_cond_init(&timer->callback_done)) {
                timer->wait = (reactor_wait_t){
                    .shard = shard, .deadline = deadline, .timer_result = timeout,
                    .async_cb = cb, .async_ctx = ctx, .async_timer = timer,
                };
                reactor_add_timer(shard, &timer->wait);
                if (&timer->wait == shard->timers) reactor_signal(shard);
                keel_os_mutex_unlock(&shard->gate);
                /* A subscription observes cancellation racing with admission.
                 * If the driver already completed the timer, it cleared shard. */
                timer->subscription = keel_cancel_subscribe(cancel, reactor_cancel_timer, timer);
                *out = timer;
                return KEEL_IO_OK;
            }
            keel_os_mutex_destroy(&timer->gate);
        }
        free(timer);
        status = KEEL_IO_OTHER;
    }
    keel_os_mutex_unlock(&shard->gate);
    return status;
}

bool keel_reactor_timer_poll(keel_reactor_timer_t* timer, keel_io_err_t* result) {
    keel_os_mutex_lock(&timer->gate);
    bool ready = timer->wait.shard == NULL;
    if (ready) *result = timer->wait.result;
    keel_os_mutex_unlock(&timer->gate);
    return ready;
}

void keel_reactor_timer_release(keel_reactor_timer_t* timer) {
    if (!timer) return;
    keel_cancel_unsubscribe(timer->subscription);
    keel_os_mutex_lock(&timer->gate);
    while (timer->callback_in_flight) {
        keel_os_cond_wait(&timer->callback_done, &timer->gate, 0);
    }
    reactor_wait_t* wait = &timer->wait;
    reactor_shard_t* shard = wait->shard;
    if (shard) {
        keel_os_mutex_lock(&shard->gate);
        if (reactor_has_timer(wait)) {
            reactor_remove_timer(wait);
            wait->shard = NULL;
            reactor_signal(shard);
        }
        keel_os_mutex_unlock(&shard->gate);
    }
    /* If the driver already unlinked the timer, it still owns the wake
     * record. Suppress its callback and let it free the record. */
    wait->async_cb = NULL;
    bool detached = !wait->shard;
    keel_os_mutex_unlock(&timer->gate);
    if (detached) reactor_timer_free(timer);
}

keel_io_err_t keel_reactor_watch_fd_async(keel_reactor_t* reactor, intptr_t fd, unsigned events,
                                         uint64_t deadline_ns, keel_io_waker_cb_t cb, void* ctx) {
    if (!reactor || !cb || !events || events & ~(KEEL_REACTOR_READ | KEEL_REACTOR_WRITE) ||
        !reactor_valid_fd(fd)) {
        return KEEL_IO_OTHER;
    }
    reactor_shard_t* shard = reactor_shard_for(reactor, fd);
    reactor_wait_t* wait = calloc(1, sizeof(*wait));
    if (!wait) return KEEL_IO_OTHER;
    *wait = (reactor_wait_t){
        .async_cb = cb, .async_ctx = ctx, .shard = shard,
        .deadline = deadline_ns, .events = events, .timer_result = KEEL_IO_WOULD_BLOCK,
    };
    reactor_wait_t* wakes = NULL;
    keel_os_mutex_lock(&shard->gate);
    if (shard->stopping) {
        reactor_complete(wait, KEEL_IO_CLOSED, &wakes);
#if defined(_WIN32)
    } else if (reactor_fd_closing(shard, fd)) {
        reactor_complete(wait, KEEL_IO_CLOSED, &wakes);
#endif
    } else if (deadline_ns && deadline_ns <= keel_monotonic_now_ns()) {
        reactor_complete(wait, KEEL_IO_WOULD_BLOCK, &wakes);
    } else {
        reactor_watch_t* watch = reactor_find_fd(shard, fd);
        if (!watch) watch = reactor_add_watch(shard, fd);
        if (!watch) {
            reactor_complete(wait, KEEL_IO_OTHER, &wakes);
        } else {
            wait->watch = watch;
            wait->watch_next = watch->waiters;
            watch->waiters = wait;
            if (deadline_ns) reactor_add_timer(shard, wait);
            if (watch->ready_events & events) {
                watch->ready_events &= ~events;
                reactor_complete(wait, KEEL_IO_OK, &wakes);
            } else {
                reactor_refresh_watch(shard, watch, &wakes);
            }
        }
#if defined(_WIN32)
        if (wait->watch) reactor_signal(shard);
#else
        if (wait == shard->timers) reactor_signal(shard);
#endif
    }
    keel_os_mutex_unlock(&shard->gate);
    reactor_wake_waiters(wakes);
    return KEEL_IO_OK;
}

keel_io_err_t keel_reactor_close_fd(keel_reactor_t* reactor, intptr_t fd) {
    if (!reactor || !reactor_valid_fd(fd)) return KEEL_IO_OTHER;
    reactor_shard_t* shard = reactor_shard_for(reactor, fd);
    reactor_wait_t* wakes = NULL;
    keel_os_mutex_lock(&shard->gate);
#if defined(_WIN32)
    if (reactor_fd_closing(shard, fd)) {
        keel_os_mutex_unlock(&shard->gate);
        return KEEL_IO_CLOSED;
    }
#endif
    reactor_watch_t* watch = reactor_find_fd(shard, fd);
#if defined(_WIN32)
    bool defer_close = shard->driver_alive && (shard->poll_in_flight || watch);
#endif
    /* Retire the generation under the owner gate before the OS can reuse
     * the fd. Late kernel events can only name the retired generation. */
    if (watch) {
#if defined(KEEL_REACTOR_KQUEUE)
        /* close removes the installed filters. Pending adds are unlinked by
         * drop_watch before the descriptor can be reused. */
        watch->installed = 0;
#endif
        reactor_fail_watch(shard, watch, KEEL_IO_CLOSED, &wakes);
    }
#if defined(_WIN32)
    int rc;
    if (defer_close) {
        reactor_close_wait_t wait = {.fd = fd, .next = shard->pending_closes};
        shard->pending_closes = &wait;
        ++shard->users;
        reactor_signal(shard);
        /* Keep the native socket open and bar new waits until the driver
         * retires its poll snapshot, closes the socket and acknowledges. */
        while (!wait.done) keel_os_cond_wait(&shard->close_done, &shard->gate, 0);
        rc = wait.rc;
        if (--shard->users == 0) keel_waker_wake(shard->drain_waker);
    } else {
        rc = closesocket((SOCKET)fd);
    }
#else
    int rc = close((int)fd);
#endif
    keel_os_mutex_unlock(&shard->gate);
    reactor_wake_waiters(wakes);
    return rc == 0 ? KEEL_IO_OK : KEEL_IO_OTHER;
}

typedef struct offload_job offload_job_t;
typedef struct {
    offload_job_t* head;
    offload_job_t* tail;
    size_t count;
} offload_queue_t;

typedef enum {
    OFFLOAD_NEW,
    OFFLOAD_QUEUED,
    OFFLOAD_RUNNING,
    OFFLOAD_DONE,
} offload_phase_t;

struct offload_job {
    keel_offload_pool_t* pool;
    offload_job_t* prev;
    offload_job_t* next;
    offload_queue_t* queue;
    keel_blocking_fn_t fn;
    void* arg;
    keel_carrier_waker_t waker;
    uint64_t deadline_ns;
    offload_phase_t phase;
    bool canceled;
    keel_io_err_t status;
    int64_t result;
};

struct keel_offload_pool {
    keel_os_mutex_t gate;
    keel_os_cond_t available;
    keel_carrier_waker_t drain_waker;
    keel_os_thread_t* workers;
    size_t worker_count;
    size_t capacity;
    size_t users;
    bool stopping;
    offload_queue_t queue;
    offload_queue_t admission;
};

static KEEL_THREAD_LOCAL keel_offload_pool_t* active_offload_pool;

static void offload_push(offload_queue_t* queue, offload_job_t* job) {
    job->queue = queue;
    job->prev = queue->tail;
    job->next = NULL;
    if (queue->tail) queue->tail->next = job;
    else queue->head = job;
    queue->tail = job;
    ++queue->count;
}

static void offload_remove(offload_job_t* job) {
    offload_queue_t* queue = job->queue;
    if (job->prev) job->prev->next = job->next;
    else queue->head = job->next;
    if (job->next) job->next->prev = job->prev;
    else queue->tail = job->prev;
    --queue->count;
    job->queue = NULL;
}

static void offload_promote(keel_offload_pool_t* pool) {
    if (pool->admission.head && pool->queue.count < pool->capacity) {
        offload_job_t* job = pool->admission.head;
        offload_remove(job);
        offload_push(&pool->queue, job);
        keel_os_cond_signal(&pool->available);
    }
}

static keel_carrier_waker_t offload_complete(offload_job_t* job, keel_io_err_t status,
                                            int64_t result) {
    job->phase = OFFLOAD_DONE;
    job->status = status;
    job->result = result;
    keel_waker_retain(job->waker);
    return job->waker;
}

static void offload_notify(keel_carrier_waker_t waker) {
    keel_waker_wake(waker);
    keel_waker_release(waker);
}

static bool offload_expired(uint64_t deadline_ns) {
    return deadline_ns && deadline_ns <= keel_monotonic_now_ns();
}

static void offload_cancel(void* arg) {
    offload_job_t* job = arg;
    keel_offload_pool_t* pool = job->pool;
    keel_carrier_waker_t waker = {0};
    keel_os_mutex_lock(&pool->gate);
    job->canceled = true;
    if (job->phase == OFFLOAD_QUEUED) {
        offload_remove(job);
        offload_promote(pool);
        waker = offload_complete(job, KEEL_IO_CANCELED, 0);
    }
    keel_os_mutex_unlock(&pool->gate);
    offload_notify(waker);
}

static void offload_worker(void* arg) {
    keel_offload_pool_t* pool = arg;
    active_offload_pool = pool;
    keel_os_mutex_lock(&pool->gate);
    for (;;) {
        while (!pool->queue.head && !pool->stopping)
            keel_os_cond_wait(&pool->available, &pool->gate, 0);
        offload_job_t* job = pool->queue.head;
        if (!job) break;
        offload_remove(job);
        offload_promote(pool);
        int64_t result = 0;
        keel_io_err_t status = KEEL_IO_WOULD_BLOCK;
        if (!offload_expired(job->deadline_ns)) {
            job->phase = OFFLOAD_RUNNING;
            keel_os_mutex_unlock(&pool->gate);
            result = job->fn(job->arg);
            keel_os_mutex_lock(&pool->gate);
            if (job->canceled) status = KEEL_IO_CANCELED;
            else if (!offload_expired(job->deadline_ns)) status = KEEL_IO_OK;
        }
        keel_carrier_waker_t waker = offload_complete(job, status, result);
        keel_os_mutex_unlock(&pool->gate);
        offload_notify(waker);
        keel_os_mutex_lock(&pool->gate);
    }
    keel_os_mutex_unlock(&pool->gate);
    active_offload_pool = NULL;
}

keel_offload_pool_t* keel_offload_pool_create(size_t workers, size_t capacity) {
    if (!workers || !capacity || workers > SIZE_MAX / sizeof(keel_os_thread_t)) return NULL;
    keel_offload_pool_t* pool = calloc(1, sizeof(*pool));
    if (!pool) return NULL;
    pool->capacity = capacity;
    pool->workers = calloc(workers, sizeof(*pool->workers));
    if (!pool->workers) goto free_pool;
    if (!keel_os_mutex_init(&pool->gate)) goto free_workers;
    if (!keel_os_cond_init(&pool->available)) goto destroy_gate;
    for (; pool->worker_count < workers; ++pool->worker_count) {
        if (!keel_os_thread_start(&pool->workers[pool->worker_count], offload_worker, pool)) {
            keel_offload_pool_destroy(pool);
            return NULL;
        }
    }
    return pool;

destroy_gate:
    keel_os_mutex_destroy(&pool->gate);
free_workers:
    free(pool->workers);
free_pool:
    free(pool);
    return NULL;
}

void keel_offload_pool_destroy(keel_offload_pool_t* pool) {
    if (!pool) return;
    keel_os_mutex_lock(&pool->gate);
    pool->stopping = true;
    keel_os_cond_broadcast(&pool->available);
    io_wait_for_users(&pool->gate, &pool->users, &pool->drain_waker);
    keel_os_mutex_unlock(&pool->gate);
    for (size_t i = 0; i < pool->worker_count; ++i) keel_os_thread_join(pool->workers[i]);
    keel_os_cond_destroy(&pool->available);
    keel_os_mutex_destroy(&pool->gate);
    free(pool->workers);
    free(pool);
}

static keel_io_err_t offload_run(keel_offload_pool_t* pool, keel_blocking_fn_t fn, void* arg,
                                 keel_cancel_state_t* cancel, int64_t* out_res, bool wait_admission) {
    if (!pool || !fn) return KEEL_IO_OTHER;
    if (active_offload_pool == pool) return KEEL_IO_WOULD_BLOCK;

    uint64_t deadline_ns = cancel && cancel->deadline_ns > 0 ? (uint64_t)cancel->deadline_ns : 0;
    if (offload_expired(deadline_ns)) return KEEL_IO_WOULD_BLOCK;
    /* `job` and the caller's `arg` live on this coroutine's stack. A foreign
     * offload worker may retain pointers into either until completion, so keep
     * the stack mapped in place for the whole publication window. */
    bool pin = keel_carrier_may_freeze();
    if (pin) keel_coro_pin_freeze();
    offload_job_t job = {
        .pool = pool, .fn = fn, .arg = arg, .deadline_ns = deadline_ns, .status = KEEL_IO_OTHER
    };
    job.waker = keel_coro_arm_waker();
    if (!job.waker.target) {
        if (pin) keel_coro_unpin_freeze();
        return KEEL_IO_OTHER;
    }

    keel_os_mutex_lock(&pool->gate);
    ++pool->users;
    keel_os_mutex_unlock(&pool->gate);
    keel_cancel_subscription_t* subscription = keel_cancel_subscribe(cancel, offload_cancel, &job);

    keel_os_mutex_lock(&pool->gate);
    bool queued = false;
    if (job.canceled) {
        job.status = KEEL_IO_CANCELED;
    } else if (pool->stopping) {
        job.status = KEEL_IO_CLOSED;
    } else if (offload_expired(job.deadline_ns)) {
        job.status = KEEL_IO_WOULD_BLOCK;
    } else if (pool->queue.count < pool->capacity) {
        job.phase = OFFLOAD_QUEUED;
        offload_push(&pool->queue, &job);
        keel_os_cond_signal(&pool->available);
        queued = true;
    } else if (wait_admission) {
        job.phase = OFFLOAD_QUEUED;
        offload_push(&pool->admission, &job);
        queued = true;
    } else {
        job.status = KEEL_IO_WOULD_BLOCK;
    }
    keel_os_mutex_unlock(&pool->gate);

    if (queued && !keel_coro_park_with_waker(job.waker, job.deadline_ns)) {
        keel_os_mutex_lock(&pool->gate);
        if (job.phase == OFFLOAD_QUEUED) {
            offload_remove(&job);
            offload_promote(pool);
            job.phase = OFFLOAD_DONE;
            job.status = KEEL_IO_WOULD_BLOCK;
        } else if (job.phase == OFFLOAD_RUNNING) {
            /* The worker may still be using the caller's argument. Switch to
             * an untimed wait for completion before unwinding its stack. */
            keel_coro_disarm_waker(job.waker);
            keel_waker_release(job.waker);
            job.waker = keel_coro_arm_waker();
            if (!job.waker.target) abort();
            keel_os_mutex_unlock(&pool->gate);
            keel_coro_park_with_waker(job.waker, 0);
            keel_os_mutex_lock(&pool->gate);
        }
        keel_os_mutex_unlock(&pool->gate);
    }
    keel_coro_disarm_waker(job.waker);
    keel_waker_release(job.waker);
    keel_cancel_unsubscribe(subscription);
    keel_os_mutex_lock(&pool->gate);
    if (--pool->users == 0) keel_waker_wake(pool->drain_waker);
    keel_os_mutex_unlock(&pool->gate);

    if (job.status == KEEL_IO_OK && out_res) *out_res = job.result;
    if (pin) keel_coro_unpin_freeze();
    return job.status;
}

keel_io_err_t keel_offload_pool_run(keel_offload_pool_t* pool, keel_blocking_fn_t fn, void* arg,
                                   keel_cancel_state_t* cancel, int64_t* out_res) {
    return offload_run(pool, fn, arg, cancel, out_res, false);
}

/* The default pool is process-owned. Explicit pools have a scoped drain API. */
static keel_offload_pool_t* default_offload_pool;
#if defined(_WIN32)
static INIT_ONCE default_pool_once = INIT_ONCE_STATIC_INIT;

static BOOL CALLBACK offload_init_default(PINIT_ONCE once, PVOID arg, PVOID* result) {
    (void)once;
    (void)arg;
    (void)result;
    default_offload_pool = keel_offload_pool_create(2, 64);
    return TRUE;
}
#else
static pthread_once_t default_pool_once = PTHREAD_ONCE_INIT;

static void offload_init_default(void) {
    default_offload_pool = keel_offload_pool_create(2, 64);
}
#endif

int64_t keel_ffi_offload_blocking(keel_blocking_fn_t fn, void* arg) {
    if (!fn) return 0;
    if (keel_current_carrier().hooks->is_coro) {
#if defined(_WIN32)
        InitOnceExecuteOnce(&default_pool_once, offload_init_default, NULL, NULL);
#else
        pthread_once(&default_pool_once, offload_init_default);
#endif
        int64_t result;
        if (default_offload_pool &&
            offload_run(default_offload_pool, fn, arg, NULL, &result, true) == KEEL_IO_OK)
            return result;
    }
    return fn(arg);
}

/* Linear positional file I/O. The loop gate serializes submission, completion,
 * and the move from the owner's table to the orphan table. */

enum { IOBUF_BUCKET_COUNT = 256, LINEAR_IO_CAPACITY = 64 };

struct keel_iobuf {
    keel_iobuf_t* next;
    void* data;
    size_t size;
    size_t alignment;
    keel_iobuf_state_t state;
};

static keel_wait_gate_t iobuf_gate;
static keel_iobuf_t* iobuf_buckets[IOBUF_BUCKET_COUNT];
static size_t iobuf_live;

static keel_iobuf_t** iobuf_link(const keel_iobuf_t* buf) {
    size_t bucket = ((uintptr_t)buf >> 4) % IOBUF_BUCKET_COUNT;
    keel_iobuf_t** link = &iobuf_buckets[bucket];
    while (*link && *link != buf) link = &(*link)->next;
    return link;
}

static size_t iobuf_page_size(void) {
#if defined(_WIN32)
    SYSTEM_INFO info;
    GetSystemInfo(&info);
    return info.dwPageSize;
#else
    long size = sysconf(_SC_PAGESIZE);
    return size > 0 ? (size_t)size : 0;
#endif
}

keel_iobuf_t* keel_iobuf_alloc(size_t size) {
    if (!size || size > INT_MAX) return NULL;
    size_t alignment = iobuf_page_size();
    if (!alignment) return NULL;
    keel_iobuf_t* buf = malloc(sizeof(*buf));
    if (!buf) return NULL;
    keel_allocator_t allocator = keel_system_allocator();
    void* data = allocator.alloc(allocator.ctx, (keel_layout_t){size, alignment}, NULL);
    if (!data) {
        free(buf);
        return NULL;
    }

    *buf = (keel_iobuf_t){.data = data, .size = size, .alignment = alignment,
                          .state = KEEL_IOBUF_OWNED_USER};
    keel_wait_gate_lock(&iobuf_gate);
    *iobuf_link(buf) = buf;
    ++iobuf_live;
    keel_wait_gate_unlock(&iobuf_gate);
    return buf;
}

static bool iobuf_delete(keel_iobuf_t* buf, keel_iobuf_state_t expected) {
    keel_wait_gate_lock(&iobuf_gate);
    keel_iobuf_t** link = iobuf_link(buf);
    if (!*link || (*link)->state != expected) {
        keel_wait_gate_unlock(&iobuf_gate);
        return false;
    }
    *link = buf->next;
    buf->state = KEEL_IOBUF_FREED;
    --iobuf_live;
    keel_wait_gate_unlock(&iobuf_gate);

    keel_allocator_t allocator = keel_system_allocator();
    allocator.free(allocator.ctx, buf->data, buf->size, buf->alignment);
    free(buf);
    return true;
}

bool keel_iobuf_free(keel_iobuf_t* buf) {
    return iobuf_delete(buf, KEEL_IOBUF_OWNED_USER);
}

static bool iobuf_move(keel_iobuf_t* buf, keel_iobuf_state_t from, keel_iobuf_state_t to) {
    keel_wait_gate_lock(&iobuf_gate);
    keel_iobuf_t* known = *iobuf_link(buf);
    bool moved = known && known->state == from;
    if (moved) known->state = to;
    keel_wait_gate_unlock(&iobuf_gate);
    return moved;
}

void* keel_iobuf_data(keel_iobuf_t* buf) {
    keel_wait_gate_lock(&iobuf_gate);
    keel_iobuf_t* known = *iobuf_link(buf);
    void* data = known && known->state == KEEL_IOBUF_OWNED_USER ? known->data : NULL;
    keel_wait_gate_unlock(&iobuf_gate);
    return data;
}

size_t keel_iobuf_size(const keel_iobuf_t* buf) {
    keel_wait_gate_lock(&iobuf_gate);
    const keel_iobuf_t* known = *iobuf_link(buf);
    size_t size = known ? known->size : 0;
    keel_wait_gate_unlock(&iobuf_gate);
    return size;
}

keel_iobuf_state_t keel_iobuf_state(const keel_iobuf_t* buf) {
    keel_wait_gate_lock(&iobuf_gate);
    const keel_iobuf_t* known = *iobuf_link(buf);
    keel_iobuf_state_t state = known ? known->state : KEEL_IOBUF_FREED;
    keel_wait_gate_unlock(&iobuf_gate);
    return state;
}

size_t keel_iobuf_live_count(void) {
    keel_wait_gate_lock(&iobuf_gate);
    size_t count = iobuf_live;
    keel_wait_gate_unlock(&iobuf_gate);
    return count;
}

struct keel_inflight_io {
    keel_io_loop_t* loop;
    keel_iobuf_t* buf;
    keel_cleanup_node_t cleanup;
    keel_completion_t done;
    keel_io_result_t result;
    uint64_t id;
    uint64_t offset;
    bool write;
    bool completed;
    bool queued;
#if defined(_WIN32)
    HANDLE file;
    OVERLAPPED overlapped;
#else
    int file;
#if defined(__linux__)
    bool cancel_submitted;
#elif defined(__APPLE__) && defined(SIGEV_KEVENT)
    struct aiocb aio;
#endif
#endif
};

typedef struct {
    keel_inflight_io_t* entries[LINEAR_IO_CAPACITY];
    size_t count;
    size_t reaped;
} keel_orphan_cqe_table_t;

#if defined(__linux__)
typedef struct {
    int fd;
    void* sq_map;
    void* cq_map;
    size_t sq_size;
    size_t cq_size;
    size_t sqes_size;
    _Atomic unsigned* sq_head;
    _Atomic unsigned* sq_tail;
    _Atomic unsigned* cq_head;
    _Atomic unsigned* cq_tail;
    unsigned sq_mask;
    unsigned cq_mask;
    unsigned* sq_array;
    struct io_uring_sqe* sqes;
    struct io_uring_cqe* cqes;
    size_t pending_cancels;
} linear_uring_t;
#endif

#if defined(_WIN32)
typedef NTSTATUS (NTAPI *linear_query_object_t)(HANDLE, OBJECT_INFORMATION_CLASS,
                                                PVOID, ULONG, PULONG);
#endif

struct keel_io_loop {
    keel_os_mutex_t gate;
    keel_os_thread_t driver;
    keel_io_backend_t backend;
    bool stopping;
    uint64_t sequence;
    keel_inflight_io_t* live[LINEAR_IO_CAPACITY];
    keel_orphan_cqe_table_t orphans;
#if defined(_WIN32)
    HANDLE port;
    linear_query_object_t query_object;
#else
    keel_io_engine_t poll;
#if defined(__linux__)
    int control;
    linear_uring_t ring;
#endif
#endif
};

static size_t linear_io_slot(uint64_t id) { return (size_t)(id % LINEAR_IO_CAPACITY); }

static keel_inflight_io_t* linear_io_find(keel_io_loop_t* loop, size_t slot) {
    return loop->live[slot] ? loop->live[slot] : loop->orphans.entries[slot];
}

static void linear_io_close_file(keel_inflight_io_t* io) {
    if (io->loop->backend == KEEL_IO_BACKEND_SIMULATED) return;
#if defined(_WIN32)
    CloseHandle(io->file);
#else
    close(io->file);
#endif
}

static void linear_io_reclaim(keel_io_loop_t* loop, size_t slot) {
    keel_inflight_io_t* io = loop->orphans.entries[slot];
    if (!io->completed || !iobuf_delete(io->buf, KEEL_IOBUF_ORPHANED_AWAITING_CQE)) {
        keel_rt_fatal_trap("linear I/O reclaimed before original completion");
    }
    loop->orphans.entries[slot] = NULL;
    --loop->orphans.count;
    ++loop->orphans.reaped;
    free(io);
}

/* The only path that releases the backend's buffer ownership. Called once
 * for the original operation and never for an async cancel acknowledgment. */
static void linear_io_complete(keel_io_loop_t* loop, uint64_t id, keel_io_result_t result) {
    size_t slot = linear_io_slot(id);
    keel_inflight_io_t* io = linear_io_find(loop, slot);
    if (!io || io->id != id || io->completed) return;
    io->result = result;
    io->completed = true;
    linear_io_close_file(io);
    if (loop->orphans.entries[slot]) linear_io_reclaim(loop, slot);
    else keel_completion_complete(&io->done);
}

static keel_io_result_t linear_io_result(const keel_inflight_io_t* io, size_t count, keel_io_err_t error) {
    if (error == KEEL_IO_OK && !io->write && !count) error = KEEL_IO_EOF;
    return (keel_io_result_t){count, error};
}

#if !defined(_WIN32)
static keel_io_err_t linear_io_errno(int error) {
    switch (error) {
    case 0: return KEEL_IO_OK;
    case ECANCELED: return KEEL_IO_CANCELED;
    case EBADF: return KEEL_IO_CLOSED;
    case EACCES:
    case EPERM: return KEEL_IO_PERMISSION_DENIED;
    case EROFS: return KEEL_IO_READ_ONLY;
    case EAGAIN: return KEEL_IO_WOULD_BLOCK;
    default: return KEEL_IO_OTHER;
    }
}
#endif

#if !defined(_WIN32)
static void linear_posix_do_work(keel_io_loop_t* loop) {
    for (size_t slot = 0; slot < LINEAR_IO_CAPACITY; ++slot) {
        keel_inflight_io_t* io = linear_io_find(loop, slot);
        if (!io || !io->queued) continue;
        io->queued = false;
        if (loop->orphans.entries[slot]) {
            linear_io_complete(loop, io->id, (keel_io_result_t){0, KEEL_IO_CANCELED});
            continue;
        }
        keel_os_mutex_unlock(&loop->gate);
        ssize_t rc;
        do {
            rc = io->write ? pwrite(io->file, io->buf->data, io->buf->size, (off_t)io->offset)
                           : pread(io->file, io->buf->data, io->buf->size, (off_t)io->offset);
        } while (rc < 0 && errno == EINTR);
        keel_io_result_t result = linear_io_result(io, rc < 0 ? 0 : (size_t)rc,
                                                    rc < 0 ? linear_io_errno(errno) : KEEL_IO_OK);
        keel_os_mutex_lock(&loop->gate);
        linear_io_complete(loop, io->id, result);
    }
}

static bool linear_io_open_file(keel_inflight_io_t* io, intptr_t fd) {
    if (fd < 0 || fd > INT_MAX) return false;
    int file = fcntl((int)fd, F_DUPFD_CLOEXEC, 0);
    if (file < 0) return false;
    struct stat info;
    int flags = fcntl(file, F_GETFL);
    if (flags < 0 || fstat(file, &info) != 0 || !S_ISREG(info.st_mode) ||
        (io->write ? ((flags & O_ACCMODE) == O_RDONLY || (flags & O_APPEND))
                   : (flags & O_ACCMODE) == O_WRONLY)) {
        close(file);
        return false;
    }
    io->file = file;
    return true;
}
#endif

#if defined(__linux__)
static void linear_uring_destroy(linear_uring_t* ring) {
    close(ring->fd);
    if (ring->sqes) munmap(ring->sqes, ring->sqes_size);
    if (ring->cq_map && ring->cq_map != ring->sq_map) munmap(ring->cq_map, ring->cq_size);
    if (ring->sq_map) munmap(ring->sq_map, ring->sq_size);
    *ring = (linear_uring_t){.fd = -1};
}

static bool linear_uring_probe(int fd) {
    enum { probe_ops = 128 };
    struct io_uring_probe* probe = calloc(1, sizeof(*probe) + probe_ops * sizeof(probe->ops[0]));
    if (!probe) return false;
    bool read_ok = false, write_ok = false, cancel_ok = false;
    if (syscall(SYS_io_uring_register, fd, IORING_REGISTER_PROBE, probe, probe_ops) == 0) {
        for (unsigned i = 0; i < probe->ops_len; ++i) {
            if (!(probe->ops[i].flags & IO_URING_OP_SUPPORTED)) continue;
            if (probe->ops[i].op == IORING_OP_READ) read_ok = true;
            if (probe->ops[i].op == IORING_OP_WRITE) write_ok = true;
            if (probe->ops[i].op == IORING_OP_ASYNC_CANCEL) cancel_ok = true;
        }
    }
    free(probe);
    return read_ok && write_ok && cancel_ok;
}

static void* linear_uring_map(int fd, size_t size, off_t offset) {
    void* ptr = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, offset);
    return ptr == MAP_FAILED ? NULL : ptr;
}

static bool linear_uring_init(linear_uring_t* ring) {
    struct io_uring_params params = {0};
    ring->fd = (int)syscall(SYS_io_uring_setup, LINEAR_IO_CAPACITY * 2, &params);
    if (ring->fd < 0) return false;
    /* Each table slot holds at most one original CQE. Cancel acknowledgments
     * have a separate quota, even after the original has been retired. */
    if (!(params.features & IORING_FEAT_NODROP) ||
        params.cq_entries < 2 * LINEAR_IO_CAPACITY || !linear_uring_probe(ring->fd) ||
        syscall(SYS_io_uring_enter, ring->fd, 0u, 0u, 0u, NULL, 0u) < 0) goto fail;

    ring->sq_size = params.sq_off.array + params.sq_entries * sizeof(unsigned);
    ring->cq_size = params.cq_off.cqes + params.cq_entries * sizeof(struct io_uring_cqe);
    bool single_map = (params.features & IORING_FEAT_SINGLE_MMAP) != 0;
    if (single_map && ring->sq_size < ring->cq_size) ring->sq_size = ring->cq_size;
    ring->sq_map = linear_uring_map(ring->fd, ring->sq_size, IORING_OFF_SQ_RING);
    ring->cq_map = single_map ? ring->sq_map : linear_uring_map(ring->fd, ring->cq_size, IORING_OFF_CQ_RING);
    ring->sqes_size = params.sq_entries * sizeof(struct io_uring_sqe);
    ring->sqes = linear_uring_map(ring->fd, ring->sqes_size, IORING_OFF_SQES);
    if (!ring->sq_map || !ring->cq_map || !ring->sqes) goto fail;
    char* sq = ring->sq_map;
    char* cq = ring->cq_map;
    ring->sq_head = (_Atomic unsigned*)(sq + params.sq_off.head);
    ring->sq_tail = (_Atomic unsigned*)(sq + params.sq_off.tail);
    ring->sq_mask = *(const unsigned*)(sq + params.sq_off.ring_mask);
    ring->sq_array = (unsigned*)(sq + params.sq_off.array);
    ring->cq_head = (_Atomic unsigned*)(cq + params.cq_off.head);
    ring->cq_tail = (_Atomic unsigned*)(cq + params.cq_off.tail);
    ring->cq_mask = *(const unsigned*)(cq + params.cq_off.ring_mask);
    ring->cqes = (struct io_uring_cqe*)(cq + params.cq_off.cqes);
    return true;
fail:
    linear_uring_destroy(ring);
    return false;
}

static bool linear_uring_submit(linear_uring_t* ring, struct io_uring_sqe sqe) {
    unsigned tail = atomic_load_explicit(ring->sq_tail, memory_order_relaxed);
    if (atomic_load_explicit(ring->sq_head, memory_order_acquire) != tail) return false;
    unsigned index = tail & ring->sq_mask;
    ring->sqes[index] = sqe;
    ring->sq_array[index] = index;
    atomic_store_explicit(ring->sq_tail, tail + 1, memory_order_release);
    for (;;) {
        long submitted = syscall(SYS_io_uring_enter, ring->fd, 1u, 0u, 0u, NULL, 0u);
        int error = errno;
        if (submitted == 1 || atomic_load_explicit(ring->sq_head, memory_order_acquire) != tail) return true;
        if (submitted < 0 && error == EINTR) continue;
        /* This ring has one serialized submitter and no SQPOLL. The kernel
         * has returned without consuming the SQE, so restoring tail is safe. */
        atomic_store_explicit(ring->sq_tail, tail, memory_order_release);
        return false;
    }
}

static void linear_uring_drain(keel_io_loop_t* loop) {
    linear_uring_t* ring = &loop->ring;
    unsigned head = atomic_load_explicit(ring->cq_head, memory_order_relaxed);
    unsigned tail = atomic_load_explicit(ring->cq_tail, memory_order_acquire);
    while (head != tail) {
        struct io_uring_cqe cqe = ring->cqes[head & ring->cq_mask];
        atomic_store_explicit(ring->cq_head, ++head, memory_order_release);
        if (!cqe.user_data) {
            if (!ring->pending_cancels) keel_rt_fatal_trap("unmatched file I/O cancel acknowledgment");
            --ring->pending_cancels;
            continue;
        }
        keel_inflight_io_t* io = linear_io_find(loop, linear_io_slot(cqe.user_data));
        if (!io || io->id != cqe.user_data) keel_rt_fatal_trap("unmatched file I/O completion");
        size_t count = cqe.res < 0 ? 0 : (size_t)cqe.res;
        keel_io_err_t error = cqe.res < 0 ? linear_io_errno(-cqe.res) : KEEL_IO_OK;
        linear_io_complete(loop, cqe.user_data, linear_io_result(io, count, error));
    }
}

static bool linear_uring_cancel(keel_io_loop_t* loop, keel_inflight_io_t* io) {
    linear_uring_t* ring = &loop->ring;
    if (io->cancel_submitted) return true;
    if (ring->pending_cancels >= LINEAR_IO_CAPACITY) return false;
    struct io_uring_sqe sqe = {.opcode = IORING_OP_ASYNC_CANCEL, .fd = -1, .addr = io->id};
    if (!linear_uring_submit(ring, sqe)) return false;
    ++ring->pending_cancels;
    io->cancel_submitted = true;
    return true;
}

static void linear_backend_signal(keel_io_loop_t* loop) {
    uint64_t one = 1;
    while (write(loop->control, &one, sizeof(one)) < 0 && errno == EINTR) {}
}

static bool linear_backend_init(keel_io_loop_t* loop) {
    if (!keel_io_engine_init(&loop->poll)) return false;
    loop->control = eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
    if (loop->control < 0 || !keel_io_engine_watch_read(&loop->poll, loop->control, NULL)) {
        if (loop->control >= 0) close(loop->control);
        keel_io_engine_destroy(&loop->poll);
        return false;
    }
    loop->backend = KEEL_IO_BACKEND_EPOLL;
    /* io_uring is opt-in for positional file I/O. Keep epoll if the
     * kernel, sandbox, or required operations are unavailable. */
    const char* uring = getenv("KEEL_IO_URING");
    if (uring && strcmp(uring, "1") == 0 && linear_uring_init(&loop->ring)) {
        if (keel_io_engine_watch_read(&loop->poll, loop->ring.fd, &loop->ring)) {
            loop->backend = KEEL_IO_BACKEND_IO_URING;
        } else {
            linear_uring_destroy(&loop->ring);
        }
    }
    return true;
}

static void linear_backend_destroy(keel_io_loop_t* loop) {
    if (loop->backend == KEEL_IO_BACKEND_IO_URING) linear_uring_destroy(&loop->ring);
    close(loop->control);
    keel_io_engine_destroy(&loop->poll);
}

static bool linear_backend_submit(keel_inflight_io_t* io) {
    keel_io_loop_t* loop = io->loop;
    if (loop->backend == KEEL_IO_BACKEND_EPOLL) {
        io->queued = true;
        linear_backend_signal(loop);
        return true;
    }
    struct io_uring_sqe sqe = {
        .opcode = io->write ? IORING_OP_WRITE : IORING_OP_READ,
        .flags = IOSQE_ASYNC, .fd = io->file, .off = io->offset,
        .addr = (uintptr_t)io->buf->data, .len = (uint32_t)io->buf->size, .user_data = io->id,
    };
    return linear_uring_submit(&loop->ring, sqe);
}

static void linear_backend_cancel(keel_inflight_io_t* io) {
    keel_io_loop_t* loop = io->loop;
    if (loop->backend == KEEL_IO_BACKEND_IO_URING && !linear_uring_cancel(loop, io)) {
        linear_backend_signal(loop);
    }
}

static void linear_backend_driver(void* arg) {
    keel_io_loop_t* loop = arg;
    keel_os_mutex_lock(&loop->gate);
    for (;;) {
        bool retry_cancel = false;
        if (loop->backend == KEEL_IO_BACKEND_IO_URING) {
            linear_uring_drain(loop);
            for (size_t i = 0; i < LINEAR_IO_CAPACITY; ++i) {
                keel_inflight_io_t* io = loop->orphans.entries[i];
                if (io && !linear_uring_cancel(loop, io)) retry_cancel = true;
            }
        } else {
            linear_posix_do_work(loop);
        }
        if (loop->stopping && !loop->orphans.count && !loop->ring.pending_cancels) break;
        keel_os_mutex_unlock(&loop->gate);
        int ready = keel_io_engine_poll(&loop->poll, NULL, 2, retry_cancel ? 10 : -1);
        if (ready < 0 && errno != EINTR) keel_rt_fatal_trap("file I/O epoll wait failed");
        uint64_t counter;
        while (read(loop->control, &counter, sizeof(counter)) < 0 && errno == EINTR) {}
        keel_os_mutex_lock(&loop->gate);
    }
    keel_os_mutex_unlock(&loop->gate);
}

#elif defined(_WIN32)
static keel_io_err_t linear_win_error(DWORD error) {
    switch (error) {
    case ERROR_SUCCESS: return KEEL_IO_OK;
    case ERROR_HANDLE_EOF: return KEEL_IO_EOF;
    case ERROR_OPERATION_ABORTED: return KEEL_IO_CANCELED;
    case ERROR_INVALID_HANDLE: return KEEL_IO_CLOSED;
    case ERROR_ACCESS_DENIED: return KEEL_IO_PERMISSION_DENIED;
    case ERROR_WRITE_PROTECT: return KEEL_IO_READ_ONLY;
    default: return KEEL_IO_OTHER;
    }
}

static bool linear_io_open_file(keel_inflight_io_t* io, intptr_t fd) {
    HANDLE file = (HANDLE)fd;
    if (!file || file == INVALID_HANDLE_VALUE) return false;
    HANDLE process = GetCurrentProcess();
    HANDLE stable;
    if (!DuplicateHandle(process, file, process, &stable, 0, FALSE, DUPLICATE_SAME_ACCESS)) return false;
    ACCESS_MASK access = io->write ? FILE_WRITE_DATA : FILE_READ_DATA;
    PUBLIC_OBJECT_BASIC_INFORMATION object;
    FILE_STANDARD_INFO standard;
    io->file = INVALID_HANDLE_VALUE;
    if (GetFileType(stable) == FILE_TYPE_DISK &&
        io->loop->query_object(stable, ObjectBasicInformation, &object, sizeof(object), NULL) == 0 &&
        (object.GrantedAccess & access) == access &&
        GetFileInformationByHandleEx(stable, FileStandardInfo, &standard, sizeof(standard)) &&
        !standard.Directory) {
        /* A duplicate shares the original's IOCP association. Reopen the
         * file by handle with access bounded by the caller's grant. */
        io->file = ReOpenFile(stable, access, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                              FILE_FLAG_OVERLAPPED);
    }
    CloseHandle(stable);
    return io->file != INVALID_HANDLE_VALUE;
}

static bool linear_backend_init(keel_io_loop_t* loop) {
    HMODULE ntdll = GetModuleHandleW(L"ntdll.dll");
    if (!ntdll) return false;
    FARPROC symbol = GetProcAddress(ntdll, "NtQueryObject");
    if (!symbol) return false;
    memcpy(&loop->query_object, &symbol, sizeof(symbol));
    loop->port = CreateIoCompletionPort(INVALID_HANDLE_VALUE, NULL, 0, 1);
    loop->backend = KEEL_IO_BACKEND_IOCP;
    return loop->port != NULL;
}

static void linear_backend_destroy(keel_io_loop_t* loop) {
    CloseHandle(loop->port);
}

static bool linear_backend_submit(keel_inflight_io_t* io) {
    keel_io_loop_t* loop = io->loop;
    if (!CreateIoCompletionPort(io->file, loop->port, 0, 0)) return false;
    io->overlapped.Offset = (DWORD)io->offset;
    io->overlapped.OffsetHigh = (DWORD)(io->offset >> 32);
    DWORD unused;
    BOOL ok = io->write ? WriteFile(io->file, io->buf->data, (DWORD)io->buf->size, &unused, &io->overlapped)
                        : ReadFile(io->file, io->buf->data, (DWORD)io->buf->size, &unused, &io->overlapped);
    if (!ok) {
        DWORD error = GetLastError();
        if (error != ERROR_IO_PENDING) {
            /* An immediate error generates no packet. No kernel use remains. */
            linear_io_complete(loop, io->id, linear_io_result(io, 0, linear_win_error(error)));
        }
    }
    return true;
}

static void linear_backend_cancel(keel_inflight_io_t* io) {
    (void)CancelIoEx(io->file, &io->overlapped);
}

static void linear_backend_signal(keel_io_loop_t* loop) {
    if (!PostQueuedCompletionStatus(loop->port, 0, 0, NULL)) {
        keel_rt_fatal_trap("file I/O completion port wake failed");
    }
}

static void linear_backend_driver(void* arg) {
    keel_io_loop_t* loop = arg;
    for (;;) {
        DWORD count;
        ULONG_PTR key;
        OVERLAPPED* overlap = NULL;
        BOOL ok = GetQueuedCompletionStatus(loop->port, &count, &key, &overlap, INFINITE);
        DWORD error = ok ? ERROR_SUCCESS : GetLastError();
        if (!overlap && !ok) keel_rt_fatal_trap("file I/O completion port wait failed");
        keel_os_mutex_lock(&loop->gate);
        if (overlap) {
            keel_inflight_io_t* io = CONTAINING_RECORD(overlap, keel_inflight_io_t, overlapped);
            linear_io_complete(loop, io->id, linear_io_result(io, count, linear_win_error(error)));
        }
        bool drained = loop->stopping && !loop->orphans.count;
        keel_os_mutex_unlock(&loop->gate);
        if (drained) return;
    }
}

#else
static int linear_kqueue_control(keel_io_loop_t* loop, uint16_t flags, uint32_t fflags) {
    int rc;
    do {
#if defined(__APPLE__)
        struct kevent64_s control = {.filter = EVFILT_USER, .flags = flags, .fflags = fflags};
        rc = kevent64(loop->poll.epoll_fd, &control, 1, NULL, 0, 0, NULL);
#else
        struct kevent control;
        EV_SET(&control, 0, EVFILT_USER, flags, fflags, 0, NULL);
        rc = kevent(loop->poll.epoll_fd, &control, 1, NULL, 0, NULL);
#endif
    } while (rc < 0 && errno == EINTR);
    return rc;
}

static bool linear_backend_init(keel_io_loop_t* loop) {
    if (!keel_io_engine_init(&loop->poll)) return false;
    if (!loop->poll.epoll_fd) {
        int fd = fcntl(loop->poll.epoll_fd, F_DUPFD_CLOEXEC, 1);
        keel_io_engine_destroy(&loop->poll);
        if (fd < 0) return false;
        loop->poll.epoll_fd = fd;
    }
    if (linear_kqueue_control(loop, EV_ADD | EV_CLEAR, 0) < 0) {
        keel_io_engine_destroy(&loop->poll);
        return false;
    }
    loop->backend = KEEL_IO_BACKEND_KQUEUE;
    return true;
}

static void linear_backend_destroy(keel_io_loop_t* loop) {
    keel_io_engine_destroy(&loop->poll);
}

static void linear_backend_signal(keel_io_loop_t* loop);

static bool linear_backend_submit(keel_inflight_io_t* io) {
#if defined(__APPLE__) && defined(SIGEV_KEVENT)
    io->aio.aio_fildes = io->file;
    io->aio.aio_offset = (off_t)io->offset;
    io->aio.aio_buf = io->buf->data;
    io->aio.aio_nbytes = io->buf->size;
    io->aio.aio_sigevent.sigev_notify = SIGEV_KEVENT;
    io->aio.aio_sigevent.sigev_signo = io->loop->poll.epoll_fd;
    io->aio.aio_sigevent.sigev_value.sival_ptr = (void*)(uintptr_t)io->id;
    if ((io->write ? aio_write(&io->aio) : aio_read(&io->aio)) == 0) return true;
    if (errno != EINVAL && errno != EAGAIN && errno != ENOSYS && errno != EOPNOTSUPP) return false;
#endif
    /* Older Darwin kernels lack SIGEV_KEVENT. Run the positional syscall
     * on the kqueue driver and dispatch its original completion there. */
    io->queued = true;
    linear_backend_signal(io->loop);
    return true;
}

static void linear_backend_cancel(keel_inflight_io_t* io) {
    /* Darwin can omit EVFILT_AIO for requests canceled in its AIO queue.
     * The orphan remains armed until the ordinary completion arrives. */
    (void)io;
}

static void linear_backend_signal(keel_io_loop_t* loop) {
    if (linear_kqueue_control(loop, 0, NOTE_TRIGGER) < 0) keel_rt_fatal_trap("file I/O kqueue wake failed");
}

static void linear_backend_driver(void* arg) {
    keel_io_loop_t* loop = arg;
    keel_os_mutex_lock(&loop->gate);
    for (;;) {
        linear_posix_do_work(loop);
        if (loop->stopping && !loop->orphans.count) break;
        keel_os_mutex_unlock(&loop->gate);
#if defined(__APPLE__)
        struct kevent64_s events[16];
        int count = kevent64(loop->poll.epoll_fd, NULL, 0, events, 16, 0, NULL);
#else
        struct kevent events[16];
        int count = kevent(loop->poll.epoll_fd, NULL, 0, events, 16, NULL);
#endif
        if (count < 0 && errno != EINTR) keel_rt_fatal_trap("file I/O kqueue wait failed");
        keel_os_mutex_lock(&loop->gate);
#if defined(__APPLE__) && defined(SIGEV_KEVENT)
        for (int i = 0; i < count; ++i) {
            if (events[i].filter != EVFILT_AIO) continue;
            uint64_t id = events[i].udata;
            keel_inflight_io_t* io = linear_io_find(loop, linear_io_slot(id));
            if (!io || io->id != id) keel_rt_fatal_trap("unmatched file AIO completion");
            /* Darwin consumes the AIO result when it delivers EVFILT_AIO. */
            int error = (int)events[i].ext[0];
            int64_t rc = (int64_t)events[i].ext[1];
            linear_io_complete(loop, id, linear_io_result(io, rc < 0 ? 0 : (size_t)rc, linear_io_errno(error)));
        }
#endif
    }
    keel_os_mutex_unlock(&loop->gate);
}
#endif

static keel_io_loop_t* linear_loop_create(bool simulated) {
    keel_io_loop_t* loop = calloc(1, sizeof(*loop));
    if (!loop) return NULL;
    if (!keel_os_mutex_init(&loop->gate)) goto free_loop;
    if (simulated) {
        loop->backend = KEEL_IO_BACKEND_SIMULATED;
        return loop;
    }
    if (!linear_backend_init(loop)) goto destroy_gate;
    if (keel_os_thread_start(&loop->driver, linear_backend_driver, loop)) return loop;
    linear_backend_destroy(loop);
destroy_gate:
    keel_os_mutex_destroy(&loop->gate);
free_loop:
    free(loop);
    return NULL;
}

keel_io_loop_t* keel_io_loop_create(void) { return linear_loop_create(false); }
keel_io_loop_t* keel_io_loop_create_simulated(void) { return linear_loop_create(true); }
keel_io_backend_t keel_io_loop_backend(const keel_io_loop_t* loop) { return loop->backend; }

bool keel_io_loop_destroy(keel_io_loop_t* loop) {
    if (!loop) return true;
    keel_os_mutex_lock(&loop->gate);
    for (size_t i = 0; i < LINEAR_IO_CAPACITY; ++i) {
        if (loop->live[i]) {
            keel_os_mutex_unlock(&loop->gate);
            return false;
        }
    }
    bool simulated = loop->backend == KEEL_IO_BACKEND_SIMULATED;
    if (simulated && loop->orphans.count) {
        keel_os_mutex_unlock(&loop->gate);
        return false;
    }
    loop->stopping = true;
    if (!simulated) linear_backend_signal(loop);
    keel_os_mutex_unlock(&loop->gate);
    if (!simulated) {
        keel_os_thread_join(loop->driver);
        linear_backend_destroy(loop);
    }
    keel_os_mutex_destroy(&loop->gate);
    free(loop);
    return true;
}

static void linear_io_cleanup(void* ctx, keel_cleanup_reason_t reason) {
    (void)reason;
    keel_inflight_io_t* io = ctx;
    keel_io_loop_t* loop = io->loop;
    keel_os_mutex_lock(&loop->gate);
    if (!iobuf_move(io->buf, KEEL_IOBUF_IN_FLIGHT_KERNEL, KEEL_IOBUF_ORPHANED_AWAITING_CQE)) {
        keel_rt_fatal_trap("file I/O orphan ownership mismatch");
    }
    size_t slot = linear_io_slot(io->id);
    loop->live[slot] = NULL;
    loop->orphans.entries[slot] = io;
    ++loop->orphans.count;
    if (io->completed) linear_io_reclaim(loop, slot);
    else if (loop->backend != KEEL_IO_BACKEND_SIMULATED) linear_backend_cancel(io);
    keel_os_mutex_unlock(&loop->gate);
}

static keel_inflight_io_t* linear_io_submit(keel_io_loop_t* loop, intptr_t fd, keel_iobuf_t** buf,
                                           uint64_t offset, bool write) {
    if (!loop || !buf || !*buf || offset > INT64_MAX ||
        !keel_cap_require(write ? KEEL_CAP_FS_WRITE : KEEL_CAP_FS_READ) ||
        keel_task_is_canceled() || keel_cancel_is_canceled(keel_task_io_cancel())) return NULL;
    keel_inflight_io_t* io = calloc(1, sizeof(*io));
    if (!io) return NULL;
    io->loop = loop;
    io->buf = *buf;
    io->offset = offset;
    io->write = write;
    keel_completion_init(&io->done);
    keel_os_mutex_lock(&loop->gate);
    size_t slot = 0;
    while (slot < LINEAR_IO_CAPACITY && linear_io_find(loop, slot)) ++slot;
    if (loop->stopping || slot == LINEAR_IO_CAPACITY ||
        loop->sequence == UINT64_MAX / LINEAR_IO_CAPACITY ||
        !iobuf_move(io->buf, KEEL_IOBUF_OWNED_USER, KEEL_IOBUF_IN_FLIGHT_KERNEL)) goto fail;
    if (io->buf->size > INT64_MAX - offset) goto restore_buf;

    bool simulated = loop->backend == KEEL_IO_BACKEND_SIMULATED;
    if (!simulated && !linear_io_open_file(io, fd)) goto restore_buf;
    io->id = (++loop->sequence * LINEAR_IO_CAPACITY) + slot;
    loop->live[slot] = io;
    keel_cleanup_push(&io->cleanup, KEEL_CLEANUP_KIND_USING, linear_io_cleanup, io);
    if (!simulated && !linear_backend_submit(io)) {
        keel_cleanup_remove(&io->cleanup);
        loop->live[slot] = NULL;
        linear_io_close_file(io);
        goto restore_buf;
    }
    *buf = NULL;
    keel_os_mutex_unlock(&loop->gate);
    return io;

restore_buf:
    iobuf_move(io->buf, KEEL_IOBUF_IN_FLIGHT_KERNEL, KEEL_IOBUF_OWNED_USER);
fail:
    keel_os_mutex_unlock(&loop->gate);
    free(io);
    return NULL;
}

keel_inflight_io_t* keel_io_submit_read(keel_io_loop_t* loop, intptr_t fd, keel_iobuf_t** buf, uint64_t offset) {
    return linear_io_submit(loop, fd, buf, offset, false);
}

keel_inflight_io_t* keel_io_submit_write(keel_io_loop_t* loop, intptr_t fd, keel_iobuf_t** buf, uint64_t offset) {
    return linear_io_submit(loop, fd, buf, offset, true);
}

uint64_t keel_io_inflight_id(const keel_inflight_io_t* io) { return io ? io->id : 0; }

void keel_io_cancel_inflight(keel_inflight_io_t* io) {
    if (!io) return;
    keel_cleanup_remove(&io->cleanup);
    linear_io_cleanup(io, KEEL_CLEANUP_CANCEL);
}

keel_io_err_t keel_io_await_inflight(keel_inflight_io_t* io, keel_io_result_t* out_res, keel_iobuf_t** out_iobuf) {
    if (!io || !out_res || !out_iobuf) return KEEL_IO_OTHER;
    keel_cleanup_node_t* node = keel_cleanup_top();
    while (node && node != &io->cleanup) node = node->prev;
    if (!node || !node->armed) return KEEL_IO_PERMISSION_DENIED;
    *out_iobuf = NULL;
    keel_wait_status_t status = keel_completion_wait(&io->done, keel_task_io_cancel(), 0);
    if (status != KEEL_WAIT_OK) {
        keel_io_cancel_inflight(io);
        if (status == KEEL_WAIT_CANCELED) return KEEL_IO_CANCELED;
        if (status == KEEL_WAIT_TIMED_OUT) return KEEL_IO_WOULD_BLOCK;
        return KEEL_IO_OTHER;
    }

    keel_cleanup_remove(&io->cleanup);
    keel_io_loop_t* loop = io->loop;
    keel_os_mutex_lock(&loop->gate);
    if (!io->completed || !iobuf_move(io->buf, KEEL_IOBUF_IN_FLIGHT_KERNEL, KEEL_IOBUF_OWNED_USER)) {
        keel_rt_fatal_trap("file I/O completion ownership mismatch");
    }
    loop->live[linear_io_slot(io->id)] = NULL;
    *out_res = io->result;
    *out_iobuf = io->buf;
    keel_os_mutex_unlock(&loop->gate);
    free(io);
    return KEEL_IO_OK;
}

size_t keel_io_orphan_count(keel_io_loop_t* loop) {
    if (!loop) return 0;
    keel_os_mutex_lock(&loop->gate);
    size_t count = loop->orphans.count;
    keel_os_mutex_unlock(&loop->gate);
    return count;
}

bool keel_io_sim_post_cqe(keel_io_loop_t* loop, uint64_t id, keel_io_result_t result) {
    if (!loop || loop->backend != KEEL_IO_BACKEND_SIMULATED) return false;
    keel_os_mutex_lock(&loop->gate);
    keel_inflight_io_t* io = linear_io_find(loop, linear_io_slot(id));
    bool posted = io && io->id == id && !io->completed && !io->queued && result.transferred <= io->buf->size;
    if (posted) {
        io->queued = true;
        io->result = result;
    }
    keel_os_mutex_unlock(&loop->gate);
    return posted;
}

size_t keel_io_reap_orphans(keel_io_loop_t* loop) {
    if (!loop) return 0;
    keel_os_mutex_lock(&loop->gate);
    if (loop->backend == KEEL_IO_BACKEND_SIMULATED) {
        for (size_t i = 0; i < LINEAR_IO_CAPACITY; ++i) {
            keel_inflight_io_t* io = linear_io_find(loop, i);
            if (io && io->queued) {
                io->queued = false;
                linear_io_complete(loop, io->id, io->result);
            }
        }
    }
    size_t count = loop->orphans.reaped;
    loop->orphans.reaped = 0;
    keel_os_mutex_unlock(&loop->gate);
    return count;
}
