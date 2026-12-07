#include "keel/runtime/rt_http_tls.h"

#include "keel/runtime/rt_audit_internal.h"
#include "keel/runtime/rt_collections.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_io.h"
#include "keel/runtime/rt_mem.h"
#include "keel/runtime/rt_tls_dyn.h"

#include <limits.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
#include <winsock2.h>
#include <ws2tcpip.h>
#else
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sys/socket.h>
#include <sys/uio.h>
#include <unistd.h>
#endif

#define HTTP_HEAD_LIMIT 32768
#define HTTP_BODY_LIMIT 1048576
#define HTTP_BUFFER_SIZE 16384
#define HTTP_WIRE_LIMIT (HTTP_HEAD_LIMIT + HTTP_BODY_LIMIT)
#define HTTP_CLOSE_NS 100000000
#define HTTP_EXCHANGE_NS UINT64_C(15000000000)
#define HTTP_RATE_GRACE_NS UINT64_C(200000000)
#define HTTP_MIN_READ_BYTES_PER_SEC UINT64_C(4096)
#define HTTP_TLS_RECORD_SIZE 16384
#define HTTP_HEAD_INLINE 256
#define HTTP_BUF_CACHE_PER_THREAD 4
#define HTTP_BUF_GLOBAL_CAP 64

#if defined(__linux__) && defined(MSG_NOSIGNAL)
#define KEEL_SEND_FLAGS MSG_NOSIGNAL
#else
#define KEEL_SEND_FLAGS 0
#endif

typedef struct http_shutdown http_shutdown_t;

typedef struct http_peer {
    http_shutdown_t* owner;
    struct http_peer* next;
    struct http_peer** link;
    int64_t fd;
    bool reading;
    bool active;
} http_peer_t;

struct http_shutdown {
    keel_os_mutex_t mutex;
    keel_cancel_source_t stop_waiters;
    keel_completion_t drained;
    http_peer_t* peers;
    size_t references;
    int64_t active;
    int64_t deadline_ns;
    bool stopping;
};

typedef struct {
    int64_t fd;
    int64_t tls;
    int64_t tcp_writer;
    http_peer_t* peer;
    int64_t flags;
    uint64_t header_ns;
    uint64_t idle_ns;
    int32_t error;
    bool received;
    bool pooled;
    size_t start;
    size_t end;
    size_t capacity;
    char* data;
    /* Response heads normally fit inline. Oversized heads spill to head_data,
     * which is released once the response has been written. */
    char head_inline[HTTP_HEAD_INLINE];
    char* head_data;
    size_t head_capacity;
    size_t allocation_size;
    char host[];
} http_wire_t;

/* HTTP reads borrow 16 KiB buffers only while a frame is in flight. Idle
 * keep-alive sockets therefore retain no read storage at all. */
typedef struct {
    char* buffers[HTTP_BUF_CACHE_PER_THREAD];
    unsigned count;
} http_buf_cache_t;

static _Atomic size_t http_buf_checked_out;
static _Atomic size_t http_buf_thread_cached;
static _Atomic uint64_t http_buf_total_allocated;
static _Atomic uint64_t http_buf_total_reused;
static char* http_buf_global[HTTP_BUF_GLOBAL_CAP];
static size_t http_buf_global_count;

static void http_buf_cache_exit(void* value);

#if defined(_WIN32)
static keel_os_mutex_t http_buf_gate;
static INIT_ONCE http_buf_once = INIT_ONCE_STATIC_INIT;
static DWORD http_buf_key;

static BOOL CALLBACK http_buf_init(PINIT_ONCE once, PVOID arg, PVOID* context) {
    (void)once;
    (void)arg;
    (void)context;
    if (!keel_os_mutex_init(&http_buf_gate)) return FALSE;
    http_buf_key = FlsAlloc((PFLS_CALLBACK_FUNCTION)http_buf_cache_exit);
    return http_buf_key != FLS_OUT_OF_INDEXES;
}
static bool http_buf_ready(void) {
    return InitOnceExecuteOnce(&http_buf_once, http_buf_init, NULL, NULL) != 0;
}
static http_buf_cache_t* http_buf_cache_get(void) {
    return http_buf_ready() ? (http_buf_cache_t*)FlsGetValue(http_buf_key) : NULL;
}
static bool http_buf_cache_set(http_buf_cache_t* cache) {
    return FlsSetValue(http_buf_key, cache) != 0;
}
#else
static keel_os_mutex_t http_buf_gate = PTHREAD_MUTEX_INITIALIZER;
static pthread_once_t http_buf_once = PTHREAD_ONCE_INIT;
static pthread_key_t http_buf_key;
static bool http_buf_key_ready;

static void http_buf_init_once(void) {
    http_buf_key_ready = pthread_key_create(&http_buf_key, http_buf_cache_exit) == 0;
}
static bool http_buf_ready(void) {
    return pthread_once(&http_buf_once, http_buf_init_once) == 0 && http_buf_key_ready;
}
static http_buf_cache_t* http_buf_cache_get(void) {
    return http_buf_ready() ? (http_buf_cache_t*)pthread_getspecific(http_buf_key) : NULL;
}
static bool http_buf_cache_set(http_buf_cache_t* cache) {
    return pthread_setspecific(http_buf_key, cache) == 0;
}
#endif

static http_buf_cache_t* http_buf_cache(void) {
    http_buf_cache_t* cache = http_buf_cache_get();
    if (cache || !http_buf_ready()) return cache;
    cache = calloc(1, sizeof(*cache));
    if (!cache) return NULL;
    if (!http_buf_cache_set(cache)) {
        free(cache);
        return NULL;
    }
    return cache;
}

static void http_buf_cache_exit(void* value) {
    http_buf_cache_t* cache = value;
    if (!cache) return;
    for (unsigned i = 0; i < cache->count; ++i) {
        char* buffer = cache->buffers[i];
        atomic_fetch_sub_explicit(&http_buf_thread_cached, 1, memory_order_relaxed);
        keel_os_mutex_lock(&http_buf_gate);
        bool keep = http_buf_global_count < HTTP_BUF_GLOBAL_CAP;
        if (keep) http_buf_global[http_buf_global_count++] = buffer;
        keel_os_mutex_unlock(&http_buf_gate);
        if (!keep) {
            free(buffer);
            atomic_fetch_sub_explicit(&http_buf_total_allocated, 1, memory_order_relaxed);
        }
    }
    free(cache);
}

static char* http_buf_pool_acquire(void) {
    http_buf_cache_t* cache = http_buf_cache();
    if (cache && cache->count) {
        char* buffer = cache->buffers[--cache->count];
        atomic_fetch_sub_explicit(&http_buf_thread_cached, 1, memory_order_relaxed);
        atomic_fetch_add_explicit(&http_buf_checked_out, 1, memory_order_relaxed);
        atomic_fetch_add_explicit(&http_buf_total_reused, 1, memory_order_relaxed);
        return buffer;
    }
    keel_os_mutex_lock(&http_buf_gate);
    if (http_buf_global_count) {
        char* buffer = http_buf_global[--http_buf_global_count];
        keel_os_mutex_unlock(&http_buf_gate);
        atomic_fetch_add_explicit(&http_buf_checked_out, 1, memory_order_relaxed);
        atomic_fetch_add_explicit(&http_buf_total_reused, 1, memory_order_relaxed);
        return buffer;
    }
    keel_os_mutex_unlock(&http_buf_gate);
    if (!keel_rt_audit_allow_alloc()) return NULL;
    char* buffer = malloc(HTTP_BUFFER_SIZE);
    if (!buffer) return NULL;
    atomic_fetch_add_explicit(&http_buf_checked_out, 1, memory_order_relaxed);
    atomic_fetch_add_explicit(&http_buf_total_allocated, 1, memory_order_relaxed);
    return buffer;
}

