#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif

#include "keel/runtime/rt_net_public.h"
#include "keel/runtime/rt_collections.h"
#include "keel/runtime/rt_internal.h"
#include "rt_socket_internal.h"

#include <limits.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#include <ws2tcpip.h>
#define EGRESS_INET_PTON InetPtonA
#else
#include <arpa/inet.h>
#include <netdb.h>
#include <netinet/tcp.h>
#define EGRESS_INET_PTON inet_pton
#endif

enum { EGRESS_DNS_CAPACITY = 254 };

typedef enum {
    EGRESS_NAME,
    EGRESS_SUFFIX,
    EGRESS_IP,
    EGRESS_LOCALHOST,
} egress_rule_kind_t;

typedef struct {
    int family;
    uint8_t bytes[16];
} egress_address_t;

typedef struct keel_net_egress_rule {
    egress_rule_kind_t kind;
    uint16_t port;
    unsigned prefix;
    egress_address_t address;
    char name[EGRESS_DNS_CAPACITY];
} egress_rule_t;

static bool egress_parse_address(const char* text, egress_address_t* address) {
    if (EGRESS_INET_PTON(AF_INET, text, address->bytes) == 1) address->family = AF_INET;
    else if (EGRESS_INET_PTON(AF_INET6, text, address->bytes) == 1) address->family = AF_INET6;
    else return false;
    return true;
}

