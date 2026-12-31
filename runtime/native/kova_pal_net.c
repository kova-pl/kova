#ifdef KOVA_BOOTSTRAP_NET_STUBS
#include "kova/runtime/rt_net_public.h"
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
#include "kova_pal_io.h"
#include "kova_pal_net.h"
#include "rt_resource_internal.h"
extern int32_t kova_rg_current_checked(kova_resource_group_t **);
extern bool kova_fd_prepare_for_owner(kova_resource_group_t *, void **);
extern bool kova_fd_prepare(void **);
extern void kova_fd_handoff(int64_t, uint64_t);
extern int64_t kova_fd_publish(void *, int64_t);
extern int64_t kova_fd_publish_gen(void *, int64_t, uint64_t *);
extern int kova_io_begin(int64_t, int32_t *, bool, void **);
extern int64_t kova_io_end(void *, int64_t);
#include "kova/runtime/rt_internal.h"
#include "kova_pal_tls.h"
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

struct addrinfo* kova_pal_net_lookup(const char* host, const char* service, bool udp, bool numeric) {
    struct addrinfo hints = {.ai_socktype = udp ? SOCK_DGRAM : SOCK_STREAM};
    hints.ai_flags = numeric ? AI_NUMERICHOST : 0;
#ifndef _WIN32
    hints.ai_flags |= AI_NUMERICSERV;
#endif
    struct addrinfo* result = NULL;
    if (getaddrinfo(host, service, &hints, &result) != 0) return NULL;
    return result;
}

typedef void (*kova_pal_dns_complete_fn)(uintptr_t context, struct addrinfo* addresses);

typedef enum {
    REQ_QUOTA_ACTIVE = 0,
    REQ_QUOTA_ABANDONED = 1,
    REQ_QUOTA_RELEASED = 2,
} kova_pal_dns_quota_state_t;

typedef struct kova_pal_dns_req {
    struct kova_pal_dns_req* queue_next;
    struct kova_pal_dns_req* active_prev;
    struct kova_pal_dns_req* active_next;
    keel_os_mutex_t gate;
    keel_os_cond_t done_cond;
    uint64_t deadline_ns;
    const _Atomic bool* abandoned;
    kova_pal_dns_quota_state_t quota_state;
    bool slow_charged;
    bool done;
    bool handed_off;
    bool discarded;
    bool udp;
    struct addrinfo* result;
    kova_pal_dns_complete_fn complete;
    uintptr_t context;
    char host[1025];
    char service[6];
} kova_pal_dns_req_t;

typedef struct {
    keel_os_mutex_t gate;
    keel_os_cond_t work_ready;
    kova_pal_dns_req_t* head;
    kova_pal_dns_req_t* tail;
    kova_pal_dns_req_t* active_head;
    size_t active_threads;
    size_t idle_threads;
    size_t queued_reqs;
    size_t active_inflight;
    size_t slow_inflight;
    size_t abandoned_inflight;
    size_t max_slow_inflight;
    size_t max_total_inflight;
} kova_pal_dns_pool_t;

enum {
    KOVA_DNS_POOL_INITIALIZING = 1,
    KOVA_DNS_POOL_FAILED = 2,
    KOVA_DNS_DEFAULT_MAX_INFLIGHT = 32,
    KOVA_DNS_MAX_INFLIGHT_CAP = 128,
    KOVA_DNS_NORMAL_RESERVE = 4,
    KOVA_DNS_MAX_TOTAL_INFLIGHT_CAP = 256,
};

static uint64_t kova_pal_dns_add_sat(uint64_t base, uint64_t delta) {
    return delta > UINT64_MAX - base ? UINT64_MAX : base + delta;
}

static size_t dns_env_setting(const char* name, size_t fallback, size_t minimum, size_t maximum) {
    const char* raw = getenv(name);
    if (!raw || !*raw) return fallback;
    size_t value = 0;
    for (const char* p = raw; *p; ++p) {
        if (*p < '0' || *p > '9') return fallback;
        value = value * 10 + (size_t)(*p - '0');
        if (value > maximum) return fallback;
    }
    return value < minimum ? fallback : value;
}

static kova_pal_dns_pool_t* kova_pal_dns_pool(void) {
    static _Atomic uintptr_t cell;
    uintptr_t state = atomic_load_explicit(&cell, memory_order_acquire);
    uintptr_t expected = 0;
    if (state == 0 && atomic_compare_exchange_strong_explicit(
            &cell, &expected, (uintptr_t)KOVA_DNS_POOL_INITIALIZING,
            memory_order_acq_rel, memory_order_acquire)) {
        kova_pal_dns_pool_t* pool = (kova_pal_dns_pool_t*)calloc(1, sizeof(*pool));
        if (pool) {
            if (keel_os_mutex_init(&pool->gate)) {
                if (keel_os_cond_init(&pool->work_ready)) {
                    pool->max_slow_inflight = dns_env_setting(
                        "KEEL_DNS_MAX_INFLIGHT",
                        KOVA_DNS_DEFAULT_MAX_INFLIGHT,
                        4,
                        KOVA_DNS_MAX_INFLIGHT_CAP);
                    size_t total_cap = pool->max_slow_inflight * 3 + KOVA_DNS_NORMAL_RESERVE;
                    if (total_cap > KOVA_DNS_MAX_TOTAL_INFLIGHT_CAP) {
                        total_cap = KOVA_DNS_MAX_TOTAL_INFLIGHT_CAP;
                    }
                    pool->max_total_inflight = total_cap;
                    atomic_store_explicit(&cell, (uintptr_t)pool, memory_order_release);
                    return pool;
                }
                keel_os_mutex_destroy(&pool->gate);
            }
            free(pool);
        }
        atomic_store_explicit(&cell, (uintptr_t)KOVA_DNS_POOL_FAILED, memory_order_release);
        return NULL;
    }
    while (state <= (uintptr_t)KOVA_DNS_POOL_INITIALIZING) {
        keel_wait_spin_yield();
        state = atomic_load_explicit(&cell, memory_order_acquire);
    }
    return state == (uintptr_t)KOVA_DNS_POOL_FAILED ? NULL : (kova_pal_dns_pool_t*)state;
}