static void http_buf_pool_release(char* buffer) {
    if (!buffer) return;
    atomic_fetch_sub_explicit(&http_buf_checked_out, 1, memory_order_relaxed);
    http_buf_cache_t* cache = http_buf_cache();
    if (cache && cache->count < HTTP_BUF_CACHE_PER_THREAD) {
        cache->buffers[cache->count++] = buffer;
        atomic_fetch_add_explicit(&http_buf_thread_cached, 1, memory_order_relaxed);
        return;
    }
    keel_os_mutex_lock(&http_buf_gate);
    bool keep = http_buf_global_count < HTTP_BUF_GLOBAL_CAP;
    if (keep) http_buf_global[http_buf_global_count++] = buffer;
    keel_os_mutex_unlock(&http_buf_gate);
    if (!keep) {
        free(buffer);
        atomic_fetch_sub_explicit(&http_buf_total_allocated, 1, memory_order_relaxed);
    }
}

keel_http_buf_pool_stats_t keel_http_buf_pool_stats(void) {
    (void)http_buf_ready();
    keel_http_buf_pool_stats_t stats = {
        atomic_load_explicit(&http_buf_checked_out, memory_order_relaxed),
        atomic_load_explicit(&http_buf_thread_cached, memory_order_relaxed),
        0,
        atomic_load_explicit(&http_buf_total_allocated, memory_order_relaxed),
        atomic_load_explicit(&http_buf_total_reused, memory_order_relaxed),
    };
    keel_os_mutex_lock(&http_buf_gate);
    stats.global_cached = http_buf_global_count;
    keel_os_mutex_unlock(&http_buf_gate);
    return stats;
}

static uint64_t deadline_from(uint64_t now, uint64_t ns) {
    if (!ns) return 0;
    return ns > UINT64_MAX - now ? UINT64_MAX : now + ns;
}

static uint64_t deadline_after(uint64_t ns) {
    return ns ? deadline_from(keel_monotonic_now_ns(), ns) : 0;
}

static uint64_t earlier_deadline(uint64_t first, uint64_t second) {
    return !first || (second && second < first) ? second : first;
}

static void interrupt_socket(int64_t fd, bool both) {
#ifdef _WIN32
    shutdown((SOCKET)fd, both ? SD_BOTH : SD_RECEIVE);
#else
    shutdown((int)fd, both ? SHUT_RDWR : SHUT_RD);
#endif
}

static http_shutdown_t* shutdown_handle(int64_t handle) {
    return (http_shutdown_t*)(intptr_t)handle;
}

static void shutdown_free(http_shutdown_t* shutdown) {
    keel_os_mutex_destroy(&shutdown->mutex);
    free(shutdown);
}

int64_t keel_http_shutdown_open(void) {
    http_shutdown_t* shutdown = calloc(1, sizeof(*shutdown));
    if (!shutdown) return 0;
    if (!keel_os_mutex_init(&shutdown->mutex)) {
        free(shutdown);
        return 0;
    }
    shutdown->references = 1;
    keel_cancel_source_init(&shutdown->stop_waiters);
    keel_completion_init(&shutdown->drained);
    return (int64_t)(intptr_t)shutdown;
}

void keel_http_shutdown_signal(int64_t handle, int64_t deadline_ns) {
    http_shutdown_t* shutdown = shutdown_handle(handle);
    if (!shutdown) return;
    keel_os_mutex_lock(&shutdown->mutex);
    if (shutdown->stopping) {
        keel_os_mutex_unlock(&shutdown->mutex);
        return;
    }
    shutdown->stopping = true;
    shutdown->deadline_ns = deadline_ns;
    for (http_peer_t* peer = shutdown->peers; peer; peer = peer->next) {
        if (peer->fd >= 0 && peer->reading && !peer->active) interrupt_socket(peer->fd, false);
    }
    if (!shutdown->peers) keel_completion_complete(&shutdown->drained);
    keel_os_mutex_unlock(&shutdown->mutex);
    keel_cancel_source_cancel(&shutdown->stop_waiters);
}

int64_t keel_http_shutdown_active(int64_t handle) {
    http_shutdown_t* shutdown = shutdown_handle(handle);
    if (!shutdown) return 0;
    keel_os_mutex_lock(&shutdown->mutex);
    int64_t active = shutdown->active;
    keel_os_mutex_unlock(&shutdown->mutex);
    return active;
}

int32_t keel_http_shutdown_wait(int64_t handle) {
    http_shutdown_t* shutdown = shutdown_handle(handle);
    if (!shutdown) return KEEL_HTTP_IO_FAILED;
    keel_os_mutex_lock(&shutdown->mutex);
    bool stopping = shutdown->stopping;
    int64_t deadline = shutdown->deadline_ns;
    keel_os_mutex_unlock(&shutdown->mutex);
    if (!stopping) return KEEL_HTTP_IO_FAILED;
    int32_t status = keel_completion_wait(&shutdown->drained, keel_cancel_current(), deadline);
    if (status == KEEL_WAIT_OK) return 0;

    keel_os_mutex_lock(&shutdown->mutex);
    for (http_peer_t* peer = shutdown->peers; peer; peer = peer->next) {
        if (peer->fd >= 0) interrupt_socket(peer->fd, true);
    }
    keel_os_mutex_unlock(&shutdown->mutex);
    return status == KEEL_SYNC_WAIT_TIMED_OUT ? KEEL_HTTP_TIMED_OUT : KEEL_HTTP_IO_FAILED;
}

void keel_http_shutdown_close(int64_t handle) {
    http_shutdown_t* shutdown = shutdown_handle(handle);
    if (!shutdown) return;
    keel_http_shutdown_signal(handle, (int64_t)keel_monotonic_now_ns());
    keel_os_mutex_lock(&shutdown->mutex);
    bool last = --shutdown->references == 0;
    keel_os_mutex_unlock(&shutdown->mutex);
    if (last) shutdown_free(shutdown);
}

static void forward_cancel(void* context) {
    keel_cancel_source_cancel(context);
}

static keel_io_err_t wait_until_stopped(http_shutdown_t* server, int64_t fd, uint64_t deadline) {
    keel_cancel_state_t* stop = keel_cancel_source_token(&server->stop_waiters);
    keel_cancel_state_t* current = keel_cancel_current();
    if (!current) return keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)fd, KEEL_REACTOR_READ, stop, deadline);

    keel_cancel_source_t either;
    keel_cancel_source_init(&either);
    keel_cancel_subscription_t* stop_watch = keel_cancel_subscribe(stop, forward_cancel, &either);
    keel_cancel_subscription_t* task_watch = keel_cancel_subscribe(current, forward_cancel, &either);
    if (current->deadline_ns > 0) deadline = earlier_deadline(deadline, (uint64_t)current->deadline_ns);
    keel_io_err_t result = keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)fd, KEEL_REACTOR_READ,
                                                keel_cancel_source_token(&either), deadline);
    keel_cancel_unsubscribe(task_watch);
    keel_cancel_unsubscribe(stop_watch);
    return result;
}

/* The listener is nonblocking. This critical section contains no reactor
 * wait, so a ready/stop race cannot accept after the stop transition. */
static int64_t accept_ready(int64_t listener) {
#ifdef _WIN32
    SOCKET fd = accept((SOCKET)listener, NULL, NULL);
    if (fd == INVALID_SOCKET) {
        int error = WSAGetLastError();
        return error == WSAEWOULDBLOCK || error == WSAEINTR || error == WSAECONNRESET ? -1 : KEEL_HTTP_IO_FAILED;
    }
    u_long nonblocking = 1;
    bool configured = ioctlsocket(fd, FIONBIO, &nonblocking) == 0;
#else
    int fd = accept((int)listener, NULL, NULL);
    if (fd < 0) return errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR ||
                       errno == ECONNABORTED ? -1 : KEEL_HTTP_IO_FAILED;
    int flags = fcntl(fd, F_GETFL);
    bool configured = flags >= 0 && fcntl(fd, F_SETFL, flags | O_NONBLOCK) == 0;
#endif
    int enabled = 1;
    if (configured) configured = setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, (const char*)&enabled, sizeof(enabled)) == 0;