static bool egress_normalize_name(const char* host, char name[EGRESS_DNS_CAPACITY]) {
    size_t len = 0;
    while (len <= EGRESS_DNS_CAPACITY && host[len]) ++len;
    if (len > EGRESS_DNS_CAPACITY) return false;
    if (len && host[len - 1] == '.') --len;
    if (!len || len >= EGRESS_DNS_CAPACITY) return false;
    size_t label = 0;
    for (size_t i = 0; i < len; ++i) {
        char c = host[i];
        if (c >= 'A' && c <= 'Z') c += 'a' - 'A';
        if (c == '.') {
            if (!label || name[i - 1] == '-') return false;
            label = 0;
        } else {
            if (!((c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || (c == '-' && label))) return false;
            if (++label > 63) return false;
        }
        name[i] = c;
    }
    if (!label || name[len - 1] == '-') return false;
    name[len] = '\0';
    return true;
}

static bool egress_decimal(const char* text, unsigned max, unsigned* out) {
    if (!*text) return false;
    unsigned value = 0;
    for (; *text; ++text) {
        if (*text < '0' || *text > '9') return false;
        value = value * 10 + (unsigned)(*text - '0');
        if (value > max) return false;
    }
    *out = value;
    return true;
}

static bool egress_parse_rule(const char* text, egress_rule_t* rule) {
    if (!text || !*text) return false;
    const char* end = text + strlen(text);
    const char* port = NULL;
    bool bracketed = *text == '[';
    if (bracketed) {
        end = strchr(++text, ']');
        if (!end || (end[1] && end[1] != ':')) return false;
        if (end[1] == ':') port = end + 2;
    } else {
        const char* colon = strchr(text, ':');
        if (colon && !strchr(colon + 1, ':')) {
            end = colon;
            port = colon + 1;
        }
    }
    if (port) {
        unsigned value;
        if (!egress_decimal(port, UINT16_MAX, &value) || !value) return false;
        rule->port = (uint16_t)value;
    }
    char host[EGRESS_DNS_CAPACITY + 1];
    size_t length = (size_t)(end - text);
    if (!length || length >= sizeof(host)) return false;
    memcpy(host, text, length);
    host[length] = '\0';

    char* cidr = strchr(host, '/');
    if (cidr) *cidr++ = '\0';
    if (egress_parse_address(host, &rule->address)) {
        if (bracketed && rule->address.family != AF_INET6) return false;
        rule->kind = EGRESS_IP;
        rule->prefix = rule->address.family == AF_INET ? 32 : 128;
        return !cidr || egress_decimal(cidr, rule->prefix, &rule->prefix);
    }
    if (cidr || bracketed) return false;
    bool wildcard = host[0] == '*' && host[1] == '.';
    if (!egress_normalize_name(host + (wildcard ? 2 : 0), rule->name)) return false;
    if (wildcard) rule->kind = EGRESS_SUFFIX;
    else rule->kind = strcmp(rule->name, "localhost") == 0 ? EGRESS_LOCALHOST : EGRESS_NAME;
    return true;
}

static void egress_dispose(keel_scoped_slot_t* slot) {
    keel_net_egress_policy_t* policy = (keel_net_egress_policy_t*)slot;
    free(policy->rules);
}

bool keel_net_egress_push_allowlist(keel_net_egress_policy_t* policy,
                                   const char* const* entries, size_t count) {
    if (!policy || (count && !entries) || count > SIZE_MAX / sizeof(egress_rule_t)) return false;
    const keel_net_egress_policy_t* outer = keel_scoped_slot_current(KEEL_SCOPED_SLOT_NET_EGRESS);
    if (count && !outer && !keel_cap_require(KEEL_CAP_NET_EGRESS | KEEL_CAP_UNRESTRICTED_EGRESS))
        return false;
    for (const keel_net_egress_policy_t* scope = outer; scope; scope = scope->outer) {
        if (scope == policy) return false;
    }
    egress_rule_t* rules = count ? calloc(count, sizeof(*rules)) : NULL;
    if (count && !rules) return false;
    for (size_t i = 0; i < count; ++i) {
        if (!egress_parse_rule(entries[i], &rules[i])) {
            free(rules);
            return false;
        }
    }
    policy->rules = rules;
    policy->count = count;
    policy->outer = outer;
    keel_scoped_slot_push(&policy->slot, KEEL_SCOPED_SLOT_NET_EGRESS, policy, egress_dispose);
    return true;
}

void keel_net_egress_pop(keel_net_egress_policy_t* policy) {
    keel_scoped_slot_pop(&policy->slot);
}

static const uint8_t* egress_ipv4(const egress_address_t* address) {
    static const uint8_t mapped_prefix[12] = {0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 255, 255};
    if (address->family == AF_INET) return address->bytes;
    return memcmp(address->bytes, mapped_prefix, sizeof(mapped_prefix)) == 0 ? address->bytes + 12 : NULL;
}

static bool egress_prefix_matches(const egress_rule_t* rule, const egress_address_t* address) {
    const uint8_t* bytes = address->bytes;
    if (rule->address.family == AF_INET) {
        bytes = egress_ipv4(address);
        if (!bytes) return false;
    } else if (address->family != AF_INET6) return false;
    unsigned whole = rule->prefix / 8;
    unsigned bits = rule->prefix % 8;
    return memcmp(rule->address.bytes, bytes, whole) == 0 &&
        (!bits || ((rule->address.bytes[whole] ^ bytes[whole]) >> (8 - bits)) == 0);
}

static bool egress_is_loopback(const egress_address_t* address) {
    static const uint8_t ipv6_loopback[16] = {0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1};
    const uint8_t* v4 = egress_ipv4(address);
    return v4 ? v4[0] == 127 : memcmp(address->bytes, ipv6_loopback, sizeof(ipv6_loopback)) == 0;
}

static bool egress_rule_matches(const egress_rule_t* rule, const char* name, int64_t port,
                                const egress_address_t* address, bool unresolved) {
    if (rule->port && rule->port != port) return false;
    switch (rule->kind) {
    case EGRESS_IP:
        return address ? egress_prefix_matches(rule, address) : unresolved;
    case EGRESS_LOCALHOST:
        return address ? egress_is_loopback(address) : name && strcmp(name, "localhost") == 0;
    case EGRESS_NAME:
        return name && strcmp(name, rule->name) == 0;
    case EGRESS_SUFFIX:
        if (name) {
            size_t length = strlen(name), suffix = strlen(rule->name);
            return length > suffix + 1 && name[length - suffix - 1] == '.' &&
                strcmp(name + length - suffix, rule->name) == 0;
        }
        return false;
    }
    return false;
}

static bool egress_check(const char* host, int64_t port, const struct addrinfo* resolved, bool resolving) {
    if (!host || !*host || port < 0 || port > UINT16_MAX) return false;
    keel_attenuation_cap_t cap = keel_cap_current();
    if (!(cap.mask & KEEL_CAP_NET_EGRESS)) return false;
    const keel_net_egress_policy_t* policy = keel_scoped_slot_current(KEEL_SCOPED_SLOT_NET_EGRESS);
    if (!policy) return (cap.mask & KEEL_CAP_UNRESTRICTED_EGRESS) != 0;

    egress_address_t literal = {0}, endpoint = {0};
    bool numeric = egress_parse_address(host, &literal);
    char normalized[EGRESS_DNS_CAPACITY];
    const char* name = !numeric && egress_normalize_name(host, normalized) ? normalized : NULL;
    const egress_address_t* address = numeric ? &literal : NULL;
    if (resolved) {
        endpoint.family = resolved->ai_family;
        if (endpoint.family == AF_INET) {
            memcpy(endpoint.bytes, &((const struct sockaddr_in*)resolved->ai_addr)->sin_addr, 4);
        } else if (endpoint.family == AF_INET6) {
            memcpy(endpoint.bytes, &((const struct sockaddr_in6*)resolved->ai_addr)->sin6_addr, 16);
        } else return false;
        address = &endpoint;
    }
    for (; policy; policy = policy->outer) {
        size_t i = 0;
        while (i < policy->count &&
               !egress_rule_matches(&policy->rules[i], name, port, address, resolving && !address)) ++i;
        if (i == policy->count) return false;
    }
    return true;
}

bool keel_net_egress_check(const char* host, int64_t port) {
    return egress_check(host, port, NULL, false);
}

enum {
    DNS_WORKERS = 4,
    DNS_MAX_WORKERS = 32,
    DNS_QUEUE_CAPACITY = 512,
    DNS_MAX_QUEUE_CAPACITY = 4096,
    DNS_HOST_CAPACITY = 1025,
};

typedef struct dns_job {
    atomic_uint refs;
    atomic_bool abandoned;
    keel_completion_t done;
    char host[DNS_HOST_CAPACITY];
    char service[6];
    int socket_type;
    struct addrinfo* addresses;
} dns_job_t;

static bool dns_started;
static keel_os_mutex_t dns_gate;
static keel_os_cond_t dns_available;
static dns_job_t** dns_queue;
static size_t dns_capacity;
static size_t dns_head;
static size_t dns_count;

static void dns_release(dns_job_t* job) {
    if (atomic_fetch_sub_explicit(&job->refs, 1, memory_order_acq_rel) == 1) {
        if (job->addresses) freeaddrinfo(job->addresses);
        free(job);
    }
}

static struct addrinfo* lookup(const char* host, const char* service, int type, int flags) {
#if !defined(_WIN32) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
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

static void dns_worker(void* unused) {
    (void)unused;
    for (;;) {
        keel_os_mutex_lock(&dns_gate);
        while (!dns_count) keel_os_cond_wait(&dns_available, &dns_gate, 0);
        dns_job_t* job = dns_queue[dns_head];
        dns_queue[dns_head] = NULL;
        dns_head = (dns_head + 1) % dns_capacity;
        --dns_count;
        keel_os_mutex_unlock(&dns_gate);

        if (!atomic_load_explicit(&job->abandoned, memory_order_acquire)) {
            job->addresses = lookup(job->host, job->service, job->socket_type, 0);
        }
        /* Publication happens before the completion latch releases the caller.
         * The worker still owns a reference if the caller has left. */
        keel_completion_complete(&job->done);
        dns_release(job);
    }
}

static unsigned dns_setting(const char* name, unsigned fallback, unsigned maximum) {
    const char* value = getenv(name);
    if (!value) return fallback;
    unsigned number = 0;
    for (; *value; ++value) {
        if (*value < '0' || *value > '9') return fallback;
        number = number * 10 + (unsigned)(*value - '0');
        if (number > maximum) return fallback;
    }
    return number ? number : fallback;
}

static void dns_init(void) {
    /* The process-wide pool reads these settings once on first DNS use. */
    const unsigned workers = dns_setting("KEEL_DNS_WORKERS", DNS_WORKERS, DNS_MAX_WORKERS);
    dns_capacity = dns_setting("KEEL_DNS_QUEUE_CAPACITY", DNS_QUEUE_CAPACITY, DNS_MAX_QUEUE_CAPACITY);
    if (!keel_os_mutex_init(&dns_gate)) return;
    if (!keel_os_cond_init(&dns_available)) {
        keel_os_mutex_destroy(&dns_gate);
        return;
    }
    dns_queue = calloc(dns_capacity, sizeof(*dns_queue));
    for (unsigned i = 0; dns_queue && i < workers; ++i) {
        keel_os_thread_t worker;
        if (!keel_os_thread_start(&worker, dns_worker, NULL)) break;
        keel_os_thread_detach(worker);
        dns_started = true;
    }
    if (!dns_started) {
        free(dns_queue);
        dns_queue = NULL;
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
    return InitOnceExecuteOnce(&dns_once, dns_init_once, NULL, NULL) && dns_started;
}
#else
static pthread_once_t dns_once = PTHREAD_ONCE_INIT;
static bool dns_ready(void) {
    return pthread_once(&dns_once, dns_init) == 0 && dns_started;
}
#endif

static dns_job_t* dns_create_job(const char* host, size_t host_length,
                                 const char* service, int type) {
    dns_job_t* job = calloc(1, sizeof(*job));
    if (!job) return NULL;
    atomic_init(&job->refs, 2); /* Waiter and queue, once admitted. */
    atomic_init(&job->abandoned, false);
    keel_completion_init(&job->done);
    memcpy(job->host, host, host_length + 1);
    memcpy(job->service, service, strlen(service) + 1);
    job->socket_type = type;
    return job;
}

static bool dns_enqueue_locked(dns_job_t* job) {
    if (dns_count == dns_capacity) return false;
    dns_queue[(dns_head + dns_count) % dns_capacity] = job;
    ++dns_count;
    keel_os_cond_signal(&dns_available);
    return true;
}

static struct addrinfo* dns_wait(dns_job_t* job, keel_cancel_state_t* cancel, uint64_t deadline) {
    struct addrinfo* addresses = NULL;
    if (keel_completion_wait(&job->done, cancel, deadline) == KEEL_WAIT_OK) {
        addresses = job->addresses;
        job->addresses = NULL;
    } else {
        atomic_store_explicit(&job->abandoned, true, memory_order_release);
    }
    dns_release(job);
    return addresses;
}

/* Queue a whole test burst before letting workers dequeue anything. Uses
 * the same admission, resolver, and completion paths as resolve(). */
int64_t keel_net_dns_burst_for_test(void) {
    dns_job_t* jobs[256];
    size_t submitted = 0;
    if (!keel_default_reactor() || !dns_ready()) return 0;

    keel_os_mutex_lock(&dns_gate);
    for (; submitted < sizeof(jobs) / sizeof(*jobs); ++submitted) {
        dns_job_t* job = dns_create_job("localhost", sizeof("localhost") - 1, "80", SOCK_STREAM);
        if (!job || !dns_enqueue_locked(job)) {
            free(job);
            break;
        }
        jobs[submitted] = job;
    }
    keel_os_mutex_unlock(&dns_gate);

    int64_t completed = 0;
    const uint64_t deadline = keel_monotonic_now_ns() + UINT64_C(15000000000);
    for (size_t i = 0; i < submitted; ++i) {
        struct addrinfo* addresses = dns_wait(jobs[i], NULL, deadline);
        if (addresses) {
            ++completed;
            freeaddrinfo(addresses);
        }
    }
    return completed;
}

typedef enum {
    RESOLVE_DESTINATION,
    RESOLVE_BIND,
    RESOLVE_OFFLOAD,
} resolve_mode_t;

static struct addrinfo* resolve(const char* host, int64_t port, int type, resolve_mode_t mode) {
    if (!host || !host[0] || port < 0 || port > UINT16_MAX || !keel_default_reactor()) return NULL;
    size_t host_length = 0;
    while (host_length < DNS_HOST_CAPACITY && host[host_length]) ++host_length;
    if (host_length == DNS_HOST_CAPACITY) return NULL;

    keel_cancel_state_t* cancel = keel_cancel_current();
    if (keel_cancel_is_canceled(cancel)) return NULL;
    char service[6];
    snprintf(service, sizeof(service), "%u", (unsigned)port);
    if (mode != RESOLVE_OFFLOAD) {
        struct addrinfo* numeric = lookup(host, service, type, AI_NUMERICHOST);
        if (numeric) return numeric;
    }
    /* Bind DNS needs hostname authority. An IP rule cannot authorize a lookup. */
    if (mode == RESOLVE_BIND && !keel_net_egress_check(host, port)) return NULL;
    if (!dns_ready()) return NULL;

    dns_job_t* job = dns_create_job(host, host_length, service, type);
    if (!job) return NULL;

    keel_os_mutex_lock(&dns_gate);
    bool queued = dns_enqueue_locked(job);
    keel_os_mutex_unlock(&dns_gate);
    if (!queued) {
        free(job);
        return NULL;
    }
    return dns_wait(job, cancel, 0);
}

static bool numeric_address(const struct addrinfo* address, char* text, keel_socklen_t capacity) {
    return (address->ai_family == AF_INET || address->ai_family == AF_INET6) &&
        getnameinfo(address->ai_addr, (keel_socklen_t)address->ai_addrlen,
                    text, capacity, NULL, 0, NI_NUMERICHOST) == 0;
}

const char* keel_net_resolve_host(const char* host, int64_t port) {
    if (!egress_check(host, port, NULL, true)) return "";
    struct addrinfo* addresses = resolve(host, port, SOCK_STREAM, RESOLVE_OFFLOAD);
    if (!addresses) return "";
    size_t capacity = 0;
    char text[DNS_HOST_CAPACITY];
    for (const struct addrinfo* addr = addresses; addr; addr = addr->ai_next) {
        if (egress_check(host, port, addr, false) && numeric_address(addr, text, sizeof(text))) {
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
            if (!egress_check(host, port, addr, false) || !numeric_address(addr, text, sizeof(text))) continue;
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

static keel_socket_t open_socket(const struct addrinfo* address, int type) {
    if (address->ai_family != AF_INET && address->ai_family != AF_INET6) return KEEL_INVALID_SOCKET;
    keel_socket_t fd = socket(address->ai_family, type, address->ai_protocol);
    if (fd == KEEL_INVALID_SOCKET) return fd;
    if (!socket_nonblocking(fd) || !socket_disable_sigpipe(fd)) goto fail;
    if (type == SOCK_STREAM && !socket_set_option(fd, IPPROTO_TCP, TCP_NODELAY)) goto fail;
    return fd;
fail:
    keel_tcp_close((int64_t)fd);
    return KEEL_INVALID_SOCKET;
}

static int64_t bind_socket(const char* host, int64_t port, int type) {
    if (!keel_cap_require(KEEL_CAP_NET_LISTEN)) return -1;
    struct addrinfo* addresses = resolve(host, port, type, RESOLVE_BIND);
    if (!addresses) return -1;
    int64_t result = -1;
    for (const struct addrinfo* addr = addresses; addr; addr = addr->ai_next) {
        keel_socket_t fd = open_socket(addr, type);
        if (fd == KEEL_INVALID_SOCKET) continue;
#if defined(_WIN32)
        /* Winsock SO_REUSEADDR permits another process to hijack this bind. */
        const int bind_option = SO_EXCLUSIVEADDRUSE;
#else
        const int bind_option = SO_REUSEADDR;
#endif
        if (socket_set_option(fd, SOL_SOCKET, bind_option) &&
            (addr->ai_family != AF_INET6 || socket_set_option(fd, IPPROTO_IPV6, IPV6_V6ONLY)) &&
            bind(fd, addr->ai_addr, (keel_socklen_t)addr->ai_addrlen) == 0 &&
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

int64_t keel_tcp_connect_addr(const char* host, int64_t port) {
    if (port <= 0 || !egress_check(host, port, NULL, true)) return -1;
    struct addrinfo* addresses = resolve(host, port, SOCK_STREAM, RESOLVE_DESTINATION);
    if (!addresses) return -1;
    int64_t result = -1;
    for (const struct addrinfo* addr = addresses; addr; addr = addr->ai_next) {
        if (keel_cancel_is_canceled(keel_cancel_current())) break;
        if (!egress_check(host, port, addr, false)) continue;
        keel_socket_t fd = open_socket(addr, SOCK_STREAM);
        if (fd == KEEL_INVALID_SOCKET) continue;
        if (socket_connect(fd, addr->ai_addr, (keel_socklen_t)addr->ai_addrlen)) {
            result = (int64_t)fd;
            break;
        }
        keel_tcp_close((int64_t)fd);
    }
    freeaddrinfo(addresses);
    return result;
}

static bool local_address(int64_t fd, struct sockaddr_storage* address) {
    keel_socklen_t length = sizeof(*address);
    return fd >= 0 && getsockname((keel_socket_t)fd, (struct sockaddr*)address, &length) == 0;
}

int64_t keel_net_local_port(int64_t fd) {
    struct sockaddr_storage address;
    if (!local_address(fd, &address)) return -1;
    if (address.ss_family == AF_INET) return ntohs(((struct sockaddr_in*)&address)->sin_port);
    if (address.ss_family == AF_INET6) return ntohs(((struct sockaddr_in6*)&address)->sin6_port);
    return -1;
}

int64_t keel_udp_send_to_addr(int64_t fd, const char* host, int64_t port,
                              const char* data, int64_t length) {
    if (port <= 0 || !data || length < 0 || length > UINT16_MAX ||
        !egress_check(host, port, NULL, true)) return -1;
    struct sockaddr_storage local;
    if (!local_address(fd, &local)) return -1;
    struct addrinfo* addresses = resolve(host, port, SOCK_DGRAM, RESOLVE_DESTINATION);
    if (!addresses) return -1;
    int64_t count = -1;
    for (const struct addrinfo* addr = addresses; addr; addr = addr->ai_next) {
        if (addr->ai_family != local.ss_family || !egress_check(host, port, addr, false)) continue;
        count = socket_send_once((keel_socket_t)fd, data, (int)length, addr->ai_addr,
                                 (keel_socklen_t)addr->ai_addrlen, true);
        if (count >= 0) break;
    }
    freeaddrinfo(addresses);
    return count;
}

int64_t keel_net_send_buffer(int64_t fd, int64_t buffer) {
    if (fd < 0 || !buffer) return -1;
    int64_t length = keel_bytes_len(buffer);
    if (!length) return 0;
    int count = length > INT_MAX ? INT_MAX : (int)length;
    int64_t result = socket_send_once((keel_socket_t)fd, keel_bytes_data(buffer), count, NULL, 0, true);
    return result > 0 ? result : -1;
}

int64_t keel_net_recv_buffer(int64_t fd, int64_t buffer) {
    if (!buffer || keel_cancel_is_canceled(keel_cancel_current())) return -1;
    int64_t count = keel_tcp_recv_bytes(fd, keel_bytes_data(buffer), keel_bytes_capacity(buffer), 0);
    if (count >= 0) keel_bytes_commit(buffer, count);
    return count;
}


/* S-NetSlow (KOV-1323-ext): Invoked strictly on connection timeout / EOF / ECONNRESET / EADDRNOTAVAIL
 * error slow paths. Zero syscalls on normal send/recv fast paths. */
#if defined(__linux__)
#ifndef SOL_TCP
#define SOL_TCP 6
#endif
#endif

#if defined(__GNUC__) || defined(__clang__)
__attribute__((cold, noinline))
#elif defined(_MSC_VER)
__declspec(noinline)
#endif
int32_t keel_net_capture_tcp_slowpath_info(int64_t fd, uint32_t trigger_kind, int32_t os_errno,
                                           uint64_t conn_idle_ms, uint64_t reuse_count,
                                           int64_t out_info_addr) {
    if (out_info_addr == 0) return -1;
    keel_tcp_slowpath_info_abi_t* out = (keel_tcp_slowpath_info_abi_t*)(intptr_t)out_info_addr;
    memset(out, 0, sizeof(*out));
    out->trigger_kind = trigger_kind;
    out->os_errno = os_errno;
    out->conn_idle_ms = conn_idle_ms;
    out->reuse_count = reuse_count;
    int64_t lp = keel_net_local_port(fd);
    out->local_port = lp > 0 ? (uint32_t)lp : 0u;

#if defined(__linux__)
    if (fd >= 0) {
        struct tcp_info tcpi;
        socklen_t len = (socklen_t)sizeof(tcpi);
        if (getsockopt((int)fd, SOL_TCP, TCP_INFO, &tcpi, &len) == 0) {
            out->tcp_state = (uint32_t)tcpi.tcpi_state;
            out->rtt_us = (uint32_t)tcpi.tcpi_rtt;
            out->rttvar_us = (uint32_t)tcpi.tcpi_rttvar;
            out->snd_cwnd = (uint32_t)tcpi.tcpi_snd_cwnd;
            out->total_retrans = (uint32_t)tcpi.tcpi_total_retrans;
            out->lost_packets = (uint32_t)tcpi.tcpi_lost;
            return 0;
        }
    }
#endif
    return -1;
}

keel_tcp_slowpath_info_abi_t keel_net_read_tcp_slowpath_info(
    int64_t fd, uint32_t trigger_kind, int32_t os_errno, uint64_t conn_idle_ms, uint64_t reuse_count) {
    keel_tcp_slowpath_info_abi_t info;
    keel_net_capture_tcp_slowpath_info(fd, trigger_kind, os_errno, conn_idle_ms, reuse_count,
                                       (int64_t)(intptr_t)&info);
    return info;
}
