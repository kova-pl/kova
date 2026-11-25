#if defined(_WIN32)
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <io.h>
#endif

#include <stdlib.h>
#include <string.h>
#include <time.h>

#include "keel/runtime/rt_io.h"
#if defined(__linux__)
#include <sys/epoll.h>
#include <unistd.h>
#elif defined(__APPLE__) || defined(__FreeBSD__)
#include <fcntl.h>
#include <sys/event.h>
#include <unistd.h>
#elif defined(_WIN32)
/* Windows headers included at top of file */
#else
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

int64_t keel_ffi_offload_blocking(keel_blocking_fn_t fn, void* arg) {
    return fn ? fn(arg) : 0;
}

#if !defined(_WIN32)
#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/socket.h>
#else
static void keel_wsa_ensure_init(void) {
    static bool wsa_inited = false;
    if (!wsa_inited) {
        WSADATA wsa;
        if (WSAStartup(MAKEWORD(2, 2), &wsa) == 0) wsa_inited = true;
    }
}
#endif

/* Thin OS TCP socket primitives for pure-Keel std.net */
int64_t keel_tcp_listen_loopback(int64_t port_out_hint) {
    (void)port_out_hint;
#if defined(_WIN32)
    keel_wsa_ensure_init();
    SOCKET fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd == INVALID_SOCKET) return -1;
    int opt = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, (const char*)&opt, sizeof(opt));
#else
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return -1;
    int opt = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt));
#endif
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = htons(0);  // ephemeral free port
    if (bind(fd, (struct sockaddr*)&addr, sizeof(addr)) != 0 || listen(fd, 8) != 0) {
#if defined(_WIN32)
        closesocket(fd);
#else
        close(fd);
#endif
        return -1;
    }
    return (int64_t)fd;
}

int64_t keel_tcp_local_port(int64_t fd) {
    struct sockaddr_in addr;
    socklen_t len = sizeof(addr);
#if defined(_WIN32)
    if (getsockname((SOCKET)fd, (struct sockaddr*)&addr, &len) != 0) return -1;
#else
    if (getsockname((int)fd, (struct sockaddr*)&addr, &len) != 0) return -1;
#endif
    return (int64_t)ntohs(addr.sin_port);
}

int64_t keel_tcp_connect_loopback(int64_t port) {
#if defined(_WIN32)
    keel_wsa_ensure_init();
    SOCKET fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd == INVALID_SOCKET) return -1;
#else
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return -1;
#endif
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = htons((uint16_t)port);
    if (connect(fd, (struct sockaddr*)&addr, sizeof(addr)) != 0) {
#if defined(_WIN32)
        closesocket(fd);
#else
        close(fd);
#endif
        return -1;
    }
    return (int64_t)fd;
}

int64_t keel_tcp_accept(int64_t listen_fd) {
#if defined(_WIN32)
    SOCKET cfd = accept((SOCKET)listen_fd, NULL, NULL);
    return cfd == INVALID_SOCKET ? -1 : (int64_t)cfd;
#else
    int cfd = accept((int)listen_fd, NULL, NULL);
    return (int64_t)cfd;
#endif
}

int64_t keel_tcp_send_str(int64_t fd, const char* s) {
    if (fd < 0 || !s) return -1;
    size_t len = strlen(s);
#if defined(_WIN32)
    int n = send((SOCKET)fd, s, (int)len, 0);
    return (int64_t)n;
#else
    ssize_t n = send((int)fd, s, len, 0);
    return (int64_t)n;
#endif
}

const char* keel_tcp_recv_str(int64_t fd, int64_t max_bytes) {
    if (fd < 0 || max_bytes <= 0) return "";
    if (max_bytes > 4096) max_bytes = 4096;
    char* buf = (char*)malloc((size_t)max_bytes + 1);
    if (!buf) return "";
#if defined(_WIN32)
    int n = recv((SOCKET)fd, buf, (int)max_bytes, 0);
#else
    ssize_t n = recv((int)fd, buf, (size_t)max_bytes, 0);
#endif
    if (n <= 0) { buf[0] = '\0'; return buf; }
    buf[n] = '\0';
    return buf;
}

void keel_tcp_close(int64_t fd) {
    if (fd < 0) return;
#if defined(_WIN32)
    closesocket((SOCKET)fd);
#else
    close((int)fd);
#endif
}