#ifdef SO_NOSIGPIPE
    if (configured) configured = setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, (const char*)&enabled, sizeof(enabled)) == 0;
#endif
    if (configured) return (int64_t)fd;
    /* This descriptor has not been published or registered with the reactor. */
#ifdef _WIN32
    closesocket(fd);
#else
    close(fd);
#endif
    return KEEL_HTTP_IO_FAILED;
}

int64_t keel_http_shutdown_accept(int64_t handle, int64_t listener) {
    http_shutdown_t* shutdown = shutdown_handle(handle);
    if (!shutdown || listener < 0) return KEEL_HTTP_IO_FAILED;
    http_peer_t* peer = malloc(sizeof(*peer));
    if (!peer) return KEEL_HTTP_IO_FAILED;
    for (;;) {
        keel_io_err_t ready = wait_until_stopped(shutdown, listener, 0);
        keel_os_mutex_lock(&shutdown->mutex);
        int64_t fd = KEEL_HTTP_IO_FAILED;
        if (!shutdown->stopping && ready == KEEL_IO_OK) fd = accept_ready(listener);
        bool stopping = shutdown->stopping;
        if (fd >= 0) {
            *peer = (http_peer_t){.owner = shutdown, .fd = fd, .reading = true,
                                  .next = shutdown->peers, .link = &shutdown->peers};
            if (peer->next) peer->next->link = &peer->next;
            shutdown->peers = peer;
            ++shutdown->references;
        }
        keel_os_mutex_unlock(&shutdown->mutex);
        if (fd >= 0) return (int64_t)(intptr_t)peer;
        if (fd == -1) continue;
        free(peer);
        return stopping ? 0 : fd;
    }
}

static http_peer_t* peer_handle(int64_t handle) {
    return (http_peer_t*)(intptr_t)handle;
}

int64_t keel_http_peer_fd(int64_t handle) {
    http_peer_t* peer = peer_handle(handle);
    return peer ? peer->fd : -1;
}

/* Retire the descriptor before its owner calls a runtime close that can
 * relinquish it to the OS, so shutdown never hits a reused descriptor. */
static uint64_t retire_peer(http_peer_t* peer) {
    http_shutdown_t* shutdown = peer->owner;
    keel_os_mutex_lock(&shutdown->mutex);
    peer->fd = -1;
    uint64_t deadline = shutdown->stopping && shutdown->deadline_ns > 0 ? (uint64_t)shutdown->deadline_ns : 0;
    keel_os_mutex_unlock(&shutdown->mutex);
    return deadline;
}

static void release_peer(http_peer_t* peer) {
    http_shutdown_t* shutdown = peer->owner;
    keel_os_mutex_lock(&shutdown->mutex);
    if (peer->active) --shutdown->active;
    *peer->link = peer->next;
    if (peer->next) peer->next->link = peer->link;
    if (shutdown->stopping && !shutdown->peers) keel_completion_complete(&shutdown->drained);
    bool last = --shutdown->references == 0;
    keel_os_mutex_unlock(&shutdown->mutex);
    free(peer);
    if (last) shutdown_free(shutdown);
}

void keel_http_peer_close(int64_t handle) {
    http_peer_t* peer = peer_handle(handle);
    if (!peer) return;
    int64_t fd = peer->fd;
    retire_peer(peer);
    keel_tcp_close(fd);
    release_peer(peer);
}

static http_wire_t* wire_handle(int64_t handle) {
    return (http_wire_t*)(intptr_t)handle;
}

static int64_t wire_open(int64_t fd, int64_t tls, const char* host, http_peer_t* peer) {
    size_t host_size = host ? strlen(host) : 0;
    int64_t error = KEEL_HTTP_TOO_LARGE;
    if (host_size > HTTP_HEAD_LIMIT - sizeof("Host: []:")) goto failed;
    const size_t host_capacity = host ? host_size + sizeof("Host: []:") : sizeof("Host: 127.0.0.1:");
    const size_t allocation_size = sizeof(http_wire_t) + host_capacity;
    http_wire_t* wire = keel_rt_audit_malloc(allocation_size);
    if (!wire) {
        error = KEEL_HTTP_OUT_OF_MEMORY;
        goto failed;
    }
    /* The wire keeps its own frame buffer and reads/writes the fd directly;
     * allocating the legacy HTTP writer here wasted ~48 KiB per connection. */
    wire->tcp_writer = 0;
    wire->fd = fd;
    wire->tls = tls;
    wire->peer = peer;
    if (peer) {
        keel_os_mutex_lock(&peer->owner->mutex);
        peer->reading = false;
        keel_os_mutex_unlock(&peer->owner->mutex);
    }
    wire->flags = 1;
    wire->header_ns = wire->idle_ns = 0;
    wire->error = 0;
    wire->received = false;
    wire->start = wire->end = 0;
    wire->capacity = 0;
    wire->data = NULL;
    wire->pooled = false;
    wire->head_data = NULL;
    wire->head_capacity = 0;
    wire->allocation_size = allocation_size;
    if (host) {
        snprintf(wire->host, host_capacity,
                 strchr(host, ':') ? "Host: [%s]:" : "Host: %s:", host);
    } else {
        memcpy(wire->host, "Host: 127.0.0.1:", sizeof("Host: 127.0.0.1:"));
    }
    keel_rt_audit_change_handles(1);
    return (int64_t)(intptr_t)wire;

failed:
    if (peer) retire_peer(peer);
    if (tls) keel_tls_close(tls, deadline_after(HTTP_CLOSE_NS));
    else keel_tcp_close(fd);
    if (peer) release_peer(peer);
    return error;
}

int64_t keel_http_wire_open(int64_t fd, int64_t tls, const char* host) {
    int64_t result = keel_http_wire_try_open(fd, tls, host);
    return result < 0 ? 0 : result;
}

int64_t keel_http_wire_try_open(int64_t fd, int64_t tls, const char* host) {
    return wire_open(fd, tls, host, NULL);
}

int64_t keel_http_wire_open_peer(int64_t handle, int64_t tls) {
    http_peer_t* peer = peer_handle(handle);
    int64_t result = peer ? wire_open(peer->fd, tls, NULL, peer) : 0;
    return result < 0 ? 0 : result;
}

static void wire_release_data(http_wire_t* wire) {
    if (wire->data) {
        if (wire->pooled) {
            keel_rt_audit_resize(wire->capacity, 0);
            http_buf_pool_release(wire->data);
        } else {
            keel_rt_audit_free(wire->data, wire->capacity);
        }
    }
    wire->data = NULL;
    wire->capacity = 0;
    wire->start = wire->end = 0;
    wire->pooled = false;
}

void keel_http_wire_disconnect(int64_t handle) {
    http_wire_t* wire = wire_handle(handle);
    if (!wire) return;
    if (wire->fd < 0) {
        wire_release_data(wire);
        return;
    }
    uint64_t deadline = deadline_after(HTTP_CLOSE_NS);
    if (wire->peer) deadline = earlier_deadline(deadline, retire_peer(wire->peer));
    if (wire->tls) keel_tls_close(wire->tls, deadline);
    else if (wire->tcp_writer) keel_http_conn_disconnect(wire->tcp_writer);
    else keel_tcp_close(wire->fd);
    wire->fd = -1;
    wire->error = 0;
    wire_release_data(wire);
    if (wire->peer) {
        release_peer(wire->peer);
        wire->peer = NULL;
    }
}

void keel_http_wire_destroy(int64_t handle) {
    http_wire_t* wire = wire_handle(handle);
    if (!wire) return;
    keel_http_wire_disconnect(handle);
    keel_http_conn_destroy(wire->tcp_writer);
    wire_release_data(wire);
    keel_rt_audit_free(wire->head_data, wire->head_capacity);
    keel_rt_audit_free(wire, wire->allocation_size);
    keel_rt_audit_change_handles(-1);
}

int64_t keel_http_wire_tcp_writer(int64_t handle) {
    http_wire_t* wire = wire_handle(handle);
    return wire ? wire->tcp_writer : 0;
}