static void kova_pal_dns_req_destroy(kova_pal_dns_req_t* req) {
    keel_os_cond_destroy(&req->done_cond);
    keel_os_mutex_destroy(&req->gate);
    free(req);
}

static void kova_pal_dns_active_link_locked(kova_pal_dns_pool_t* pool, kova_pal_dns_req_t* req) {
    req->active_prev = NULL;
    req->active_next = pool->active_head;
    if (pool->active_head) {
        pool->active_head->active_prev = req;
    }
    pool->active_head = req;
}

static void kova_pal_dns_active_unlink_locked(kova_pal_dns_pool_t* pool, kova_pal_dns_req_t* req) {
    if (req->active_prev) {
        req->active_prev->active_next = req->active_next;
    } else if (pool->active_head == req) {
        pool->active_head = req->active_next;
    }
    if (req->active_next) {
        req->active_next->active_prev = req->active_prev;
    }
    req->active_prev = NULL;
    req->active_next = NULL;
}

static void kova_pal_dns_mark_abandoned_locked(kova_pal_dns_pool_t* pool, kova_pal_dns_req_t* req) {
    if (req->quota_state != REQ_QUOTA_ACTIVE) return;
    kova_pal_dns_active_unlink_locked(pool, req);
    pool->active_inflight--;
    if (req->slow_charged) {
        pool->slow_inflight--;
        req->slow_charged = false;
    }
    req->quota_state = REQ_QUOTA_ABANDONED;
    req->abandoned = NULL;
    pool->abandoned_inflight++;
}

static void kova_pal_dns_release_quota_locked(kova_pal_dns_pool_t* pool, kova_pal_dns_req_t* req) {
    if (req->quota_state == REQ_QUOTA_ACTIVE) {
        kova_pal_dns_active_unlink_locked(pool, req);
        pool->active_inflight--;
        if (req->slow_charged) {
            pool->slow_inflight--;
            req->slow_charged = false;
        }
    } else if (req->quota_state == REQ_QUOTA_ABANDONED) {
        pool->abandoned_inflight--;
    }
    req->quota_state = REQ_QUOTA_RELEASED;
    req->abandoned = NULL;
}

static void kova_pal_dns_reclaim_interrupted_locked(kova_pal_dns_pool_t* pool, uint64_t now) {
    kova_pal_dns_req_t* cur = pool->active_head;
    while (cur) {
        kova_pal_dns_req_t* next = cur->active_next;
        bool is_abandoned = cur->abandoned &&
            atomic_load_explicit(cur->abandoned, memory_order_acquire);
        bool is_expired = cur->deadline_ns != 0 && now >= cur->deadline_ns;
        if (is_abandoned || is_expired) {
            kova_pal_dns_mark_abandoned_locked(pool, cur);
        }
        cur = next;
    }
}

static void kova_pal_dns_helper_entry(void* arg) {
    kova_pal_dns_pool_t* pool = (kova_pal_dns_pool_t*)arg;
    for (;;) {
        keel_os_mutex_lock(&pool->gate);
        while (!pool->head) {
            uint64_t idle_until = kova_pal_dns_add_sat(
                keel_monotonic_now_ns(), UINT64_C(5000000000));
            pool->idle_threads++;
            bool signaled = keel_os_cond_wait(&pool->work_ready, &pool->gate, idle_until);
            pool->idle_threads--;
            if (!signaled && !pool->head) {
                pool->active_threads--;
                keel_os_mutex_unlock(&pool->gate);
                return;
            }
        }
        kova_pal_dns_req_t* req = pool->head;
        pool->head = req->queue_next;
        if (!pool->head) pool->tail = NULL;
        req->queue_next = NULL;
        pool->queued_reqs--;
        keel_os_mutex_unlock(&pool->gate);

        keel_os_mutex_lock(&req->gate);
        bool skip = req->discarded;
        keel_os_mutex_unlock(&req->gate);

        struct addrinfo* res = NULL;
        if (!skip) {
            res = kova_pal_net_lookup(req->host, req->service, req->udp, false);
        }

        keel_os_mutex_lock(&pool->gate);
        kova_pal_dns_release_quota_locked(pool, req);
        keel_os_mutex_unlock(&pool->gate);

        keel_os_mutex_lock(&req->gate);
        if (req->discarded) {
            keel_os_mutex_unlock(&req->gate);
            if (res) freeaddrinfo(res);
            kova_pal_dns_req_destroy(req);
        } else if (req->handed_off) {
            kova_pal_dns_complete_fn complete = req->complete;
            uintptr_t context = req->context;
            keel_os_mutex_unlock(&req->gate);
            kova_pal_dns_req_destroy(req);
            if (complete) {
                complete(context, res);
            } else if (res) {
                freeaddrinfo(res);
            }
        } else {
            req->result = res;
            req->done = true;
            keel_os_cond_signal(&req->done_cond);
            keel_os_mutex_unlock(&req->gate);
        }
    }
}

