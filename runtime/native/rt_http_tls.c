#include "keel/runtime/rt_http_tls.h"

#include "keel/runtime/rt_audit_internal.h"
#include "keel/runtime/rt_collections.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_io.h"
#include "keel/runtime/rt_mem.h"
#include "keel/runtime/rt_tls_dyn.h"
#include "rt_socket_internal.h"

#include <errno.h>
#include <limits.h>
#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#include <ws2tcpip.h>
#else
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sys/uio.h>
#endif

#define HTTP_BUFFER_SIZE 16384
#define HTTP_CLOSE_NS 100000000
#define HTTP_EXCHANGE_NS UINT64_C(15000000000)
#define HTTP_RATE_GRACE_NS UINT64_C(200000000)
#define HTTP_MIN_READ_BYTES_PER_SEC UINT64_C(4096)
#define HTTP_TLS_RECORD_SIZE 16384
#define HTTP_BUF_CACHE_PER_THREAD 4
#define HTTP_BUF_GLOBAL_CAP 64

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

typedef struct http_wire {
    struct http_wire* registry_next;
    int64_t handle;
    int64_t fd;
    int64_t tls;
    http_peer_t* peer;
    int64_t flags;
    uint64_t writer_generation;
    int64_t writer_remaining;
    bool writer_done;
    uint64_t header_ns;
    uint64_t idle_ns;
    uint64_t scan_deadline;
    uint64_t scan_first_byte;
    uint64_t scan_progress_deadline;
    uint64_t scan_consumed_bytes;
    int32_t error;
    bool received;
    bool pooled;
    size_t start;
    size_t end;
    size_t capacity;
    char* data;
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

static void http_buf_recycle(char* buffer) {
    keel_os_mutex_lock(&http_buf_gate);
    bool keep = http_buf_global_count < HTTP_BUF_GLOBAL_CAP;
    if (keep) http_buf_global[http_buf_global_count++] = buffer;
    keel_os_mutex_unlock(&http_buf_gate);
    if (!keep) {
        free(buffer);
        atomic_fetch_sub_explicit(&http_buf_total_allocated, 1, memory_order_relaxed);
    }
}

static void http_buf_cache_exit(void* value) {
    http_buf_cache_t* cache = value;
    if (!cache) return;
    for (unsigned i = 0; i < cache->count; ++i) {
        atomic_fetch_sub_explicit(&http_buf_thread_cached, 1, memory_order_relaxed);
        http_buf_recycle(cache->buffers[i]);
    }
    free(cache);
}

static char* http_buf_pool_acquire(void) {
    http_buf_cache_t* cache = http_buf_cache();
    char* buffer;
    if (cache && cache->count) {
        buffer = cache->buffers[--cache->count];
        atomic_fetch_sub_explicit(&http_buf_thread_cached, 1, memory_order_relaxed);
    } else {
        keel_os_mutex_lock(&http_buf_gate);
        buffer = http_buf_global_count ? http_buf_global[--http_buf_global_count] : NULL;
        keel_os_mutex_unlock(&http_buf_gate);
    }
    if (buffer) {
        atomic_fetch_add_explicit(&http_buf_checked_out, 1, memory_order_relaxed);
        atomic_fetch_add_explicit(&http_buf_total_reused, 1, memory_order_relaxed);
    } else {
        if (!keel_rt_audit_allow_alloc()) return NULL;
        buffer = malloc(HTTP_BUFFER_SIZE);
        if (!buffer) return NULL;
        atomic_fetch_add_explicit(&http_buf_checked_out, 1, memory_order_relaxed);
        atomic_fetch_add_explicit(&http_buf_total_allocated, 1, memory_order_relaxed);
    }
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
    http_buf_recycle(buffer);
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
    keel_socket_t fd = accept((keel_socket_t)listener, NULL, NULL);
    if (fd == KEEL_INVALID_SOCKET) {
        int error = socket_error();
#if defined(_WIN32)
        bool aborted = error == WSAECONNRESET;
#else
        bool aborted = error == ECONNABORTED;
#endif
        return aborted || socket_would_block(error) || socket_interrupted(error) ? -1 : KEEL_HTTP_IO_FAILED;
    }
    if (socket_nonblocking(fd) && socket_set_option(fd, IPPROTO_TCP, TCP_NODELAY) &&
        socket_disable_sigpipe(fd)) return (int64_t)fd;
    /* This descriptor has not been published or registered with the reactor. */
    socket_close_native(fd);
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

/* Only live wires occupy the registry: no tombstones or arena-owned state.
 * IDs never repeat, even when malloc reuses a wire's address. As with the
 * transport itself, callers serialize operations on each connection. The
 * gate permits independent connections to register/retire on other threads. */
#define HTTP_WIRE_BUCKETS 256
static http_wire_t* http_wires[HTTP_WIRE_BUCKETS];
static uint64_t http_wire_next_handle = 1;
static atomic_flag http_wire_gate = ATOMIC_FLAG_INIT;

static void wire_registry_lock(void) {
    while (atomic_flag_test_and_set_explicit(&http_wire_gate, memory_order_acquire)) {}
}

static void wire_registry_unlock(void) {
    atomic_flag_clear_explicit(&http_wire_gate, memory_order_release);
}

static http_wire_t** wire_slot(int64_t handle) {
    http_wire_t** slot = &http_wires[(uint64_t)handle % HTTP_WIRE_BUCKETS];
    while (*slot && (*slot)->handle != handle) slot = &(*slot)->registry_next;
    return slot;
}

static http_wire_t* wire_handle(int64_t handle) {
    if (handle <= 0) return NULL;
    wire_registry_lock();
    http_wire_t* wire = *wire_slot(handle);
    wire_registry_unlock();
    return wire;
}

static int64_t wire_register(http_wire_t* wire) {
    wire_registry_lock();
    if (http_wire_next_handle > INT64_MAX) {
        wire_registry_unlock();
        return 0;
    }
    wire->handle = (int64_t)http_wire_next_handle++;
    http_wire_t** bucket = &http_wires[(uint64_t)wire->handle % HTTP_WIRE_BUCKETS];
    wire->registry_next = *bucket;
    *bucket = wire;
    wire_registry_unlock();
    return wire->handle;
}

static http_wire_t* wire_unregister(int64_t handle) {
    wire_registry_lock();
    http_wire_t** slot = wire_slot(handle);
    http_wire_t* wire = *slot;
    if (wire) *slot = wire->registry_next;
    wire_registry_unlock();
    return wire;
}

static int64_t wire_open(int64_t fd, int64_t tls, const char* host, http_peer_t* peer) {
    if (!host) host = "127.0.0.1";
    const size_t host_capacity = strlen(host) + 1;
    int64_t error = KEEL_HTTP_OUT_OF_MEMORY;
    const size_t allocation_size = sizeof(http_wire_t) + host_capacity;
    http_wire_t* wire = keel_rt_audit_malloc(allocation_size);
    if (!wire) {
        error = KEEL_HTTP_OUT_OF_MEMORY;
        goto failed;
    }
    *wire = (http_wire_t){
        .fd = fd, .tls = tls, .peer = peer, .flags = 1, .allocation_size = allocation_size,
    };
    if (peer) {
        keel_os_mutex_lock(&peer->owner->mutex);
        peer->reading = false;
        keel_os_mutex_unlock(&peer->owner->mutex);
    }
    memcpy(wire->host, host, host_capacity);
    int64_t handle = wire_register(wire);
    if (!handle) {
        keel_rt_audit_free(wire, allocation_size);
        goto failed;
    }
    keel_rt_audit_change_handles(1);
    return handle;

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

static void wire_disconnect(http_wire_t* wire) {
    if (!wire) return;
    if (wire->fd < 0) {
        wire_release_data(wire);
        return;
    }
    uint64_t deadline = deadline_after(HTTP_CLOSE_NS);
    if (wire->peer) deadline = earlier_deadline(deadline, retire_peer(wire->peer));
    if (wire->tls) keel_tls_close(wire->tls, deadline);
    else keel_tcp_close(wire->fd);
    wire->fd = -1;
    wire->error = 0;
    wire_release_data(wire);
    if (wire->peer) {
        release_peer(wire->peer);
        wire->peer = NULL;
    }
}

void keel_http_wire_disconnect(int64_t handle) {
    wire_disconnect(wire_handle(handle));
}

void keel_http_wire_destroy(int64_t handle) {
    http_wire_t* wire = wire_unregister(handle);
    if (!wire) return;
    wire_disconnect(wire);
    keel_rt_audit_free(wire, wire->allocation_size);
    keel_rt_audit_change_handles(-1);
}

int64_t keel_http_wire_tcp_writer(int64_t handle) {
    /* Compatibility with the legacy std/http binding. Writes go through
     * the wire so TLS and the request lifetime stay attached to it. */
    (void)handle;
    return 0;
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
    if (wire) wire->flags = flags;
}

uint64_t keel_http_wire_writer_begin(int64_t handle, int64_t limit) {
    http_wire_t* wire = wire_handle(handle);
    if (!wire || wire->fd < 0 || wire->writer_generation == UINT64_MAX) return 0;
    ++wire->writer_generation;
    wire->writer_remaining = limit;
    wire->writer_done = false;
    return wire->writer_generation;
}

int32_t keel_http_wire_writer_take(int64_t handle, uint64_t generation, int64_t size) {
    http_wire_t* wire = wire_handle(handle);
    if (!wire || wire->fd < 0 || !generation || wire->writer_generation != generation || wire->writer_done || size < 0)
        return KEEL_HTTP_MALFORMED;
    if (size == 0) return 0;
    if (size > wire->writer_remaining) {
        wire->writer_done = true;
        return KEEL_HTTP_TOO_LARGE;
    }
    wire->writer_remaining -= size;
    return 0;
}

int32_t keel_http_wire_writer_finish(int64_t handle, uint64_t generation) {
    http_wire_t* wire = wire_handle(handle);
    if (!wire || wire->fd < 0 || !generation || wire->writer_generation != generation || wire->writer_done) return 0;
    wire->writer_done = true;
    return 1;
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

void keel_http_wire_timeouts(int64_t handle, uint64_t header_ns, uint64_t idle_ns) {
    http_wire_t* wire = wire_handle(handle);
    if (!wire) return;
    wire->header_ns = header_ns;
    wire->idle_ns = idle_ns;
}

int32_t keel_http_wire_claim(int64_t handle) {
    http_wire_t* wire = wire_handle(handle);
    if (!wire || wire->fd < 0) return 0;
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
    if (!wire || wire->fd < 0) return 0;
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
    if (!wire || wire->fd < 0) return 0;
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
#if defined(_WIN32)
        const int flags = 0;
#else
        const int flags = MSG_DONTWAIT;
#endif
        int64_t n = recv((keel_socket_t)wire->fd, data, (int)size, flags);
        if (n >= 0) return n;
        int error = socket_error();
        if (!socket_would_block(error) && !socket_interrupted(error)) return KEEL_HTTP_IO_FAILED;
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

/* Consumed headers, payload and chunk lines still count toward this exchange's
 * rate budget. Streaming take() calls must not restart or shrink that budget. */
static uint64_t frame_deadline(http_wire_t* wire, uint64_t header_deadline) {
    uint64_t deadline = earlier_deadline(header_deadline, deadline_after(wire->idle_ns));
    if (wire->scan_progress_deadline) {
        uint64_t bytes = wire->scan_consumed_bytes + wire->end - wire->start;
        uint64_t rate_ns = bytes * UINT64_C(1000000000) / HTTP_MIN_READ_BYTES_PER_SEC;
        if (rate_ns < HTTP_RATE_GRACE_NS) rate_ns = HTTP_RATE_GRACE_NS;
        deadline = earlier_deadline(deadline, wire->scan_progress_deadline);
        deadline = earlier_deadline(deadline, deadline_from(wire->scan_first_byte, rate_ns));
    }
    return deadline;
}

static int64_t fill_frame(http_wire_t* wire, size_t limit, uint64_t header_deadline) {
    return fill(wire, limit, frame_deadline(wire, header_deadline));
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
    wire->scan_consumed_bytes += bytes;
    wire->start += bytes;
    if (wire->start == wire->end) wire_release_data(wire);
    return text;
}

int64_t keel_http_wire_scan_begin(int64_t handle, int32_t track_progress, int64_t limit) {
    http_wire_t* wire = wire_handle(handle);
    if (!wire || wire->fd < 0) return 0;
    if (wire->error) return wire->error;
    if (limit <= 0) {
        frame_error(wire, KEEL_HTTP_TOO_LARGE);
        return wire->error;
    }
    uint64_t now = keel_monotonic_now_ns();
    wire->scan_deadline = wire->received ? 0 : deadline_from(now, wire->header_ns);
    wire->scan_progress_deadline = track_progress ? deadline_from(now, HTTP_EXCHANGE_NS) : 0;
    wire->scan_consumed_bytes = 0;
    uint64_t first_wait = earlier_deadline(wire->scan_deadline, deadline_from(now, wire->idle_ns));
    first_wait = earlier_deadline(first_wait, wire->scan_progress_deadline);
    if (wire->peer) {
        int status = prepare_managed_read(wire, first_wait);
        if (status <= 0) {
            if (status < 0) frame_error(wire, status);
            return status;
        }
    }
    if (wire->start == wire->end) {
        int64_t n = fill(wire, (size_t)limit, first_wait);
        if (n <= 0) {
            if (n < 0) frame_error(wire, n);
            else wire_release_data(wire);
            return n;
        }
    }
    wire->scan_first_byte = keel_monotonic_now_ns();
    if (wire->received) wire->scan_deadline = deadline_from(wire->scan_first_byte, wire->header_ns);
    return (int64_t)(wire->end - wire->start);
}

int64_t keel_http_wire_scan_next(int64_t handle, int32_t header, int64_t limit) {
    http_wire_t* wire = wire_handle(handle);
    if (!wire || wire->fd < 0) return KEEL_HTTP_IO_FAILED;
    if (wire->error) return wire->error;
    int64_t n = limit <= 0 ? KEEL_HTTP_TOO_LARGE :
        fill_frame(wire, (size_t)limit, header ? wire->scan_deadline : 0);
    if (n <= 0) {
        frame_error(wire, n ? n : KEEL_HTTP_INCOMPLETE);
        return wire->error;
    }
    return (int64_t)(wire->end - wire->start);
}

int64_t keel_http_wire_scan_data(int64_t handle) {
    http_wire_t* wire = wire_handle(handle);
    if (!wire || !wire->data) return 0;
    return (int64_t)(intptr_t)(wire->data + wire->start);
}

const char* keel_http_wire_scan_take(int64_t handle, int64_t length) {
    http_wire_t* wire = wire_handle(handle);
    if (!wire || wire->fd < 0 || length <= 0) return "";
    if ((size_t)length > wire->end - wire->start) return frame_error(wire, KEEL_HTTP_MALFORMED);
    return take(wire, (size_t)length);
}

int64_t keel_http_wire_read_to_close(int64_t handle, int64_t max_bytes) {
    http_wire_t* wire = wire_handle(handle);
    if (!wire || wire->fd < 0 || max_bytes <= 0) return 0;
    if (wire->error) return wire->error;
    size_t limit = max_bytes < HTTP_BUFFER_SIZE ? (size_t)max_bytes : HTTP_BUFFER_SIZE;
    uint64_t deadline = frame_deadline(wire, 0);
    if (deadline && keel_monotonic_now_ns() >= deadline) {
        frame_error(wire, KEEL_HTTP_TIMED_OUT);
        return wire->error;
    }
    if (wire->start == wire->end) {
        int64_t n = fill_frame(wire, limit, 0);
        if (n <= 0) {
            if (n < 0) frame_error(wire, n);
            else wire_release_data(wire);
            return n;
        }
    }
    size_t used = wire->end - wire->start;
    return (int64_t)(used < limit ? used : limit);
}

void keel_http_wire_scan_fail(int64_t handle, int32_t error) {
    http_wire_t* wire = wire_handle(handle);
    if (wire) frame_error(wire, error);
}

static int64_t wire_send_tls_span(http_wire_t* wire, const char* data, int64_t bytes) {
    uint64_t deadline = deadline_after(wire->idle_ns);
    int64_t sent = 0;
    while (sent < bytes) {
        int64_t n = tls_status(keel_tls_write(wire->tls, data + sent, bytes - sent, deadline));
        if (n <= 0) return n ? n : KEEL_HTTP_IO_FAILED;
        sent += n;
    }
    return sent;
}

/* Cap each syscall at INT_MAX bytes, including on Winsock where vector
 * element lengths are narrower than size_t on 64-bit targets. */
static int64_t wire_send_vector(keel_socket_t socket, const char* head, size_t head_size,
                                 const char* body, size_t body_size) {
    if (head_size > INT_MAX) head_size = INT_MAX;
    if (body_size > INT_MAX - head_size) body_size = INT_MAX - head_size;
    if (!head_size) return send(socket, body, (int)body_size, KEEL_SEND_FLAGS);
    if (!body_size) return send(socket, head, (int)head_size, KEEL_SEND_FLAGS);
#if defined(_WIN32)
    WSABUF parts[] = {{(ULONG)head_size, (char*)head}, {(ULONG)body_size, (char*)body}};
    DWORD sent = 0;
    return WSASend(socket, parts, 2, &sent, 0, NULL, NULL) == 0 ? (int64_t)sent : -1;
#else
    struct iovec parts[] = {{(void*)head, head_size}, {(void*)body, body_size}};
    struct msghdr message = {.msg_iov = parts, .msg_iovlen = 2};
    return sendmsg(socket, &message, KEEL_SEND_FLAGS);
#endif
}

static int64_t wire_send_parts(http_wire_t* wire, const char* head, size_t head_size,
                               const char* body, size_t body_size) {
    if (wire->tls) {
        int64_t first = wire_send_tls_span(wire, head, (int64_t)head_size);
        if (first < 0) return first;
        int64_t second = wire_send_tls_span(wire, body, (int64_t)body_size);
        return second < 0 ? second : first + second;
    }

    const size_t total = head_size + body_size;
    keel_cancel_state_t* cancel = keel_cancel_current();
    uint64_t deadline = deadline_after(wire->idle_ns);
    size_t sent = 0;
    while (sent < total) {
        if (keel_cancel_is_canceled(cancel)) return KEEL_HTTP_IO_FAILED;
        size_t first = sent < head_size ? sent : head_size;
        size_t second = sent - first;
        int64_t n = wire_send_vector((keel_socket_t)wire->fd, head_size ? head + first : NULL,
                                      head_size - first, body_size ? body + second : NULL,
                                      body_size - second);
        if (n > 0) {
            sent += (size_t)n;
            deadline = deadline_after(wire->idle_ns);
            continue;
        }
        if (n == 0) return KEEL_HTTP_IO_FAILED;
        int error = socket_error();
        if (socket_interrupted(error)) continue;
        if (!socket_would_block(error)) return KEEL_HTTP_IO_FAILED;
        keel_io_err_t ready = keel_reactor_wait_fd(
            keel_default_reactor(), (intptr_t)wire->fd, KEEL_REACTOR_WRITE, cancel, deadline);
        if (ready != KEEL_IO_OK) {
            return ready == KEEL_IO_WOULD_BLOCK ? KEEL_HTTP_TIMED_OUT : KEEL_HTTP_IO_FAILED;
        }
    }
    return (int64_t)sent;
}

int64_t keel_http_wire_send_parts(int64_t handle, const char* head, int64_t head_size,
                                  const char* body, int64_t body_size) {
    http_wire_t* wire = wire_handle(handle);
    if (!wire || wire->fd < 0 || head_size < 0 || (head_size && !head) ||
        body_size < 0 || (body_size && !body) || head_size > INT64_MAX - body_size ||
        (uint64_t)head_size + (uint64_t)body_size > SIZE_MAX) return KEEL_HTTP_IO_FAILED;
    return wire_send_parts(wire, head, (size_t)head_size, body, (size_t)body_size);
}

int64_t keel_http_wire_send(int64_t handle, const char* data, int64_t bytes) {
    if (!data) return KEEL_HTTP_IO_FAILED;
    return keel_http_wire_send_parts(handle, data, bytes, NULL, 0);
}

/* The frame produced by the scanner already carries a terminator, so
 * a body that reaches the end of the frame can alias it instead of paying a
 * second arena copy. */
const char* keel_http_wire_tail(const char* text, int64_t start) {
    if (!text || start < 0) return "";
    size_t size = strlen(text);
    if ((uint64_t)start > size) return "";
    return text + start;
}