const char* keel_http_wire_host(int64_t handle) {
    http_wire_t* wire = wire_handle(handle);
    return wire ? wire->host : "";
}

int64_t keel_http_wire_flags(int64_t handle) {
    http_wire_t* wire = wire_handle(handle);
    return wire && wire->fd >= 0 ? wire->flags : -1;
}

void keel_http_wire_set_flags(int64_t handle, int64_t flags) {
    http_wire_t* wire = wire_handle(handle);
    wire->flags = flags;
    if (wire->tcp_writer) keel_http_conn_set_request_flags(wire->tcp_writer, flags);
}

int32_t keel_http_wire_error(int64_t handle) {
    http_wire_t* wire = wire_handle(handle);
    return wire ? wire->error : KEEL_HTTP_IO_FAILED;
}

int32_t keel_http_wire_opened(int64_t handle) {
    http_wire_t* wire = wire_handle(handle);
    return wire && wire->fd >= 0;
}

size_t keel_http_wire_struct_size(void) {
    return sizeof(http_wire_t);
}

int64_t keel_http_wire_buffer_capacity(int64_t handle) {
    http_wire_t* wire = wire_handle(handle);
    return wire ? (int64_t)wire->capacity : 0;
}

int32_t keel_http_wire_empty(const char* frame) {
    return !frame || !*frame;
}

void keel_http_wire_timeouts(int64_t handle, uint64_t header_ns, uint64_t idle_ns) {
    http_wire_t* wire = wire_handle(handle);
    if (!wire) return;
    wire->header_ns = header_ns;
    wire->idle_ns = idle_ns;
}

int32_t keel_http_wire_claim(int64_t handle) {
    http_wire_t* wire = wire_handle(handle);
    http_peer_t* peer = wire->peer;
    if (!peer) return 1;
    http_shutdown_t* shutdown = peer->owner;
    keel_os_mutex_lock(&shutdown->mutex);
    peer->reading = false;
    bool admitted = !shutdown->stopping && !peer->active;
    if (admitted) {
        peer->active = true;
        ++shutdown->active;
    }
    keel_os_mutex_unlock(&shutdown->mutex);
    return admitted;
}

int32_t keel_http_wire_can_keep_alive(int64_t handle) {
    http_wire_t* wire = wire_handle(handle);
    http_peer_t* peer = wire->peer;
    if (!peer) return 1;
    http_shutdown_t* shutdown = peer->owner;
    keel_os_mutex_lock(&shutdown->mutex);
    bool keep = !shutdown->stopping;
    keel_os_mutex_unlock(&shutdown->mutex);
    return keep;
}

int32_t keel_http_wire_complete(int64_t handle) {
    http_wire_t* wire = wire_handle(handle);
    http_peer_t* peer = wire->peer;
    if (!peer) return 1;
    http_shutdown_t* shutdown = peer->owner;
    keel_os_mutex_lock(&shutdown->mutex);
    bool keep = !shutdown->stopping;
    /* A draining request remains active until the owner releases the socket. */
    if (keep && peer->active) {
        peer->active = false;
        --shutdown->active;
    }
    keel_os_mutex_unlock(&shutdown->mutex);
    return keep;
}

/* Before entering an OpenSSL read, wait for the first bytes outside TLS.
 * Stopping here leaves the TLS stream usable for close_notify. Stop races
 * with the transition into transport I/O under the admission lock. */
static int32_t prepare_managed_read(http_wire_t* wire, uint64_t deadline) {
    http_peer_t* peer = wire->peer;
    http_shutdown_t* shutdown = peer->owner;
    bool buffered = wire->start < wire->end;
    keel_io_err_t ready = KEEL_IO_OK;
    if (!buffered) {
        /* wait_readable already parked on this socket and marked it reading,
         * so the receiver can enter the transport without a second wait. */
        keel_os_mutex_lock(&shutdown->mutex);
        bool gated = peer->reading;
        keel_os_mutex_unlock(&shutdown->mutex);
        if (!gated) ready = wait_until_stopped(shutdown, wire->fd, deadline);
    }
    keel_os_mutex_lock(&shutdown->mutex);
    int32_t status = KEEL_HTTP_IO_FAILED;
    if (shutdown->stopping) status = KEEL_HTTP_EOF;
    else if (ready == KEEL_IO_WOULD_BLOCK) status = KEEL_HTTP_TIMED_OUT;
    else if (ready == KEEL_IO_OK && !peer->active) {
        peer->reading = true;
        status = 1;
    }
    keel_os_mutex_unlock(&shutdown->mutex);
    return status;
}

int32_t keel_http_wire_wait_readable(int64_t handle) {
    http_wire_t* wire = wire_handle(handle);
    if (!wire || wire->fd < 0) return 0;
    if (wire->error) return wire->error;
    if (wire->start < wire->end) return 1;
    uint64_t deadline = wire->received ? 0 : deadline_after(wire->header_ns);
    uint64_t first_wait = earlier_deadline(deadline, deadline_after(wire->idle_ns));
    if (wire->peer) {
        int32_t status = prepare_managed_read(wire, first_wait);
        if (status < 0) wire->error = status;
        return status;
    }
    keel_io_err_t ready = keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)wire->fd,
                                               KEEL_REACTOR_READ, keel_cancel_current(), first_wait);
    if (ready == KEEL_IO_OK) return 1;
    wire->error = ready == KEEL_IO_WOULD_BLOCK ? KEEL_HTTP_TIMED_OUT : KEEL_HTTP_IO_FAILED;
    return wire->error;
}

static bool token_byte(unsigned char c) {
    return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
           (c >= '0' && c <= '9') || (c && strchr("!#$%&'*+-.^`|~", c));
}

static bool field_value(const char* p, const char* end) {
    for (; p < end; ++p) {
        unsigned char c = (unsigned char)*p;
        if ((c < 32 && c != '\t') || c == 127) return false;
    }
    return true;
}

static bool field_is(const char* name, size_t size, const char* lower) {
    for (size_t i = 0; i < size; ++i) {
        if (!lower[i]) return false;
        unsigned char c = (unsigned char)name[i];
        if (c >= 'A' && c <= 'Z') c += 'a' - 'A';
        if (c != (unsigned char)lower[i]) return false;
    }
    return lower[size] == '\0';
}

static bool ows(char c) { return c == ' ' || c == '\t'; }

static const char* field_colon(const char* line, const char* end) {
    /* strspn stops at the colon or the CR terminating this counted line. */
    size_t name = strspn(line, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
                              "0123456789!#$%&'*+-.^`|~");
    if (!name || name >= (size_t)(end - line) || line[name] != ':') return NULL;
    const char* colon = line + name;
    return field_value(colon + 1, end) ? colon : NULL;
}

static bool end_to_end_trailer(const char* line, size_t n) {
    return !field_is(line, n, "content-length") && !field_is(line, n, "transfer-encoding") &&
           !field_is(line, n, "host") && !field_is(line, n, "connection") &&
           !field_is(line, n, "trailer") && !field_is(line, n, "upgrade");
}