void kova_pal_net_lookup_bounded(
    const char* host,
    const char* service,
    bool udp,
    uint64_t deadline_ns,
    const _Atomic bool* abandoned,
    uint64_t worker_slice_ns,
    kova_pal_dns_complete_fn complete,
    uintptr_t context) {
    if (!complete) return;
    if (!host || !service) {
        complete(context, NULL);
        return;
    }
    if ((abandoned && atomic_load_explicit(abandoned, memory_order_acquire)) ||
        (deadline_ns != 0 && keel_monotonic_now_ns() >= deadline_ns)) {
        complete(context, NULL);
        return;
    }

    size_t host_len = strlen(host);
    size_t service_len = strlen(service);
    if (host_len >= sizeof(((kova_pal_dns_req_t*)0)->host) ||
        service_len >= sizeof(((kova_pal_dns_req_t*)0)->service)) {
        complete(context, NULL);
        return;
    }

    kova_pal_dns_pool_t* pool = kova_pal_dns_pool();
    if (!pool) {
        complete(context, NULL);
        return;
    }

    kova_pal_dns_req_t* req = (kova_pal_dns_req_t*)calloc(1, sizeof(*req));
    if (!req) {
        complete(context, NULL);
        return;
    }
    if (!keel_os_mutex_init(&req->gate)) {
        free(req);
        complete(context, NULL);
        return;
    }
    if (!keel_os_cond_init(&req->done_cond)) {
        keel_os_mutex_destroy(&req->gate);
        free(req);
        complete(context, NULL);
        return;
    }
    req->deadline_ns = deadline_ns;
    req->abandoned = abandoned;
    req->udp = udp;
    req->complete = complete;
    req->context = context;
    memcpy(req->host, host, host_len + 1);
    memcpy(req->service, service, service_len + 1);

    keel_os_mutex_lock(&pool->gate);
    kova_pal_dns_reclaim_interrupted_locked(pool, keel_monotonic_now_ns());
    size_t active_limit = pool->max_slow_inflight + KOVA_DNS_NORMAL_RESERVE;
    if (pool->active_inflight >= active_limit ||
        pool->active_inflight + pool->abandoned_inflight >= pool->max_total_inflight) {
        keel_os_mutex_unlock(&pool->gate);
        kova_pal_dns_req_destroy(req);
        complete(context, NULL);
        return;
    }
    pool->active_inflight++;
    req->quota_state = REQ_QUOTA_ACTIVE;
    kova_pal_dns_active_link_locked(pool, req);

    if (pool->tail) {
        pool->tail->queue_next = req;
    } else {
        pool->head = req;
    }
    pool->tail = req;
    pool->queued_reqs++;

    if (pool->idle_threads < pool->queued_reqs &&
        pool->active_threads < pool->max_total_inflight) {
        keel_os_thread_t thread;
        pool->active_threads++;
        if (keel_os_thread_start(&thread, kova_pal_dns_helper_entry, pool)) {
            keel_os_thread_detach(thread);
        } else {
            pool->active_threads--;
            if (pool->active_threads == 0) {
                /* No helper thread exists to drain this request; unlink and fail cleanly. */
                kova_pal_dns_req_t* prev = NULL;
                kova_pal_dns_req_t* cur = pool->head;
                while (cur && cur != req) {
                    prev = cur;
                    cur = cur->queue_next;
                }
                if (cur == req) {
                    if (prev) prev->queue_next = req->queue_next;
                    else pool->head = req->queue_next;
                    if (pool->tail == req) pool->tail = prev;
                    pool->queued_reqs--;
                }
                kova_pal_dns_release_quota_locked(pool, req);
                keel_os_mutex_unlock(&pool->gate);
                kova_pal_dns_req_destroy(req);
                complete(context, NULL);
                return;
            }
        }
    }
    keel_os_cond_signal(&pool->work_ready);
    keel_os_mutex_unlock(&pool->gate);

    uint64_t now = keel_monotonic_now_ns();
    uint64_t slice = worker_slice_ns ? worker_slice_ns : UINT64_C(50000000);
    uint64_t wait_until = kova_pal_dns_add_sat(now, slice);
    if (deadline_ns != 0 && deadline_ns < wait_until) {
        wait_until = deadline_ns;
    }

    keel_os_mutex_lock(&req->gate);
    while (!req->done) {
        if (abandoned && atomic_load_explicit(abandoned, memory_order_acquire)) break;
        now = keel_monotonic_now_ns();
        if (now >= wait_until) break;
        uint64_t step_until = kova_pal_dns_add_sat(now, UINT64_C(10000000));
        if (step_until > wait_until) step_until = wait_until;
        keel_os_cond_wait(&req->done_cond, &req->gate, step_until);
    }

    if (req->done) {
        struct addrinfo* res = req->result;
        req->result = NULL;
        keel_os_mutex_unlock(&req->gate);
        kova_pal_dns_req_destroy(req);
        complete(context, res);
        return;
    }

    bool canceled = abandoned && atomic_load_explicit(abandoned, memory_order_acquire);
    now = keel_monotonic_now_ns();
    bool expired = deadline_ns != 0 && now >= deadline_ns;
    if (canceled || expired) {
        keel_os_mutex_lock(&pool->gate);
        kova_pal_dns_mark_abandoned_locked(pool, req);
        keel_os_mutex_unlock(&pool->gate);
        req->discarded = true;
        keel_os_mutex_unlock(&req->gate);
        complete(context, NULL);
        return;
    }

    /* Slow lookup still within its deadline: attempt to charge slow_inflight
     * and hand off completion to the helper thread so the fixed DNS worker is
     * immediately freed for normal lookups. */
    keel_os_mutex_lock(&pool->gate);
    kova_pal_dns_reclaim_interrupted_locked(pool, now);
    bool can_handoff = false;
    if (req->quota_state == REQ_QUOTA_ACTIVE) {
        if (pool->slow_inflight < pool->max_slow_inflight) {
            pool->slow_inflight++;
            req->slow_charged = true;
            can_handoff = true;
        } else {
            kova_pal_dns_mark_abandoned_locked(pool, req);
        }
    } else if (req->quota_state == REQ_QUOTA_RELEASED) {
        can_handoff = true;
    }
    keel_os_mutex_unlock(&pool->gate);

    if (!can_handoff) {
        req->discarded = true;
        keel_os_mutex_unlock(&req->gate);
        complete(context, NULL);
        return;
    }

    req->handed_off = true;
    keel_os_mutex_unlock(&req->gate);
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

int64_t kova_pal_net_open_for_owner(kova_resource_group_t *owner, const struct addrinfo *addr,
                                    bool udp, int64_t listener, uint64_t *issued) {
    if (issued)
        *issued = 0;
    int64_t failure = addr ? -1 : -5;
    if (addr && !kova_pal_net_address(addr, NULL))
        return failure;
    void *pending;
    if (!kova_fd_prepare_for_owner(owner, &pending))
        return failure;
    keel_socket_t fd = addr ? socket(addr->ai_family, udp ? SOCK_DGRAM : SOCK_STREAM, addr->ai_protocol)
                            : accept((keel_socket_t)listener, NULL, NULL);
    if (fd == KEEL_INVALID_SOCKET) {
        int error = socket_error();
        return kova_fd_publish(pending, error == KOVA_ACCEPT_ABORTED || socket_would_block(error) ||
                                                socket_interrupted(error)
                                            ? -1
                                            : failure);
    }
    if (socket_nonblocking(fd) && socket_disable_sigpipe(fd) &&
        (udp || socket_set_option(fd, IPPROTO_TCP, TCP_NODELAY)))
        return kova_fd_publish_gen(pending, (int64_t)fd, issued);
    socket_close_native(fd);
    return kova_fd_publish(pending, failure);
}

int64_t kova_pal_net_open_gen(const struct addrinfo *addr, bool udp, int64_t listener, uint64_t *issued) {
    kova_resource_group_t *g;
    if (kova_rg_current_checked(&g))
        return addr ? -1 : -5;
    return kova_pal_net_open_for_owner(g, addr, udp, listener, issued);
}

int64_t kova_pal_net_open(const struct addrinfo *addr, bool udp, int64_t listener) {
    return kova_pal_net_open_gen(addr, udp, listener, NULL);
}

bool kova_pal_net_bind(int64_t handle, const struct addrinfo* addr, bool udp, uint64_t issued) {
    keel_socket_t fd = (keel_socket_t)handle;
    bool ok = socket_set_option(fd, SOL_SOCKET, KOVA_BIND_OPTION) &&
           (addr->ai_family != AF_INET6 || socket_set_option(fd, IPPROTO_IPV6, IPV6_V6ONLY)) &&
           bind(fd, addr->ai_addr, (keel_socklen_t)addr->ai_addrlen) == 0 &&
           (udp || listen(fd, SOMAXCONN) == 0);
    if (ok)
        kova_fd_handoff(handle, issued);
    return ok;
}

bool kova_pal_net_connect(int64_t fd, const struct addrinfo* addr, uint64_t issued) {
    if (!socket_connect((keel_socket_t)fd, addr->ai_addr, (keel_socklen_t)addr->ai_addrlen))
        return false;
    kova_fd_handoff(fd, issued);
    return true;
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

int64_t kova_pal_net_send(int64_t fd, const char *data, int32_t length, const struct addrinfo *addr) {
    for (;;) {
        if (keel_cancel_is_canceled(keel_cancel_current()))
            return -1;
        void *io;
        int32_t grant = length;
        int status = kova_io_begin(fd, &grant, addr != NULL, &io);
        if (status)
            return status;
        int64_t n = addr ? sendto((keel_socket_t)fd, data, grant, KEEL_SEND_FLAGS, addr->ai_addr,
                                  (keel_socklen_t)addr->ai_addrlen)
                         : send((keel_socket_t)fd, data, grant, KEEL_SEND_FLAGS);
        int error = n < 0 ? socket_error() : 0;
        kova_io_end(io, n);
        if (n >= 0)
            return n;
        if (!socket_retry((keel_socket_t)fd, KEEL_REACTOR_WRITE, error))
            return -1;
    }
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

// Only transfer_result maps native errors to HTTP/DNS pending. A -6
// admission result carries a refill deadline, independent of readiness.
int64_t kova_pal_http_recv(int64_t fd, char *data, int32_t size) {
    void *io;
    int rc = kova_io_begin(fd, &size, false, &io);
    if (rc)
        return rc;
    return kova_io_end(io, transfer_result(recv((keel_socket_t)fd, data, size, KOVA_RECV_FLAGS)));
}

static int64_t http_sendv_once(int64_t fd, const char *head, int32_t head_size, const char *body,
                               int32_t body_size) {
    if (!head_size)
        return transfer_result(send((keel_socket_t)fd, body, body_size, KEEL_SEND_FLAGS));
    if (!body_size)
        return transfer_result(send((keel_socket_t)fd, head, head_size, KEEL_SEND_FLAGS));
#if defined(_WIN32)
    WSABUF parts[] = {{(ULONG)head_size, (char *)head}, {(ULONG)body_size, (char *)body}};
    DWORD sent;
    return transfer_result(WSASend((SOCKET)fd, parts, 2, &sent, 0, NULL, NULL) == 0 ? sent : -INT64_C(1));
#else
    struct iovec parts[] = {{(void *)head, (size_t)head_size}, {(void *)body, (size_t)body_size}};
    struct msghdr message = {.msg_iov = parts, .msg_iovlen = 2};
    return transfer_result(sendmsg((keel_socket_t)fd, &message, KEEL_SEND_FLAGS));
#endif
}

int64_t kova_pal_http_sendv(int64_t fd, const char *head, int32_t head_size, const char *body,
                            int32_t body_size) {
    if (head_size < 0 || body_size < 0)
        return KOVA_SOCKET_FAILED;
    int32_t grant = body_size > INT32_MAX - head_size ? INT32_MAX : head_size + body_size;
    void *io;
    int rc = kova_io_begin(fd, &grant, false, &io);
    if (rc)
        return rc;
    if (io) {
        if (head_size > grant)
            head_size = grant;
        body_size = grant - head_size;
    }
    return kova_io_end(io, http_sendv_once(fd, head, head_size, body, body_size));
}

/* ---- KOV-2179: Thin C99 PAL helpers for pure Kova async DNS resolver ---- */

#define KOVA_AI_SYNTHETIC_MAGIC 0x4B4F5641

typedef struct {
    struct addrinfo ai;
    struct sockaddr_storage ss;
} kova_pal_dns_addr_node_t;

bool kova_pal_dns_is_windows(void) {
#if defined(_WIN32)
    return true;
#else
    return false;
#endif
}

static bool fill_dns_sockaddr(int32_t family, const uint8_t* addr, uint16_t port,
                              struct sockaddr_storage* ss, keel_socklen_t* out_len) {
    if (!addr || !ss || !out_len) return false;
    memset(ss, 0, sizeof(*ss));
    if (family == 4) {
        struct sockaddr_in* v4 = (struct sockaddr_in*)ss;
        v4->sin_family = AF_INET;
        v4->sin_port = htons(port);
        memcpy(&v4->sin_addr, addr, 4);
        *out_len = (keel_socklen_t)sizeof(*v4);
        return true;
    }
    if (family == 6) {
        struct sockaddr_in6* v6 = (struct sockaddr_in6*)ss;
        v6->sin6_family = AF_INET6;
        v6->sin6_port = htons(port);
        memcpy(&v6->sin6_addr, addr, 16);
        *out_len = (keel_socklen_t)sizeof(*v6);
        return true;
    }
    return false;
}

int64_t kova_pal_dns_socket(int32_t family, bool tcp) {
    int af = (family == 4) ? AF_INET : (family == 6) ? AF_INET6 : 0;
    if (af == 0)
        return -1;
    void *pending;
    if (!kova_fd_prepare(&pending))
        return -1;
    keel_socket_t fd = socket_create_nonblocking(af, tcp ? SOCK_STREAM : SOCK_DGRAM, 0);
    if (fd == KEEL_INVALID_SOCKET)
        return kova_fd_publish(pending, -1);
    if (!socket_disable_sigpipe(fd) || (tcp && !socket_set_option(fd, IPPROTO_TCP, TCP_NODELAY))) {
        socket_close_native(fd);
        return kova_fd_publish(pending, -1);
    }
    uint64_t issued;
    int64_t handle = kova_fd_publish_gen(pending, (int64_t)fd, &issued);
    kova_fd_handoff(handle, issued);
    return handle;
}

int64_t kova_pal_dns_sendto(int64_t fd, int32_t family, const uint8_t *addr, uint16_t port,
                            const uint8_t *data, int32_t len) {
    if (fd < 0 || !data || len <= 0)
        return -1;
    struct sockaddr_storage ss;
    keel_socklen_t slen = 0;
    if (!fill_dns_sockaddr(family, addr, port, &ss, &slen))
        return -1;
    void *io;
    int rc = kova_io_begin(fd, &len, true, &io);
    if (rc)
        return rc;
    return kova_io_end(io, transfer_result(sendto((keel_socket_t)fd, (const char *)data, len, KEEL_SEND_FLAGS,
                                                  (const struct sockaddr *)&ss, slen)));
}

extern int64_t kova_pal_packet_recv(int64_t, char *, int32_t, bool, struct sockaddr *, keel_socklen_t *);
/* Returns >= 0 length, -2 would_block, -3 interrupted, -4 mismatch, -6 credit, -1 error. */
int64_t kova_pal_dns_recvfrom(int64_t fd, int32_t family, const uint8_t *expect_addr, uint16_t expect_port,
                              uint8_t *out, int32_t max_len) {
    if (fd < 0 || !expect_addr || !out || max_len <= 0)
        return -1;
    struct sockaddr_storage src;
    memset(&src, 0, sizeof(src));
    keel_socklen_t srclen = (keel_socklen_t)sizeof(src);
    int64_t count = kova_pal_packet_recv(fd, (char *)out, max_len, false,
                                         (struct sockaddr *)&src, &srclen);
    if (count < 0)
        return count == -3 ? KOVA_SOCKET_PENDING : count == -2 ? KOVA_SOCKET_INTERRUPTED : count;
    if (family == 4) {
        if (src.ss_family != AF_INET || srclen < (keel_socklen_t)sizeof(struct sockaddr_in)) {
            return -4;
        }
        const struct sockaddr_in* v4 = (const struct sockaddr_in*)&src;
        if (ntohs(v4->sin_port) != expect_port || memcmp(&v4->sin_addr, expect_addr, 4) != 0) {
            return -4;
        }
        return count;
    }
    if (family == 6) {
        if (src.ss_family != AF_INET6 || srclen < (keel_socklen_t)sizeof(struct sockaddr_in6)) {
            return -4;
        }
        const struct sockaddr_in6* v6 = (const struct sockaddr_in6*)&src;
        if (ntohs(v6->sin6_port) != expect_port || memcmp(&v6->sin6_addr, expect_addr, 16) != 0) {
            return -4;
        }
        return count;
    }
    return -1;
}

int32_t kova_pal_dns_connect(int64_t fd, int32_t family, const uint8_t* addr, uint16_t port) {
    if (fd < 0) return -1;
    struct sockaddr_storage ss;
    keel_socklen_t slen = 0;
    if (!fill_dns_sockaddr(family, addr, port, &ss, &slen)) return -1;
    if (connect((keel_socket_t)fd, (const struct sockaddr*)&ss, slen) == 0) return 0;
    int err = socket_error();
    if (socket_connecting(err) || socket_would_block(err)) return KOVA_SOCKET_PENDING;
    return socket_interrupted(err) ? KOVA_SOCKET_INTERRUPTED : KOVA_SOCKET_FAILED;
}

bool kova_pal_dns_connected(int64_t fd) {
    if (fd < 0) return false;
    int err = 0;
    keel_socklen_t len = (keel_socklen_t)sizeof(err);
    return getsockopt((keel_socket_t)fd, SOL_SOCKET, SO_ERROR, (char *)&err, &len) == 0 && err == 0;
}

int64_t kova_pal_dns_send(int64_t fd, const uint8_t *data, int32_t len) {
    if (fd < 0 || !data || len <= 0)
        return -1;
    void *io;
    int rc = kova_io_begin(fd, &len, false, &io);
    if (rc)
        return rc;
    return kova_io_end(io,
                       transfer_result(send((keel_socket_t)fd, (const char *)data, len, KEEL_SEND_FLAGS)));
}

int64_t kova_pal_dns_recv(int64_t fd, uint8_t *out, int32_t max_len) {
    if (fd < 0 || !out || max_len <= 0)
        return -1;
    return kova_pal_http_recv(fd, (char *)out, max_len);
}

void kova_pal_dns_close(int64_t fd) {
    if (fd < 0) return;
    keel_reactor_t* reactor = keel_default_reactor();
    if (reactor) {
        (void)keel_reactor_close_fd(reactor, (intptr_t)fd);
    } else {
        (void)kova_pal_socket_close(fd);
    }
}

struct addrinfo* kova_pal_net_addr_make(int32_t family, const uint8_t* bytes,
                                        uint16_t port, bool udp) {
    kova_pal_dns_addr_node_t* node = (kova_pal_dns_addr_node_t*)calloc(1, sizeof(*node));
    if (!node) return NULL;
    keel_socklen_t slen = 0;
    if (!fill_dns_sockaddr(family, bytes, port, &node->ss, &slen)) {
        free(node);
        return NULL;
    }
    node->ai.ai_flags = KOVA_AI_SYNTHETIC_MAGIC;
    node->ai.ai_family = (family == 4) ? AF_INET : AF_INET6;
    node->ai.ai_socktype = udp ? SOCK_DGRAM : SOCK_STREAM;
    node->ai.ai_protocol = udp ? IPPROTO_UDP : IPPROTO_TCP;
    node->ai.ai_addrlen = (keel_socklen_t)slen;
    node->ai.ai_addr = (struct sockaddr*)&node->ss;
    node->ai.ai_canonname = NULL;
    node->ai.ai_next = NULL;
    return &node->ai;
}

void kova_pal_net_addr_link(struct addrinfo* tail, struct addrinfo* next) {
    if (tail) tail->ai_next = next;
}

void kova_pal_net_addr_free(struct addrinfo* list) {
    if (!list) return;
    if (list->ai_flags == KOVA_AI_SYNTHETIC_MAGIC) {
        struct addrinfo* cur = list;
        while (cur) {
            struct addrinfo* next = cur->ai_next;
            free(cur);
            cur = next;
        }
        return;
    }
    freeaddrinfo(list);
}

bool kova_pal_dns_format_ip(int32_t family, const uint8_t* bytes, char* out, int32_t cap) {
    if (!bytes || !out || cap <= 0) return false;
#if defined(_WIN32)
    int af = (family == 4) ? AF_INET : (family == 6) ? AF_INET6 : 0;
    if (af == 0) return false;
    return InetNtopA(af, bytes, out, (size_t)cap) != NULL;
#else
    int af = (family == 4) ? AF_INET : (family == 6) ? AF_INET6 : 0;
    if (af == 0) return false;
    return inet_ntop(af, bytes, out, (socklen_t)cap) != NULL;
#endif
}

#define KOVA_DNS_CFG_CACHE_SLOTS 3
#define KOVA_DNS_CFG_TTL_NS UINT64_C(5000000000)
#define KOVA_DNS_CFG_WORKERS 2
#define KOVA_DNS_CFG_QUEUE_CAP 16

typedef struct kova_pal_dns_read_job {
    struct kova_pal_dns_read_job* next;
    keel_completion_t done;
    _Atomic uint32_t refs;
    bool update_cache;
    bool is_refresh;
    int slot_idx;
    char path[256];
    uint8_t* buf;
    size_t cap;
    int64_t got;
} kova_pal_dns_read_job_t;

typedef struct {
    char path[64];
    uint8_t* data;
    size_t len;
    uint64_t expires_ns;
    bool initialized;
    bool valid;
    bool refresh_in_flight;
    kova_pal_dns_read_job_t* inflight_job;
} kova_pal_dns_cfg_entry_t;

typedef struct {
    keel_os_mutex_t gate;
    keel_os_cond_t work_ready;
    kova_pal_dns_cfg_entry_t slots[KOVA_DNS_CFG_CACHE_SLOTS];
    kova_pal_dns_read_job_t* queue_head;
    kova_pal_dns_read_job_t* queue_tail;
    size_t queue_len;
    size_t started_workers;
} kova_pal_dns_cfg_cache_t;

static int64_t dns_clamp_deadline_i64(uint64_t deadline_ns) {
    return deadline_ns > (uint64_t)INT64_MAX ? INT64_MAX : (int64_t)deadline_ns;
}

static void dns_read_job_release(kova_pal_dns_read_job_t* job) {
    if (atomic_fetch_sub_explicit(&job->refs, 1, memory_order_acq_rel) == 1) {
        free(job->buf);
        free(job);
    }
}

static kova_pal_dns_cfg_cache_t* kova_pal_dns_cfg_cache(void) {
    static _Atomic uintptr_t cell;
    uintptr_t state = atomic_load_explicit(&cell, memory_order_acquire);
    uintptr_t expected = 0;
    if (state == 0 && atomic_compare_exchange_strong_explicit(
            &cell, &expected, (uintptr_t)KOVA_DNS_POOL_INITIALIZING,
            memory_order_acq_rel, memory_order_acquire)) {
        kova_pal_dns_cfg_cache_t* cache =
            (kova_pal_dns_cfg_cache_t*)calloc(1, sizeof(*cache));
        if (cache) {
            if (keel_os_mutex_init(&cache->gate)) {
                if (keel_os_cond_init(&cache->work_ready)) {
                    atomic_store_explicit(&cell, (uintptr_t)cache, memory_order_release);
                    return cache;
                }
                keel_os_mutex_destroy(&cache->gate);
            }
            free(cache);
        }
        atomic_store_explicit(&cell, (uintptr_t)KOVA_DNS_POOL_FAILED, memory_order_release);
        return NULL;
    }
    while (state <= (uintptr_t)KOVA_DNS_POOL_INITIALIZING) {
        keel_wait_spin_yield();
        state = atomic_load_explicit(&cell, memory_order_acquire);
    }
    return state == (uintptr_t)KOVA_DNS_POOL_FAILED ? NULL : (kova_pal_dns_cfg_cache_t*)state;
}

static bool dns_is_cacheable_cfg_path(const char* path) {
    return strcmp(path, "/etc/resolv.conf") == 0 ||
           strcmp(path, "/etc/hosts") == 0 ||
           strcmp(path, "/etc/nsswitch.conf") == 0;
}

static int64_t dns_read_file_uncached(const char* path, uint8_t* out, size_t max_bytes) {
    FILE* f = fopen(path, "rb");
    if (!f) return -1;
    size_t total = 0;
    size_t limit = max_bytes - 1;
    while (total < limit) {
        size_t got = fread(out + total, 1, limit - total, f);
        total += got;
        if (got == 0) break;
    }
    fclose(f);
    out[total] = 0;
    return (int64_t)total;
}

static void dns_cfg_worker_entry(void* raw) {
    kova_pal_dns_cfg_cache_t* cache = (kova_pal_dns_cfg_cache_t*)raw;
    for (;;) {
        keel_os_mutex_lock(&cache->gate);
        while (!cache->queue_head) {
            (void)keel_os_cond_wait(&cache->work_ready, &cache->gate, 0);
        }
        kova_pal_dns_read_job_t* job = cache->queue_head;
        cache->queue_head = job->next;
        if (!cache->queue_head) cache->queue_tail = NULL;
        job->next = NULL;
        cache->queue_len--;
        keel_os_mutex_unlock(&cache->gate);

        int64_t got = dns_read_file_uncached(job->path, job->buf, job->cap);
        job->got = got;

        uint8_t* copy = NULL;
        bool copy_ok = true;
        if (job->update_cache && got >= 0) {
            copy = (uint8_t*)malloc((size_t)got + 1);
            if (copy) {
                if (got > 0) memcpy(copy, job->buf, (size_t)got);
                copy[got] = 0;
            } else {
                copy_ok = false;
            }
        }
        uint64_t expires = kova_pal_dns_add_sat(keel_monotonic_now_ns(), KOVA_DNS_CFG_TTL_NS);

        keel_os_mutex_lock(&cache->gate);
        if (job->slot_idx >= 0 && job->slot_idx < KOVA_DNS_CFG_CACHE_SLOTS) {
            kova_pal_dns_cfg_entry_t* e = &cache->slots[job->slot_idx];
            if (job->update_cache && copy_ok) {
                free(e->data);
                size_t plen = strlen(job->path);
                if (plen < sizeof(e->path)) memcpy(e->path, job->path, plen + 1);
                if (got >= 0) {
                    e->data = copy;
                    e->len = (size_t)got;
                    e->valid = true;
                    copy = NULL;
                } else {
                    e->data = NULL;
                    e->len = 0;
                    e->valid = false;
                }
                e->expires_ns = expires;
                e->initialized = true;
            }
            if (e->inflight_job == job) {
                e->inflight_job = NULL;
            }
            if (job->is_refresh) {
                e->refresh_in_flight = false;
            }
        }
        keel_os_mutex_unlock(&cache->gate);
        free(copy);

        keel_completion_complete(&job->done);
        dns_read_job_release(job);
    }
}

static bool dns_cfg_enqueue_locked(kova_pal_dns_cfg_cache_t* cache, kova_pal_dns_read_job_t* job) {
    if (cache->queue_len >= KOVA_DNS_CFG_QUEUE_CAP) return false;
    if (cache->started_workers < KOVA_DNS_CFG_WORKERS) {
        keel_os_thread_t th;
        cache->started_workers++;
        if (keel_os_thread_start(&th, dns_cfg_worker_entry, cache)) {
            keel_os_thread_detach(th);
        } else {
            cache->started_workers--;
            if (cache->started_workers == 0) return false;
        }
    }
    job->next = NULL;
    if (cache->queue_tail) {
        cache->queue_tail->next = job;
    } else {
        cache->queue_head = job;
    }
    cache->queue_tail = job;
    cache->queue_len++;
    keel_os_cond_signal(&cache->work_ready);
    return true;
}

static kova_pal_dns_read_job_t* dns_read_job_alloc(const char* path, size_t max_bytes,
                                                   uint32_t refs, bool update_cache,
                                                   bool is_refresh, int slot_idx) {
    size_t plen = strlen(path);
    if (plen >= sizeof(((kova_pal_dns_read_job_t*)0)->path)) return NULL;
    kova_pal_dns_read_job_t* job = (kova_pal_dns_read_job_t*)calloc(1, sizeof(*job));
    if (!job) return NULL;
    job->buf = (uint8_t*)calloc(1, max_bytes);
    if (!job->buf) {
        free(job);
        return NULL;
    }
    keel_completion_init(&job->done);
    atomic_init(&job->refs, refs);
    job->update_cache = update_cache;
    job->is_refresh = is_refresh;
    job->slot_idx = slot_idx;
    job->cap = max_bytes;
    job->got = -1;
    memcpy(job->path, path, plen + 1);
    return job;
}

/* Returns >= 0 bytes read, -1 file missing/error, -2 canceled, deadline expired, or pool busy.
 * Fresh cache hits return immediately with 0 syscalls.
 * Stale cache hits return the existing snapshot immediately and coalesce a single
 * bounded off-worker refresh. Cold misses coalesce per slot on the bounded worker pool. */
int64_t kova_pal_dns_read_file_async(const char* path, uint8_t* out, size_t max_bytes,
                                     uint64_t deadline_ns, keel_cancel_state_t* cancel) {
    if (!path || !out || max_bytes < 2) return -1;
    if ((cancel && keel_cancel_is_canceled(cancel)) ||
        (deadline_ns != 0 && keel_monotonic_now_ns() >= deadline_ns)) {
        return -2;
    }

    kova_pal_dns_cfg_cache_t* cache = kova_pal_dns_cfg_cache();
    if (!cache) return -2;

    const char* no_cache = getenv("KOVA_DNS_NO_CACHE");
    bool use_cache = dns_is_cacheable_cfg_path(path) &&
                     !(no_cache && no_cache[0] == '1' && no_cache[1] == '\0');
    kova_pal_dns_read_job_t* wait_job = NULL;

    keel_os_mutex_lock(&cache->gate);
    int slot_idx = -1;
    if (use_cache) {
        for (int i = 0; i < KOVA_DNS_CFG_CACHE_SLOTS; ++i) {
            if (cache->slots[i].path[0] && strcmp(cache->slots[i].path, path) == 0) {
                slot_idx = i;
                break;
            }
            if (slot_idx < 0 && !cache->slots[i].path[0]) {
                slot_idx = i;
            }
        }
        if (slot_idx >= 0) {
            kova_pal_dns_cfg_entry_t* e = &cache->slots[slot_idx];
            if (!e->path[0]) {
                size_t plen = strlen(path);
                if (plen < sizeof(e->path)) memcpy(e->path, path, plen + 1);
            }
            if (e->initialized && strcmp(e->path, path) == 0) {
                uint64_t now = keel_monotonic_now_ns();
                int64_t ret = -1;
                if (e->valid) {
                    size_t copy_len = e->len < (max_bytes - 1) ? e->len : (max_bytes - 1);
                    if (copy_len > 0 && e->data) memcpy(out, e->data, copy_len);
                    out[copy_len] = 0;
                    ret = (int64_t)copy_len;
                }
                if (now >= e->expires_ns && !e->refresh_in_flight) {
                    kova_pal_dns_read_job_t* rjob =
                        dns_read_job_alloc(path, 65536, 1, true, true, slot_idx);
                    if (rjob) {
                        if (dns_cfg_enqueue_locked(cache, rjob)) {
                            e->refresh_in_flight = true;
                        } else {
                            free(rjob->buf);
                            free(rjob);
                        }
                    }
                }
                keel_os_mutex_unlock(&cache->gate);
                return ret;
            }
            /* Coalesce concurrent cold reads for the same cache slot. */
            if (e->inflight_job) {
                wait_job = e->inflight_job;
                atomic_fetch_add_explicit(&wait_job->refs, 1, memory_order_relaxed);
            } else {
                kova_pal_dns_read_job_t* job =
                    dns_read_job_alloc(path, 65536, 2, true, false, slot_idx);
                if (!job || !dns_cfg_enqueue_locked(cache, job)) {
                    if (job) {
                        free(job->buf);
                        free(job);
                    }
                    keel_os_mutex_unlock(&cache->gate);
                    return -2;
                }
                e->inflight_job = job;
                wait_job = job;
            }
        }
    }
    if (!wait_job) {
        kova_pal_dns_read_job_t* job =
            dns_read_job_alloc(path, max_bytes, 2, false, false, -1);
        if (!job || !dns_cfg_enqueue_locked(cache, job)) {
            if (job) {
                free(job->buf);
                free(job);
            }
            keel_os_mutex_unlock(&cache->gate);
            return -2;
        }
        wait_job = job;
    }
    keel_os_mutex_unlock(&cache->gate);

    int64_t wait_dl = dns_clamp_deadline_i64(deadline_ns);
    keel_wait_status_t ws = keel_completion_wait(&wait_job->done, cancel, wait_dl);
    int64_t result = -2;
    if ((int32_t)ws == 1) {
        result = wait_job->got;
        if (result >= 0) {
            size_t copy_len = (size_t)result < (max_bytes - 1) ? (size_t)result : (max_bytes - 1);
            if (copy_len > 0) memcpy(out, wait_job->buf, copy_len);
            out[copy_len] = 0;
            result = (int64_t)copy_len;
        }
    }
    dns_read_job_release(wait_job);
    return result;
}

int64_t kova_pal_dns_read_file(const char* path, uint8_t* out, size_t max_bytes) {
    return kova_pal_dns_read_file_async(path, out, max_bytes, 0, NULL);
}
#endif