static int hex_value(unsigned char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

static const char* quoted_extension(const char* p, const char* end) {
    for (++p; p < end; ++p) {
        unsigned char c = (unsigned char)*p;
        if (c == '"') return p + 1;
        if (c == '\\') {
            if (++p == end) break;
            c = (unsigned char)*p;
        }
        if ((c < 32 && c != '\t') || c == 127) break;
    }
    return NULL;
}

static bool chunk_extensions(const char* p, const char* end) {
    while (p < end) {
        while (p < end && ows(*p)) ++p;
        if (p == end || *p++ != ';') return false;
        while (p < end && ows(*p)) ++p;
        const char* name = p;
        while (p < end && token_byte((unsigned char)*p)) ++p;
        if (p == name) return false;
        const char* equals = p;
        while (equals < end && ows(*equals)) ++equals;
        if (equals == end || *equals != '=') continue;
        p = equals + 1;
        while (p < end && ows(*p)) ++p;
        if (p == end) return false;
        if (*p == '"') {
            p = quoted_extension(p, end);
            if (!p) return false;
        } else {
            const char* value = p;
            while (p < end && token_byte((unsigned char)*p)) ++p;
            if (p == value) return false;
        }
    }
    return true;
}

/* Cursor offsets survive buffer relocation. A fragmented line is scanned
 * only once, and each complete chunk is validated only once. */
typedef struct {
    size_t pos;
    size_t scan;
    size_t length;
    size_t decoded;
    bool payload;
    bool trailers;
} http_chunk_t;

/* Return 1 for a complete body, 0 for missing bytes, or an HTTP error. */
static int scan_chunks(http_chunk_t* chunk, const char* data, size_t used,
                       size_t limit, size_t body_limit, char* output) {
    while (chunk->pos < used) {
        if (chunk->payload) {
            size_t end = chunk->pos + chunk->length;
            if (used < end + 2) return 0;
            if (data[end] != '\r' || data[end + 1] != '\n' ||
                memchr(data + chunk->pos, '\0', chunk->length)) return KEEL_HTTP_MALFORMED;
            if (output) memcpy(output + chunk->decoded, data + chunk->pos, chunk->length);
            chunk->decoded += chunk->length;
            chunk->scan = chunk->pos = end + 2;
            chunk->payload = false;
            continue;
        }

        const char* lf = memchr(data + chunk->scan, '\n', used - chunk->scan);
        if (!lf) {
            chunk->scan = used;
            return used - chunk->pos >= HTTP_HEAD_LIMIT ? KEEL_HTTP_TOO_LARGE : 0;
        }
        const char* line = data + chunk->pos;
        if (lf == line || lf[-1] != '\r') return KEEL_HTTP_MALFORMED;
        if ((size_t)(lf - line) >= HTTP_HEAD_LIMIT) return KEEL_HTTP_TOO_LARGE;
        const char* end = lf - 1;
        chunk->scan = chunk->pos = (size_t)(lf - data) + 1;
        if (chunk->trailers) {
            if (line == end) return 1;
            const char* colon = field_colon(line, end);
            if (!colon || !end_to_end_trailer(line, (size_t)(colon - line))) return KEEL_HTTP_MALFORMED;
            continue;
        }

        const char* p = line;
        size_t length = 0;
        int digit;
        while (p < end && (digit = hex_value((unsigned char)*p)) >= 0) {
            length = length * 16 + (unsigned)digit;
            if (length > body_limit - chunk->decoded) return KEEL_HTTP_TOO_LARGE;
            ++p;
        }
        if (p == line || !chunk_extensions(p, end)) return KEEL_HTTP_MALFORMED;
        if (!length) {
            chunk->trailers = true;
        } else {
            if (limit - chunk->pos < 2 || length > limit - chunk->pos - 2) return KEEL_HTTP_TOO_LARGE;
            chunk->payload = true;
            chunk->length = length;
        }
    }
    return 0;
}

int64_t keel_http_chunk_decode(const char* wire, int64_t bytes, char* out, int64_t capacity) {
    if (!wire || bytes < 0 || capacity < 0 || (!out && capacity)) return KEEL_HTTP_MALFORMED;
    if (bytes > HTTP_WIRE_LIMIT) return KEEL_HTTP_TOO_LARGE;
    if (capacity > HTTP_BODY_LIMIT) capacity = HTTP_BODY_LIMIT;
    http_chunk_t chunk = {0};
    int result = scan_chunks(&chunk, wire, (size_t)bytes, HTTP_WIRE_LIMIT, (size_t)capacity, out);
    if (result < 0) return result;
    if (!result) return KEEL_HTTP_INCOMPLETE;
    return chunk.pos == (size_t)bytes ? (int64_t)chunk.decoded : KEEL_HTTP_MALFORMED;
}

typedef struct {
    size_t line;
    size_t scan;
    size_t end;
    size_t length;
    bool has_length;
    bool has_encoding;
    bool chunked;
    int status;
} http_head_t;

static int scan_head(http_head_t* head, const char* data, size_t used, int32_t response) {
    while (head->scan < used) {
        const char* lf = memchr(data + head->scan, '\n', used - head->scan);
        if (!lf) break;
        const char* line = data + head->line;
        if (lf == line || lf[-1] != '\r') return KEEL_HTTP_MALFORMED;
        const char* end = lf - 1;
        if (!head->line) {
            if (!field_value(line, end)) return KEEL_HTTP_MALFORMED;
            size_t size = (size_t)(end - line);
            if (response) {
                if (size < 13 || memcmp(line, "HTTP/1.1 ", 9) || line[12] != ' ' ||
                    line[9] < '1' || line[9] > '5' || line[10] < '0' || line[10] > '9' ||
                    line[11] < '0' || line[11] > '9') return KEEL_HTTP_MALFORMED;
                head->status = (line[9] - '0') * 100 + (line[10] - '0') * 10 + line[11] - '0';
            } else if (size < 9 || memcmp(end - 9, " HTTP/1.1", 9)) {
                return KEEL_HTTP_MALFORMED;
            }
        } else if (line == end) {
            head->end = (size_t)(lf - data) + 1;
            return head->has_encoding && !head->chunked ? KEEL_HTTP_UNSUPPORTED_ENCODING : 1;
        } else {
            const char* colon = field_colon(line, end);
            if (!colon) return KEEL_HTTP_MALFORMED;
            size_t name_size = (size_t)(colon - line);
            if (name_size == 14 && field_is(line, name_size, "content-length")) {
                if (head->has_length || head->has_encoding) return KEEL_HTTP_MALFORMED;
                head->has_length = true;
                const char* p = colon + 1;
                while (p < end && ows(*p)) ++p;
                if (p == end || *p < '0' || *p > '9') return KEEL_HTTP_MALFORMED;
                /* Saturate here so a later TE field always rejects the conflict. */
                while (p < end && *p >= '0' && *p <= '9') {
                    if (head->length <= HTTP_BODY_LIMIT) head->length = head->length * 10 + (unsigned)(*p - '0');
                    ++p;
                }
                while (p < end && ows(*p)) ++p;
                if (p != end) return KEEL_HTTP_MALFORMED;
            } else if (name_size == 17 && field_is(line, name_size, "transfer-encoding")) {
                if (head->has_encoding || head->has_length) return KEEL_HTTP_MALFORMED;
                head->has_encoding = true;
                const char* p = colon + 1;
                while (p < end && ows(*p)) ++p;
                while (p < end && ows(end[-1])) --end;
                head->chunked = field_is(p, (size_t)(end - p), "chunked");
            }
        }
        head->scan = head->line = (size_t)(lf - data) + 1;
    }
    head->scan = used;
    return 0;
}

static int64_t tls_status(int64_t count) {
    if (count >= 0) return count;
    return count == KEEL_TLS_TIMED_OUT ? KEEL_HTTP_TIMED_OUT : KEEL_HTTP_IO_FAILED;
}

/* Only the owner reads. When a deadline is set, retry advisory readiness
 * using nonblocking recv so a spurious wake cannot bypass the deadline. */
static int64_t read_transport(http_wire_t* wire, char* data, size_t size, uint64_t deadline) {
    if (wire->tls) return tls_status(keel_tls_read(wire->tls, data, (int64_t)size, deadline));
    if (!deadline) {
        int64_t n = keel_tcp_recv_bytes(wire->fd, data, (int64_t)size, 0);
        return n >= 0 ? n : KEEL_HTTP_IO_FAILED;
    }
    for (;;) {
        if (keel_monotonic_now_ns() >= deadline) return KEEL_HTTP_TIMED_OUT;
        keel_io_err_t ready = keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)wire->fd,
                                                  KEEL_REACTOR_READ, keel_cancel_current(), deadline);
        if (ready != KEEL_IO_OK) return ready == KEEL_IO_WOULD_BLOCK ? KEEL_HTTP_TIMED_OUT : KEEL_HTTP_IO_FAILED;
#ifdef _WIN32
        int n = recv((SOCKET)wire->fd, data, (int)size, 0);
        if (n >= 0) return n;
        int error = WSAGetLastError();
        if (error != WSAEWOULDBLOCK && error != WSAEINTR) return KEEL_HTTP_IO_FAILED;
#else
        ssize_t n = recv((int)wire->fd, data, size, MSG_DONTWAIT);
        if (n >= 0) return n;
        if (errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR) return KEEL_HTTP_IO_FAILED;
#endif
    }
}

static int64_t fill(http_wire_t* wire, size_t limit, uint64_t deadline) {
    size_t used = wire->end - wire->start;
    if (used >= limit) return KEEL_HTTP_TOO_LARGE;
    if (!wire->data) {
        char* data = http_buf_pool_acquire();
        if (!data) return KEEL_HTTP_OUT_OF_MEMORY;
        /* A pooled buffer belongs to the wire for the duration of its lease. */
        keel_rt_audit_resize(0, HTTP_BUFFER_SIZE);
        wire->data = data;
        wire->capacity = HTTP_BUFFER_SIZE;
        wire->pooled = true;
    }
    /* OpenSSL's socket BIO has read-ahead off. A full record-sized read
     * leaves no decrypted suffix hidden from the managed idle readiness gate. */
    size_t wanted = wire->peer && wire->tls ? HTTP_TLS_RECORD_SIZE : 1;
    if (wire->capacity - wire->end < wanted && wire->start) {
        memmove(wire->data, wire->data + wire->start, used);
        wire->start = 0;
        wire->end = used;
    }
    if (wire->capacity - wire->end < wanted) {
        size_t capacity = wire->capacity * 2;
        size_t ceiling = limit + wanted - 1;
        if (capacity > ceiling) capacity = ceiling;
        if (capacity < used + wanted) capacity = used + wanted;
        char* data;
        if (wire->pooled) {
            data = keel_rt_audit_malloc(capacity);
            if (!data) return KEEL_HTTP_OUT_OF_MEMORY;
            memcpy(data, wire->data, used);
            keel_rt_audit_resize(wire->capacity, 0);
            http_buf_pool_release(wire->data);
        } else {
            data = keel_rt_audit_realloc(wire->data, wire->capacity, capacity);
            if (!data) return KEEL_HTTP_OUT_OF_MEMORY;
        }
        wire->data = data;
        wire->capacity = capacity;
        wire->pooled = false;
    }
    size_t available = wire->capacity - wire->end;
    if (available > limit - used) available = limit - used;
    if (available < wanted) available = wanted;
    int64_t n = read_transport(wire, wire->data + wire->end, available, deadline);
    if (n > 0) {
        if (deadline && keel_monotonic_now_ns() >= deadline) return KEEL_HTTP_TIMED_OUT;
        wire->end += (size_t)n;
    }
    return n;
}

typedef struct {
    uint64_t deadline;
    uint64_t first_byte;
} http_exchange_progress_t;

/* Buffered bytes belong to the current frame until take() consumes it.
 * Use their rate budget as a readiness deadline so even a silent peer
 * cannot wait past the grace period without sufficient progress. */
static int64_t fill_frame(http_wire_t* wire, size_t limit, uint64_t header_deadline,
                          const http_exchange_progress_t* progress) {
    uint64_t deadline = earlier_deadline(header_deadline, deadline_after(wire->idle_ns));
    if (progress->deadline) {
        uint64_t bytes = wire->end - wire->start;
        uint64_t rate_ns = bytes * UINT64_C(1000000000) / HTTP_MIN_READ_BYTES_PER_SEC;
        if (rate_ns < HTTP_RATE_GRACE_NS) rate_ns = HTTP_RATE_GRACE_NS;
        deadline = earlier_deadline(deadline, progress->deadline);
        deadline = earlier_deadline(deadline, deadline_from(progress->first_byte, rate_ns));
    }
    return fill(wire, limit, deadline);
}

static const char* frame_error(http_wire_t* wire, int64_t error) {
    wire->error = (int32_t)error;
    wire_release_data(wire);
    return NULL;
}

static const char* take(http_wire_t* wire, size_t bytes) {
    if (!keel_mem_has_scoped_arena() && !keel_rt_audit_allow_alloc())
        return frame_error(wire, KEEL_HTTP_OUT_OF_MEMORY);
    char* text = keel_rt_alloc_cstr(bytes);
    if (!text) return frame_error(wire, KEEL_HTTP_OUT_OF_MEMORY);
    memcpy(text, wire->data + wire->start, bytes);
    text[bytes] = '\0';
    wire->received = true;
    wire->start += bytes;
    if (wire->start == wire->end) wire_release_data(wire);
    return text;
}

const char* keel_http_wire_recv(int64_t handle, int64_t max_bytes, int32_t response) {
    http_wire_t* wire = wire_handle(handle);
    if (!wire || wire->fd < 0) return "";
    if (wire->error) return NULL;
    if (max_bytes <= 0) return frame_error(wire, KEEL_HTTP_TOO_LARGE);
    size_t limit = max_bytes < HTTP_WIRE_LIMIT ? (size_t)max_bytes : HTTP_WIRE_LIMIT;
    size_t head_limit = limit < HTTP_HEAD_LIMIT ? limit : HTTP_HEAD_LIMIT;
    uint64_t now = keel_monotonic_now_ns();
    uint64_t deadline = wire->received ? 0 : deadline_from(now, wire->header_ns);
    uint64_t first_wait = earlier_deadline(deadline, deadline_from(now, wire->idle_ns));
    http_exchange_progress_t progress = {.deadline = response ? 0 : deadline_from(now, HTTP_EXCHANGE_NS)};
    first_wait = earlier_deadline(first_wait, progress.deadline);
    if (wire->peer) {
        int status = prepare_managed_read(wire, first_wait);
        if (status <= 0) return status ? frame_error(wire, status) : "";
    }
    if (wire->start == wire->end) {
        int64_t n = fill(wire, head_limit, first_wait);
        if (!n) {
            wire_release_data(wire);
            return "";
        }
        if (n < 0) return frame_error(wire, n);
    }
    progress.first_byte = keel_monotonic_now_ns();
    if (wire->received) deadline = deadline_from(progress.first_byte, wire->header_ns);
    http_head_t head = {0};
    for (;;) {
        size_t used = wire->end - wire->start;
        int status = scan_head(&head, wire->data + wire->start, used < head_limit ? used : head_limit, response);
        if (status < 0) return frame_error(wire, status);
        if (status > 0) break;
        int64_t n = fill_frame(wire, head_limit, deadline, &progress);
        if (n <= 0) return frame_error(wire, n ? n : KEEL_HTTP_INCOMPLETE);
    }

    if (response && (head.status < 200 || head.status == 204) && (head.has_length || head.has_encoding))
        return frame_error(wire, KEEL_HTTP_MALFORMED);
    if (head.status == 205 && (head.length || head.has_encoding))
        return frame_error(wire, KEEL_HTTP_MALFORMED);
    if (response == 2 || (response && (head.status < 200 || head.status == 204 || head.status == 205 || head.status == 304)))
        return take(wire, head.end);

    if (head.chunked) {
        http_chunk_t chunk = {.pos = head.end, .scan = head.end};
        for (;;) {
            size_t used = wire->end - wire->start;
            int status = scan_chunks(&chunk, wire->data + wire->start, used < limit ? used : limit,
                                     limit, HTTP_BODY_LIMIT, NULL);
            if (status < 0) return frame_error(wire, status);
            if (status > 0) return take(wire, chunk.pos);
            int64_t n = fill_frame(wire, limit, 0, &progress);
            if (n <= 0) return frame_error(wire, n ? n : KEEL_HTTP_INCOMPLETE);
        }
    }

    if (head.length > HTTP_BODY_LIMIT || head.length > limit - head.end)
        return frame_error(wire, KEEL_HTTP_TOO_LARGE);
    size_t total = head.end + head.length;
    while (wire->end - wire->start < total) {
        int64_t n = fill_frame(wire, limit, 0, &progress);
        if (n <= 0) return frame_error(wire, n ? n : KEEL_HTTP_INCOMPLETE);
    }
    if (memchr(wire->data + wire->start + head.end, '\0', head.length))
        return frame_error(wire, KEEL_HTTP_MALFORMED);
    return take(wire, total);
}

const char* keel_http_wire_recv_tail(int64_t handle, int64_t max_bytes) {
    http_wire_t* wire = wire_handle(handle);
    if (!wire || wire->fd < 0 || max_bytes <= 0) return "";
    if (wire->error) return NULL;
    size_t limit = max_bytes < HTTP_BUFFER_SIZE ? (size_t)max_bytes : HTTP_BUFFER_SIZE;
    if (wire->start == wire->end) {
        int64_t n = fill(wire, limit, deadline_after(wire->idle_ns));
        if (!n) {
            wire_release_data(wire);
            return "";
        }
        if (n < 0) return frame_error(wire, n);
    }
    size_t used = wire->end - wire->start;
    if (used > limit) used = limit;
    if (memchr(wire->data + wire->start, '\0', used)) return frame_error(wire, KEEL_HTTP_MALFORMED);
    return take(wire, used);
}

int64_t keel_http_wire_send(int64_t handle, const char* data, int64_t bytes) {
    http_wire_t* wire = wire_handle(handle);
    if (!wire || wire->fd < 0 || !data || bytes < 0 || bytes > HTTP_WIRE_LIMIT) return KEEL_HTTP_IO_FAILED;
    if (memchr(data, '\0', (size_t)bytes)) return KEEL_HTTP_MALFORMED;
    if (!wire->tls) {
        return keel_tcp_send_bytes(wire->fd, data, bytes) == bytes ? bytes : KEEL_HTTP_IO_FAILED;
    }
    uint64_t deadline = deadline_after(wire->idle_ns);
    int64_t sent = 0;
    while (sent < bytes) {
        int64_t n = tls_status(keel_tls_write(wire->tls, data + sent, bytes - sent, deadline));
        if (n <= 0) return n ? n : KEEL_HTTP_IO_FAILED;
        sent += n;
    }
    return sent;
}

/* A response head is a handful of short fields. Building it in one reused
 * connection buffer avoids the per-request string concatenations (and the
 * full body copy that a head ++ body join performed). */
typedef struct {
    char* data;
    size_t len;
    size_t capacity;
    bool ok;
} http_head_buf_t;

static void head_append(http_head_buf_t* out, const char* text, size_t size) {
    if (!out->ok) return;
    if (size > out->capacity - out->len) {
        out->ok = false;
        return;
    }
    if (size) memcpy(out->data + out->len, text, size);
    out->len += size;
}

static void head_append_str(http_head_buf_t* out, const char* text) {
    head_append(out, text, strlen(text));
}

static void head_append_i64(http_head_buf_t* out, int64_t value) {
    char digits[24];
    int size = snprintf(digits, sizeof(digits), "%lld", (long long)value);
    if (size > 0) head_append(out, digits, (size_t)size);
}

/* Field values may contain tab and visible bytes only, matching the language
 * side's is_field_value gate. This rejects any smuggled CR/LF. */
static bool head_field_text(const char* text) {
    if (!text) return false;
    for (const unsigned char* p = (const unsigned char*)text; *p; ++p) {
        if ((*p < 32 && *p != '\t') || *p == 127) return false;
    }
    return true;
}

static bool head_name_char(unsigned char c) {
    if ((c >= '0' && c <= '9') || (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z')) {
        return true;
    }
    switch (c) {
    case '!': case '#': case '$': case '%': case '&': case '\'': case '*': case '+':
    case '-': case '.': case '^': case '_': case '`': case '|': case '~':
        return true;
    default:
        return false;
    }
}

/* Extra headers are non-empty `name: value\r\n` lines. Every CR must belong
 * to a CRLF pair, empty lines are rejected (they terminate the head and
 * enable response splitting), and every line must start with a non-empty
 * RFC 7230 token immediately followed by ':'. */
static bool head_extra_text(const char* extra) {
    if (!extra || !*extra) return true;
    size_t size = strlen(extra);
    if (size < 2 || size > HTTP_HEAD_LIMIT || extra[size - 2] != '\r' || extra[size - 1] != '\n') {
        return false;
    }
    size_t line_start = 0;
    for (size_t i = 0; i < size;) {
        if (extra[i] == '\r') {
            size_t length = i - line_start;
            if (length == 0 || i + 1 >= size || extra[i + 1] != '\n') return false;
            size_t name = 0;
            while (name < length && head_name_char((unsigned char)extra[line_start + name])) ++name;
            if (name == 0 || name >= length || extra[line_start + name] != ':') return false;
            for (size_t j = name + 1; j < length; ++j) {
                unsigned char c = (unsigned char)extra[line_start + j];
                if ((c < 32 && c != '\t') || c == 127) return false;
            }
            i += 2;
            line_start = i;
            continue;
        }
        unsigned char c = (unsigned char)extra[i];
        if (c == '\n' || (c < 32 && c != '\t') || c == 127) return false;
        ++i;
    }
    return line_start == size;
}

static char* wire_head_reserve(http_wire_t* wire, size_t needed, size_t* capacity) {
    if (needed > HTTP_HEAD_LIMIT + 1) return NULL;
    if (needed <= sizeof(wire->head_inline)) {
        *capacity = sizeof(wire->head_inline);
        return wire->head_inline;
    }
    if (wire->head_capacity >= needed) {
        *capacity = wire->head_capacity;
        return wire->head_data;
    }
    size_t next = wire->head_capacity ? wire->head_capacity : 512;
    if (next < needed) next = needed;
    char* data = keel_rt_audit_realloc(wire->head_data, wire->head_capacity, next);
    if (!data) return NULL;
    wire->head_data = data;
    wire->head_capacity = next;
    *capacity = next;
    return data;
}

static void wire_head_trim(http_wire_t* wire) {
    if (wire->head_capacity > sizeof(wire->head_inline)) {
        keel_rt_audit_free(wire->head_data, wire->head_capacity);
        wire->head_data = NULL;
        wire->head_capacity = 0;
    }
}

static size_t build_response_head(char* data, size_t capacity, int64_t status, const char* reason,
                                  const char* content_type, int64_t body_length, bool include_length,
                                  const char* extra_headers, const char* allow, bool keep_alive) {
    http_head_buf_t head = {data, 0, capacity, true};
    head_append_str(&head, "HTTP/1.1 ");
    head_append_i64(&head, status);
    head_append(&head, " ", 1);
    head_append_str(&head, reason);
    head_append(&head, "\r\n", 2);
    if (content_type && *content_type) {
        head_append_str(&head, "Content-Type: ");
        head_append_str(&head, content_type);
        head_append(&head, "\r\n", 2);
    }
    if (include_length) {
        head_append_str(&head, "Content-Length: ");
        head_append_i64(&head, body_length);
        head_append(&head, "\r\n", 2);
    }
    if (extra_headers && *extra_headers) head_append_str(&head, extra_headers);
    if (allow && *allow) {
        head_append_str(&head, "Allow: ");
        head_append_str(&head, allow);
        head_append(&head, "\r\n", 2);
    }
    head_append_str(&head, keep_alive ? "Connection: keep-alive\r\n" : "Connection: close\r\n");
    head_append(&head, "\r\n", 2);
    return head.ok ? head.len : SIZE_MAX;
}

static int64_t wire_send_tls(http_wire_t* wire, const char* data, size_t size) {
    uint64_t deadline = deadline_after(wire->idle_ns);
    int64_t sent = 0;
    while (sent < (int64_t)size) {
        int64_t n = tls_status(keel_tls_write(wire->tls, data + sent, (int64_t)size - sent, deadline));
        if (n <= 0) return n ? n : KEEL_HTTP_IO_FAILED;
        sent += n;
    }
    return sent;
}

/* Head and body go out together in one scatter/gather syscall on the hot
 * cleartext path, so splitting the join never costs an extra packet. */
static int64_t wire_send_parts(http_wire_t* wire, const char* head, size_t head_size,
                               const char* body, size_t body_size) {
    if (wire->tls) {
        int64_t sent = wire_send_tls(wire, head, head_size);
        if (sent < 0) return sent;
        if (body_size) {
            int64_t more = wire_send_tls(wire, body, body_size);
            if (more < 0) return more;
            sent += more;
        }
        return sent;
    }
#if defined(_WIN32)
    if (keel_tcp_send_bytes(wire->fd, head, (int64_t)head_size) < 0) return KEEL_HTTP_IO_FAILED;
    if (body_size && keel_tcp_send_bytes(wire->fd, body, (int64_t)body_size) < 0) {
        return KEEL_HTTP_IO_FAILED;
    }
    return (int64_t)(head_size + body_size);
#else
    struct iovec iov[2];
    size_t count = 1;
    size_t total = head_size + body_size;
    iov[0] = (struct iovec){(void*)head, head_size};
    if (body_size) iov[count++] = (struct iovec){(void*)body, body_size};
    struct msghdr msg = {0};
    msg.msg_iov = iov;
    size_t sent = 0;
    while (sent < total) {
        msg.msg_iovlen = count;
        ssize_t n = sendmsg((int)wire->fd, &msg, KEEL_SEND_FLAGS);
        if (n > 0) {
            size_t left = (size_t)n;
            sent += left;
            size_t index = 0;
            while (index < count && left >= iov[index].iov_len) {
                left -= iov[index].iov_len;
                ++index;
            }
            if (left && index < count) {
                iov[index].iov_base = (char*)iov[index].iov_base + left;
                iov[index].iov_len -= left;
            }
            if (index) {
                memmove(iov, iov + index, (count - index) * sizeof(iov[0]));
                count -= index;
            }
            continue;
        }
        if (n < 0 && errno == EINTR) continue;
        if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            keel_io_err_t ready = keel_reactor_wait_fd(
                keel_default_reactor(), (intptr_t)wire->fd, KEEL_REACTOR_WRITE,
                keel_cancel_current(), deadline_after(wire->idle_ns));
            if (ready == KEEL_IO_OK) continue;
            return ready == KEEL_IO_WOULD_BLOCK ? KEEL_HTTP_TIMED_OUT : KEEL_HTTP_IO_FAILED;
        }
        return KEEL_HTTP_IO_FAILED;
    }
    return (int64_t)sent;
#endif
}

/* Serialize and send one buffered response. `reason` is the language-side
 * phrase, `extra_headers` is a validated CRLF-terminated block, and `allow`
 * is the pre-validated Allow value. Returns the bytes written or an error. */
int64_t keel_http_wire_send_response(int64_t handle, int64_t status, const char* reason,
                                     const char* content_type, const char* body,
                                     int32_t keep_alive, int32_t head_only,
                                     const char* extra_headers, const char* allow) {
    http_wire_t* wire = wire_handle(handle);
    if (!wire || wire->fd < 0) return KEEL_HTTP_IO_FAILED;
    if (status < 100 || status > 599) return KEEL_HTTP_MALFORMED;
    if (!body) body = "";
    if (!reason) reason = "";
    if (!content_type) content_type = "";
    if (!allow) allow = "";
    if (!extra_headers) extra_headers = "";
    if (!head_field_text(reason) || !head_field_text(content_type) || !head_field_text(allow) ||
        !head_extra_text(extra_headers)) return KEEL_HTTP_MALFORMED;
    size_t body_size = strlen(body);
    if (body_size > HTTP_BODY_LIMIT) return KEEL_HTTP_TOO_LARGE;
    bool no_content = status < 200 || status == 204 || status == 205 || status == 304;
    if (no_content && body_size) return KEEL_HTTP_MALFORMED;
    bool include_length = !(no_content && status != 205);

    size_t head_capacity = 0;
    char* data = wire_head_reserve(wire, sizeof(wire->head_inline), &head_capacity);
    if (!data) return KEEL_HTTP_OUT_OF_MEMORY;
    size_t head_size = build_response_head(data, head_capacity, status, reason, content_type,
                                           (int64_t)body_size, include_length, extra_headers, allow,
                                           keep_alive != 0);
    if (head_size == SIZE_MAX) {
        if (wire->head_capacity > HTTP_HEAD_LIMIT) {
            wire_head_trim(wire);
            return KEEL_HTTP_TOO_LARGE;
        }
        data = wire_head_reserve(wire, HTTP_HEAD_LIMIT + 1, &head_capacity);
        if (!data) return KEEL_HTTP_OUT_OF_MEMORY;
        head_size = build_response_head(data, head_capacity, status, reason, content_type,
                                        (int64_t)body_size, include_length, extra_headers, allow,
                                        keep_alive != 0);
        if (head_size == SIZE_MAX) {
            wire_head_trim(wire);
            return KEEL_HTTP_TOO_LARGE;
        }
    }
    if (head_size > HTTP_HEAD_LIMIT) {
        wire_head_trim(wire);
        return KEEL_HTTP_TOO_LARGE;
    }
    if (head_only) body_size = 0;
    int64_t sent = wire_send_parts(wire, data, head_size, body, body_size);
    wire_head_trim(wire);
    return sent;
}

/* The frame produced by keel_http_wire_recv already carries a terminator, so
 * a body that reaches the end of the frame can alias it instead of paying a
 * second arena copy. */
const char* keel_http_wire_tail(const char* text, int64_t start) {
    if (!text || start < 0) return "";
    size_t size = strlen(text);
    if ((uint64_t)start > size) return "";
    return text + start;
}

const char* keel_http_wire_slice(const char* text, int64_t start, int64_t end) {
    size_t size = (size_t)(end - start);
    if (size == SIZE_MAX || (!keel_mem_has_scoped_arena() && !keel_rt_audit_allow_alloc())) return NULL;
    char* result = keel_rt_alloc_cstr(size);
    if (!result) return NULL;
    memcpy(result, text + start, size);
    result[size] = '\0';
    return result;
}

int64_t keel_http_wire_octet(const char* text, int64_t offset) {
    return (unsigned char)text[offset];
}

int64_t keel_http_wire_find_octet(const char* text, int64_t start, int64_t end, int32_t octet) {
    const char* found = memchr(text + start, octet, (size_t)(end - start));
    return found ? found - text : -1;
}

int32_t keel_http_wire_copy_chunk(int64_t buffer, int64_t at, const char* text, int64_t start, int64_t size) {
    if (at < 0 || size < 0 || size > keel_bytes_capacity(buffer) - at) return 0;
    const char* payload = text + start;
    if (memchr(payload, '\0', (size_t)size)) return 0;
    memcpy(keel_bytes_data(buffer) + at, payload, (size_t)size);
    return 1;
}

const char* keel_http_wire_chunk_text(int64_t buffer, int64_t bytes) {
    if (bytes == 0) return "";
    if (bytes < 0 || bytes > keel_bytes_capacity(buffer)) return NULL;
    return keel_http_wire_slice(keel_bytes_data(buffer), 0, bytes);
}

int64_t keel_http_chunk_encode(const char* data, int64_t bytes, char* out, int64_t capacity) {
    if (bytes < 0 || capacity < 0 || (!data && bytes) || !out) return KEEL_HTTP_MALFORMED;
    if (bytes > HTTP_BODY_LIMIT) return KEEL_HTTP_TOO_LARGE;
    if (bytes && memchr(data, '\0', (size_t)bytes)) return KEEL_HTTP_MALFORMED;
    char prefix[16];
    int head = snprintf(prefix, sizeof(prefix), "%llx\r\n", (unsigned long long)bytes);
    int64_t total = head + bytes + (bytes ? 7 : 2);
    if (capacity < total) return KEEL_HTTP_TOO_LARGE;
    memcpy(out, prefix, (size_t)head);
    if (bytes) {
        memcpy(out + head, data, (size_t)bytes);
        memcpy(out + head + bytes, "\r\n0\r\n\r\n", 7);
    } else {
        memcpy(out + head, "\r\n", 2);
    }
    return total;
}
