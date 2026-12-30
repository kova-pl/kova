/* Standalone C99 port of tests/test_rt_net_tls.cpp at 8f4419a4.
 * Each CHECK ID is the source line of its C++ assertion, or 0 for C-only
 * harness checks. Fixture helpers carry the original constructor IDs
 * (53 for sockets, 63 for Bytes, 73 for TLS) and their call-site lines.
 * The case matrices in test_tls and main keep the C++ invocation order.
 *
 * After building libkova_rt.a with the macos-arm64-release preset:
 * clang -std=c99 -Wall -Wextra -Werror -pedantic-errors -Iinclude -pthread \
 *   tests/rt_c99/test_rt_net_tls.c build/macos-arm64-release/libkova_rt.a \
 *   -o /tmp/keel-test-rt-net-tls && /tmp/keel-test-rt-net-tls
 */
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#elif defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#elif !defined(__APPLE__) && !defined(__linux__) && !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif

/* The runtime headers use C11 atomics and forward typedef redeclarations.
 * Allow those existing header declarations in this C99 translation unit. */
#if defined(__clang__)
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wc11-extensions"
#pragma clang diagnostic ignored "-Wtypedef-redefinition"
#elif defined(__GNUC__)
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wpedantic"
#endif
#include "kova/runtime/rt_collections.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_http_tls.h"
#include "kova/runtime/rt_io.h"
#include "kova/runtime/rt_net_public.h"
#include "kova/runtime/rt_os_crypto.h"
#include "kova/runtime/rt_tls_dyn.h"
#if defined(__clang__)
#pragma clang diagnostic pop
#elif defined(__GNUC__)
#pragma GCC diagnostic pop
#endif

#include <errno.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if !defined(_WIN32)
#include <unistd.h>
#endif
#if defined(__APPLE__) || defined(__linux__)
#if !defined(KEEL_TEST_STATIC_MUSL)
#include <dlfcn.h>
#endif
#include <netdb.h>
#include <sys/socket.h>
#endif

#define ARRAY_COUNT(array) (sizeof(array) / sizeof((array)[0]))

static const char payload[] = {0, 1, 0, 'K', 'E', 'E', 'L', 0};

static void report_failure(int source_line, int line, const char* condition) {
    fprintf(stderr, "test_rt_net_tls.c:%d (C++:%d): %s\n", line, source_line, condition);
}

static void fail(int source_line, int line, const char* condition) {
    report_failure(source_line, line, condition);
    exit(EXIT_FAILURE);
}

#define CHECK(source_line, condition) \
    do { if (!(condition)) fail(source_line, __LINE__, #condition); } while (0)

#if defined(__APPLE__) || defined(__linux__)
static pthread_mutex_t lookup_mutex = PTHREAD_MUTEX_INITIALIZER;
static unsigned hostname_lookups;
static pthread_mutex_t slow_dns_mutex = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t slow_dns_cond = PTHREAD_COND_INITIALIZER;
static unsigned slow_dns_entered;
static unsigned slow_dns_exited;
static bool slow_dns_release;

#if defined(KEEL_TEST_STATIC_MUSL)
int __real_getaddrinfo(const char*, const char*, const struct addrinfo*, struct addrinfo**);
void __real_freeaddrinfo(struct addrinfo*);
#define system_lookup __real_getaddrinfo
#define system_freeaddrinfo __real_freeaddrinfo
#define TEST_GETADDRINFO __wrap_getaddrinfo
#define TEST_FREEADDRINFO __wrap_freeaddrinfo
#else
#define TEST_GETADDRINFO getaddrinfo
#define TEST_FREEADDRINFO freeaddrinfo
typedef int (*resolver_fn)(const char*, const char*, const struct addrinfo*, struct addrinfo**);
typedef void (*freeaddrinfo_fn)(struct addrinfo*);
static resolver_fn system_lookup;
static freeaddrinfo_fn system_freeaddrinfo;
static pthread_once_t resolver_once = PTHREAD_ONCE_INIT;

static void load_resolver(void) {
    void* symbol = dlsym(RTLD_NEXT, "getaddrinfo");
    CHECK(35, symbol != NULL);
    /* POSIX supplies a callable address. Copy its representation in C99 mode. */
    CHECK(0, sizeof(system_lookup) == sizeof(symbol));
    memcpy(&system_lookup, &symbol, sizeof(system_lookup));
    void* free_symbol = dlsym(RTLD_NEXT, "freeaddrinfo");
    CHECK(0, free_symbol != NULL);
    CHECK(0, sizeof(system_freeaddrinfo) == sizeof(free_symbol));
    memcpy(&system_freeaddrinfo, &free_symbol, sizeof(system_freeaddrinfo));
}
#endif

typedef struct synthetic_addrinfo_list {
    struct addrinfo nodes[2];
    struct sockaddr_storage addrs[2];
    struct synthetic_addrinfo_list* next_tracked;
} synthetic_addrinfo_list_t;

static pthread_mutex_t synthetic_ai_mutex = PTHREAD_MUTEX_INITIALIZER;
static synthetic_addrinfo_list_t* synthetic_ai_head;

void TEST_FREEADDRINFO(struct addrinfo* res) {
#if !defined(KEEL_TEST_STATIC_MUSL)
    CHECK(0, pthread_once(&resolver_once, load_resolver) == 0);
#endif
    if (!res) return;
    CHECK(0, pthread_mutex_lock(&synthetic_ai_mutex) == 0);
    synthetic_addrinfo_list_t** link = &synthetic_ai_head;
    while (*link) {
        synthetic_addrinfo_list_t* cur = *link;
        if (res == &cur->nodes[0]) {
            *link = cur->next_tracked;
            CHECK(0, pthread_mutex_unlock(&synthetic_ai_mutex) == 0);
            free(cur);
            return;
        }
        link = &cur->next_tracked;
    }
    CHECK(0, pthread_mutex_unlock(&synthetic_ai_mutex) == 0);
    system_freeaddrinfo(res);
}

/* The runtime is linked statically, so this also observes its DNS workers. */
int TEST_GETADDRINFO(const char* host, const char* service, const struct addrinfo* hints,
                     struct addrinfo** addresses) {
#if !defined(KEEL_TEST_STATIC_MUSL)
    CHECK(0, pthread_once(&resolver_once, load_resolver) == 0);
#endif
    if (!hints || !(hints->ai_flags & AI_NUMERICHOST)) {
        CHECK(0, pthread_mutex_lock(&lookup_mutex) == 0);
        ++hostname_lookups;
        CHECK(0, pthread_mutex_unlock(&lookup_mutex) == 0);
        if (hints && strcmp(host, "allowed-mapped.invalid") == 0) {
            struct addrinfo numeric = *hints;
            numeric.ai_flags |= AI_NUMERICHOST;
            return system_lookup("::ffff:127.0.0.1", service, &numeric, addresses);
        }
        if (hints && strcmp(host, "blocked-mapped.invalid") == 0) {
            struct addrinfo numeric = *hints;
            numeric.ai_flags |= AI_NUMERICHOST;
            return system_lookup("::ffff:192.0.2.1", service, &numeric, addresses);
        }
        if (hints && strcmp(host, "multi-order.invalid") == 0) {
            struct addrinfo numeric = *hints;
            numeric.ai_flags |= AI_NUMERICHOST;
            struct addrinfo* first = NULL;
            struct addrinfo* second = NULL;
            int rc = system_lookup("127.0.0.1", service, &numeric, &first);
            if (rc != 0 || !first) return rc ? rc : EAI_FAIL;
            rc = system_lookup("::1", service, &numeric, &second);
            if (rc != 0 || !second) {
                system_freeaddrinfo(first);
                return rc ? rc : EAI_FAIL;
            }
            if (!first->ai_addr || first->ai_addrlen > sizeof(((synthetic_addrinfo_list_t*)0)->addrs[0]) ||
                !second->ai_addr || second->ai_addrlen > sizeof(((synthetic_addrinfo_list_t*)0)->addrs[1])) {
                system_freeaddrinfo(first);
                system_freeaddrinfo(second);
                return EAI_FAIL;
            }
            synthetic_addrinfo_list_t* list = calloc(1, sizeof(*list));
            if (!list) {
                system_freeaddrinfo(first);
                system_freeaddrinfo(second);
                return EAI_MEMORY;
            }
            list->nodes[0] = *first;
            memcpy(&list->addrs[0], first->ai_addr, first->ai_addrlen);
            list->nodes[0].ai_addr = (struct sockaddr*)&list->addrs[0];
            list->nodes[0].ai_canonname = NULL;
            list->nodes[0].ai_next = &list->nodes[1];

            list->nodes[1] = *second;
            memcpy(&list->addrs[1], second->ai_addr, second->ai_addrlen);
            list->nodes[1].ai_addr = (struct sockaddr*)&list->addrs[1];
            list->nodes[1].ai_canonname = NULL;
            list->nodes[1].ai_next = NULL;

            system_freeaddrinfo(first);
            system_freeaddrinfo(second);

            CHECK(0, pthread_mutex_lock(&synthetic_ai_mutex) == 0);
            list->next_tracked = synthetic_ai_head;
            synthetic_ai_head = list;
            CHECK(0, pthread_mutex_unlock(&synthetic_ai_mutex) == 0);

            *addresses = &list->nodes[0];
            return 0;
        }
        if (hints && strncmp(host, "slow-dns-", 9) == 0) {
            CHECK(0, pthread_mutex_lock(&slow_dns_mutex) == 0);
            ++slow_dns_entered;
            CHECK(0, pthread_cond_broadcast(&slow_dns_cond) == 0);
            struct timespec until;
            CHECK(0, clock_gettime(CLOCK_REALTIME, &until) == 0);
            until.tv_sec += 15;
            while (!slow_dns_release) {
                const int wait_rc = pthread_cond_timedwait(&slow_dns_cond, &slow_dns_mutex, &until);
                if (wait_rc == ETIMEDOUT) break;
                CHECK(0, wait_rc == 0);
            }
            CHECK(0, pthread_mutex_unlock(&slow_dns_mutex) == 0);
            struct addrinfo numeric = *hints;
            numeric.ai_flags |= AI_NUMERICHOST;
            const int rc = system_lookup("127.0.0.1", service, &numeric, addresses);
            CHECK(0, pthread_mutex_lock(&slow_dns_mutex) == 0);
            ++slow_dns_exited;
            CHECK(0, pthread_cond_broadcast(&slow_dns_cond) == 0);
            CHECK(0, pthread_mutex_unlock(&slow_dns_mutex) == 0);
            return rc;
        }
    }
    return system_lookup(host, service, hints, addresses);
}

static unsigned lookup_count(void) {
    CHECK(0, pthread_mutex_lock(&lookup_mutex) == 0);
    const unsigned count = hostname_lookups;
    CHECK(0, pthread_mutex_unlock(&lookup_mutex) == 0);
    return count;
}
#endif

static int64_t checked_fixture(int source_line, int call_line, int c_line,
                               int64_t value, bool valid, const char* expression) {
    if (!valid) {
        fprintf(stderr, "Fixture call at C++:%d returned %" PRId64 "\n", call_line, value);
        fail(source_line, c_line, expression);
    }
    return value;
}

static int64_t checked_socket(int call_line, int c_line, int64_t fd) {
    return checked_fixture(53, call_line, c_line, fd, fd >= 0, "open socket");
}

static int64_t checked_buffer(int call_line, int c_line, int64_t capacity) {
    const int64_t handle = keel_bytes_create(capacity);
    return checked_fixture(63, call_line, c_line, handle, handle != 0, "allocate Bytes");
}

/* On success the TLS handle owns the socket and must be closed in its place. */
static int64_t checked_tls(int call_line, int c_line, int64_t handle) {
    return checked_fixture(73, call_line, c_line, handle, handle > 0, "TLS handshake");
}

#define SOCKET_AT(line, fd) checked_socket(line, __LINE__, fd)
#define BUFFER_AT(line, capacity) checked_buffer(line, __LINE__, capacity)
#define TLS_AT(line, handle) checked_tls(line, __LINE__, handle)

static uint64_t deadline(void) {
    return keel_monotonic_now_ns() + UINT64_C(8000000000);
}

static keel_os_thread_t start_thread(keel_os_thread_fn_t fn, void* arg) {
    keel_os_thread_t thread;
    CHECK(0, keel_os_thread_start(&thread, fn, arg));
    return thread;
}

static void invoke_captured_egress(void* arg) {
    const char* entries[] = {"evil.com:443"};
    keel_net_egress_policy_t policy;
    keel_cap_scope_t scope;
    CHECK(128, keel_net_egress_push_allowlist(&policy, entries, ARRAY_COUNT(entries)));
    keel_cap_scope_push(&scope, *(const keel_attenuation_cap_t*)arg);
    CHECK(130, !keel_net_egress_check("evil.com", 443));
    keel_cap_scope_pop(&scope);
    keel_net_egress_pop(&policy);
}

static int64_t trap_with_denied_egress(void* arg) {
    (void)arg;
    keel_net_egress_policy_t deny;
    CHECK(155, keel_net_egress_push_allowlist(&deny, NULL, 0) &&
               !keel_net_egress_check("localhost", 443));
    keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "unwind egress scope");
    return 0;
}

static void test_egress_allowlist(void) {
    const int64_t listener = SOCKET_AT(87, keel_tcp_listen_loopback(0));
    const int64_t port = keel_tcp_local_port(listener);
    keel_net_egress_policy_t outer, inner;
    const char* bad[] = {"[2001:db8::/129]:443"};
    CHECK(91, !keel_net_egress_push_allowlist(&outer, bad, ARRAY_COUNT(bad)));
    CHECK(92, keel_net_egress_check("evil.com", 443));

    char wildcard[] = "*.api.local:443";
    const char* outer_entries[] = {wildcard};
    CHECK(96, keel_net_egress_push_allowlist(&outer, outer_entries, ARRAY_COUNT(outer_entries)));
    wildcard[0] = '!';
    CHECK(98, keel_net_egress_check("AUTH.API.LOCAL.", 443) &&
              keel_net_egress_check("store.api.local", 443) &&
              !keel_net_egress_check("api.local", 443) &&
              !keel_net_egress_check("badapi.local", 443) &&
              !keel_net_egress_check("auth.api.local", 80));
    const char* inner_entries[] = {"auth.api.local:443", "evil.com"};
    CHECK(103, keel_net_egress_push_allowlist(&inner, inner_entries, ARRAY_COUNT(inner_entries)));
    CHECK(104, !keel_net_egress_push_allowlist(&outer, inner_entries, ARRAY_COUNT(inner_entries)));
    CHECK(105, keel_net_egress_check("auth.api.local", 443) &&
               !keel_net_egress_check("store.api.local", 443) &&
               !keel_net_egress_check("evil.com", 443));
    CHECK(107, keel_tcp_connect_addr("127.0.0.1", port) < 0 &&
               keel_tcp_connect_loopback(port) < 0);
    keel_attenuation_cap_t captured = keel_cap_snapshot();
    keel_net_egress_pop(&inner);
    CHECK(111, keel_net_egress_check("store.api.local", 443));
    keel_net_egress_pop(&outer);

    const char* elsewhere[] = {"evil.com:443"};
    CHECK(115, keel_net_egress_push_allowlist(&outer, elsewhere, ARRAY_COUNT(elsewhere)));
    CHECK(116, keel_net_egress_check("evil.com", 443));
    keel_cap_scope_t closure;
    keel_cap_scope_push(&closure, captured);
    CHECK(119, !keel_net_egress_check("evil.com", 443));
    keel_cap_scope_pop(&closure);
    keel_net_egress_pop(&outer);

    keel_ws_sched_t* scheduler = keel_ws_sched_create(1, 4);
    CHECK(124, scheduler && keel_ws_sched_spawn(scheduler, invoke_captured_egress, &captured)
                            == KEEL_SPAWN_OK);
    CHECK(134, keel_ws_sched_wait_idle(scheduler, deadline()));
    keel_ws_sched_destroy(scheduler);

    const char* networks[] = {"127.0.0.0/8", "[2001:db8::/33]:443"};
    CHECK(138, keel_net_egress_push_allowlist(&outer, networks, ARRAY_COUNT(networks)));
    CHECK(139, keel_net_egress_check("2001:db8:7fff::1", 443) &&
               !keel_net_egress_check("2001:db8:8000::1", 443) &&
               !keel_net_egress_check("2001:db8::1", 80) &&
               keel_net_egress_check("::ffff:127.0.0.1", 443));
    char local_rule[64];
    const int length = snprintf(local_rule, sizeof(local_rule), "localhost:%" PRId64, port);
    CHECK(0, length > 0 && (size_t)length < sizeof(local_rule));
    const char* local[] = {local_rule};
    CHECK(145, keel_net_egress_push_allowlist(&inner, local, ARRAY_COUNT(local)));
    CHECK(146, keel_net_egress_check("127.0.0.1", port) && !keel_net_egress_check("::1", port));
    const int64_t client = SOCKET_AT(148, keel_tcp_connect_addr("localhost", port));
    const int64_t server = SOCKET_AT(149, keel_tcp_accept(listener));
    keel_net_egress_pop(&inner);
    keel_net_egress_pop(&outer);

    CHECK(153, !keel_rt_isolate_call(trap_with_denied_egress, NULL, NULL, NULL, NULL, NULL));
    CHECK(159, keel_net_egress_check("localhost", 443));
    keel_tcp_close(server);
    keel_tcp_close(client);
    keel_tcp_close(listener);
}

static void test_deny_all_egress(void) {
    const char* any[] = {"0.0.0.0/0", "::/0"};
    keel_net_egress_policy_t outer, inner;
    const keel_attenuation_cap_t previous = keel_cap_push_attenuated(
        (keel_attenuation_cap_t){KEEL_CAP_NET_EGRESS});
    CHECK(166, !keel_net_egress_check("127.0.0.1", 443) && !keel_net_egress_check("::1", 443));
    CHECK(168, !keel_net_egress_push_allowlist(&outer, any, ARRAY_COUNT(any)) &&
               !keel_net_egress_check("127.0.0.1", 443) && !keel_net_egress_check("::1", 443));
    const keel_attenuation_cap_t captured = keel_cap_snapshot();
    keel_cap_pop(previous);

    const char* caller[] = {"caller.example:443"};
    CHECK(175, keel_net_egress_push_allowlist(&outer, caller, ARRAY_COUNT(caller)) &&
               keel_net_egress_check("caller.example", 443));
    keel_cap_scope_t closure;
    keel_cap_scope_push(&closure, captured);
    CHECK(179, !(captured.mask & KEEL_CAP_NET_EGRESS) &&
               !keel_net_egress_check("caller.example", 443));
    keel_cap_scope_pop(&closure);

    const keel_attenuation_cap_t scoped = keel_cap_push_attenuated(
        (keel_attenuation_cap_t){UINT64_MAX});
    keel_net_egress_pop(&outer);
    CHECK(185, !keel_net_egress_check("caller.example", 443) &&
               !keel_net_egress_push_allowlist(&inner, caller, ARRAY_COUNT(caller)));
    keel_cap_pop(scoped);
}

static void append(int64_t buffer, const char* bytes, size_t size) {
    for (size_t i = 0; i < size; ++i) {
        CHECK(193, keel_bytes_push(buffer, (unsigned char)bytes[i]) == 1);
    }
}

static bool text_equals(const char* actual, const char* expected) {
    return actual && strcmp(actual, expected) == 0;
}

static void test_bytes(void) {
    const int64_t buffer = BUFFER_AT(198, 1);
    append(buffer, payload, sizeof(payload));
    CHECK(200, keel_bytes_len(buffer) == (int64_t)sizeof(payload));
    CHECK(201, keel_bytes_at(buffer, 0) == 0);
    CHECK(202, keel_bytes_at(buffer, -1) == -1);
    CHECK(203, keel_bytes_to_str(buffer) == NULL);
    CHECK(204, keel_bytes_append(buffer, buffer) == 1);
    CHECK(205, keel_bytes_len(buffer) == (int64_t)(2 * sizeof(payload)));
    CHECK(206, memcmp(keel_bytes_data(buffer) + sizeof(payload), payload, sizeof(payload)) == 0);
    const int64_t slice = keel_bytes_slice(buffer, 3, 7);
    CHECK(209, slice != 0 && text_equals(keel_bytes_to_str(slice), "KEEL"));
    keel_bytes_destroy(slice);
    CHECK(211, keel_bytes_slice(buffer, 7, 3) == 0);
    CHECK(212, keel_bytes_create(-1) == 0);

    const char* invalid[] = {"\xc0\x80", "\xe2\x82", "\xed\xa0\x80", "\xf4\x90\x80\x80"};
    for (size_t i = 0; i < ARRAY_COUNT(invalid); ++i) {
        const int64_t text = BUFFER_AT(215, 0);
        append(text, invalid[i], strlen(invalid[i]));
        CHECK(217, keel_bytes_valid_text(text) == 0);
        keel_bytes_destroy(text);
    }
    const int64_t utf8 = BUFFER_AT(219, 0);
    CHECK(220, keel_bytes_append_str(utf8, "Keel \xf0\x9f\x8c\x8a") == 1);
    CHECK(221, text_equals(keel_bytes_to_str(utf8), "Keel \xf0\x9f\x8c\x8a"));
    keel_bytes_destroy(utf8);
    keel_bytes_destroy(buffer);
}

static void test_network(const char* bind_host, const char* peer_host, const char* connect_host) {
    const int64_t listener = SOCKET_AT(225, keel_tcp_listen_addr(bind_host, 0));
    const int64_t port = keel_net_local_port(listener);
    CHECK(227, port > 0);
    const int64_t client = SOCKET_AT(228, keel_tcp_connect_addr(connect_host, port));
    const int64_t server = SOCKET_AT(229, keel_tcp_accept(listener));

    const int64_t output = BUFFER_AT(231, 1);
    append(output, payload, sizeof(payload));
    CHECK(233, keel_net_send_buffer(client, output) == (int64_t)sizeof(payload));
    const int64_t chunk = BUFFER_AT(234, sizeof(payload));
    const int64_t input = BUFFER_AT(235, 0);
    while (keel_bytes_len(input) < (int64_t)sizeof(payload)) {
        CHECK(237, keel_net_recv_buffer(server, chunk) > 0);
        CHECK(238, keel_bytes_append(input, chunk) == 1);
    }
    CHECK(240, keel_bytes_eq(input, output) == 1);
    CHECK(241, keel_tcp_send_str(server, "x") == 1);
    CHECK(242, keel_net_recv_buffer(client, chunk) == 1 && keel_bytes_at(chunk, 0) == 'x');

    const int64_t sender = SOCKET_AT(245, keel_udp_bind_addr(peer_host, 0));
    const int64_t receiver = SOCKET_AT(246, keel_udp_bind_addr(bind_host, 0));
    const int64_t udp_port = keel_net_local_port(receiver);
    CHECK(248, udp_port > 0);
    CHECK(249, keel_udp_send_to_addr(sender, connect_host, udp_port, "hello", 5) == 5);
    CHECK(251, text_equals(keel_udp_recv_from(receiver, 16), "hello"));
    CHECK(252, keel_udp_send_to_addr(receiver, peer_host, keel_net_local_port(sender), "world", 5) == 5);
    CHECK(254, text_equals(keel_udp_recv_from(sender, 16), "world"));

    keel_udp_close(receiver);
    keel_udp_close(sender);
    keel_bytes_destroy(input);
    keel_bytes_destroy(chunk);
    keel_bytes_destroy(output);
    keel_tcp_close(server);
    keel_tcp_close(client);
    keel_tcp_close(listener);
}

extern int32_t kova_tcp_step_recv_str_read(int64_t fd, int64_t max_bytes, const char** out_str);

typedef struct {
    int alloc_calls;
} tcp_oom_arena_t;

static void* tcp_oom_arena_alloc(void* state, int64_t size, int64_t align) {
    (void)size;
    (void)align;
    ++((tcp_oom_arena_t*)state)->alloc_calls;
    return NULL;
}

static void tcp_oom_arena_destroy(void* state) {
    (void)state;
}

static int64_t tcp_oom_arena_used(void* state) {
    (void)state;
    return 0;
}

static void test_tcp_recv_string_oom(void) {
    const int64_t listener = SOCKET_AT(0, keel_tcp_listen_loopback(0));
    const int64_t port = keel_tcp_local_port(listener);
    CHECK(0, port > 0);
    const int64_t client = SOCKET_AT(0, keel_tcp_connect_loopback(port));
    const int64_t server = SOCKET_AT(0, keel_tcp_accept(listener));

    /* Invalid fd and non-positive max_bytes keep static empty-string semantics. */
    const char* bad_fd = keel_tcp_recv_str(-1, 16);
    CHECK(0, bad_fd != NULL && bad_fd[0] == '\0');
    const char* zero_max = keel_tcp_recv_str(server, 0);
    CHECK(0, zero_max != NULL && zero_max[0] == '\0');
    const char* neg_max = keel_tcp_recv_str(server, -4);
    CHECK(0, neg_max != NULL && neg_max[0] == '\0');

    const char* step_out = NULL;
    CHECK(0, kova_tcp_step_recv_str_read(-1, 16, &step_out) == 0);
    CHECK(0, step_out != NULL && step_out[0] == '\0');
    step_out = NULL;
    CHECK(0, kova_tcp_step_recv_str_read(server, 0, &step_out) == 0);
    CHECK(0, step_out != NULL && step_out[0] == '\0');
    step_out = NULL;
    CHECK(0, kova_tcp_step_recv_str_read(server, -4, &step_out) == 0);
    CHECK(0, step_out != NULL && step_out[0] == '\0');

    /* No readable data yet: step receive keeps -3 pending status. */
    step_out = NULL;
    CHECK(0, kova_tcp_step_recv_str_read(server, 16, &step_out) == -3);
    CHECK(0, step_out != NULL && step_out[0] == '\0');

    /* Normal TCP string receive via sync and step entrypoints. */
    CHECK(0, keel_tcp_send_str(client, "hello-tcp") == 9);
    const char* normal = keel_tcp_recv_str(server, 64);
    CHECK(0, text_equals(normal, "hello-tcp"));
    free((void*)normal);

    CHECK(0, keel_tcp_send_str(client, "step-ok") == 7);
    char peek_byte = 0;
    CHECK(0, keel_tcp_recv_bytes(server, &peek_byte, 1, 1) == 1 && peek_byte == 's');
    step_out = NULL;
    CHECK(0, kova_tcp_step_recv_str_read(server, 64, &step_out) == 0);
    CHECK(0, text_equals(step_out, "step-ok"));
    free((void*)step_out);

    /* Exhausted scoped arena triggers deterministic OOM before consuming queued bytes. */
    const char* preserved = "preserve-me";
    CHECK(0, keel_tcp_send_str(client, preserved) == (int64_t)strlen(preserved));

    tcp_oom_arena_t oom = {0};
    const int64_t arena_handle = keel_custom_mem_mgr_create(
        &oom, tcp_oom_arena_alloc, tcp_oom_arena_destroy, tcp_oom_arena_used);
    CHECK(0, arena_handle != 0);
    keel_mem_push((void*)(uintptr_t)arena_handle);
    CHECK(0, keel_mem_has_scoped_arena());

    const char* sync_oom = keel_tcp_recv_str(server, 64);
    CHECK(0, sync_oom != NULL && sync_oom[0] == '\0');
    CHECK(0, oom.alloc_calls == 1);

    step_out = NULL;
    CHECK(0, kova_tcp_step_recv_str_read(server, 64, &step_out) == 0);
    CHECK(0, step_out != NULL && step_out[0] == '\0');
    CHECK(0, oom.alloc_calls == 2);

    keel_mem_pop();
    CHECK(0, !keel_mem_has_scoped_arena());
    keel_custom_mem_mgr_destroy(arena_handle);

    /* After restoring allocation, the unconsumed queued payload is still readable. */
    const char* recovered = keel_tcp_recv_str(server, 64);
    CHECK(0, text_equals(recovered, preserved));
    free((void*)recovered);

    /* Normal receive inside a valid scoped arena preserves arena ownership. */
    keel_chunk_mgr_t* valid_arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    CHECK(0, valid_arena != NULL);
    keel_mem_push(valid_arena);
    CHECK(0, keel_tcp_send_str(client, "scoped-ok") == 9);
    const char* scoped = keel_tcp_recv_str(server, 64);
    CHECK(0, text_equals(scoped, "scoped-ok"));
    CHECK(0, keel_chunk_validate((keel_managed_ref_t){(void*)scoped, valid_arena->generation}));
    keel_mem_pop();
    keel_chunk_mgr_dispose(valid_arena);

    keel_tcp_close(server);
    keel_tcp_close(client);
    keel_tcp_close(listener);
}

static void test_dns(void) {
    const char* addresses = keel_net_resolve_host("localhost", 443);
    CHECK(259, addresses && (strstr(addresses, "127.0.0.1") || strstr(addresses, "::1")));
    CHECK(261, text_equals(keel_net_resolve_host("", 0), ""));
    CHECK(262, text_equals(keel_net_resolve_host("localhost", 65536), ""));
#if defined(__APPLE__) || defined(__linux__)
    keel_net_egress_policy_t policy;
    const char* rule[] = {"127.0.0.0/8:443"};
    CHECK(0, keel_net_egress_push_allowlist(&policy, rule, ARRAY_COUNT(rule)));
    const unsigned before = lookup_count();
    CHECK(0, !keel_net_egress_check("allowed-mapped.invalid", 443));
    const char* allowed = keel_net_resolve_host("allowed-mapped.invalid", 443);
    CHECK(0, allowed && *allowed);
    free((void*)allowed);
    CHECK(0, text_equals(keel_net_resolve_host("blocked-mapped.invalid", 443), ""));
    CHECK(0, text_equals(keel_net_resolve_host("allowed-mapped.invalid", 80), ""));
    CHECK(0, lookup_count() == before + 2);
    keel_net_egress_pop(&policy);
    const char* multi = keel_net_resolve_host("multi-order.invalid", 443);
    CHECK(0, text_equals(multi, "127.0.0.1\n::1"));
    free((void*)multi);
    CHECK(0, pthread_mutex_lock(&synthetic_ai_mutex) == 0);
    CHECK(0, synthetic_ai_head == NULL);
    CHECK(0, pthread_mutex_unlock(&synthetic_ai_mutex) == 0);
#endif
}

#if defined(__APPLE__) || defined(__linux__)
typedef struct {
    const char* host;
    keel_cancel_state_t* cancel_state;
    uint64_t timeout_ns;
    bool resolved;
    bool empty_result;
    uint64_t elapsed_ns;
} slow_dns_arg_t;

static void sleep_ms(unsigned ms) {
    struct timespec req;
    req.tv_sec = (time_t)(ms / 1000);
    req.tv_nsec = (long)((ms % 1000) * 1000000UL);
    while (nanosleep(&req, &req) == -1 && errno == EINTR) {}
}

static void slow_dns_worker_call(void* raw) {
    slow_dns_arg_t* arg = (slow_dns_arg_t*)raw;
    keel_cancel_state_t local_cancel;
    keel_cancel_state_t* active_cancel = arg->cancel_state;
    if (!active_cancel && arg->timeout_ns != 0) {
        keel_cancel_init(&local_cancel, NULL, (int64_t)(keel_monotonic_now_ns() + arg->timeout_ns));
        active_cancel = &local_cancel;
    }
    keel_context_frame_t* frame = keel_current_frame();
    keel_cancel_state_t* prev_cancel = frame->cancel_state;
    if (active_cancel) {
        frame->cancel_state = active_cancel;
    }
    const uint64_t start = keel_monotonic_now_ns();
    const char* result = keel_net_resolve_host(arg->host, 443);
    arg->elapsed_ns = keel_monotonic_now_ns() - start;
    frame->cancel_state = prev_cancel;
    arg->empty_result = text_equals(result, "");
    arg->resolved = result && strstr(result, "127.0.0.1") != NULL;
    if (result && *result) free((void*)result);
}

static void reset_slow_dns(void) {
    CHECK(0, pthread_mutex_lock(&slow_dns_mutex) == 0);
    slow_dns_entered = 0;
    slow_dns_exited = 0;
    slow_dns_release = false;
    CHECK(0, pthread_mutex_unlock(&slow_dns_mutex) == 0);
}

static void wait_slow_dns_entered(unsigned expected) {
    CHECK(0, pthread_mutex_lock(&slow_dns_mutex) == 0);
    struct timespec until;
    CHECK(0, clock_gettime(CLOCK_REALTIME, &until) == 0);
    until.tv_sec += 15;
    while (slow_dns_entered < expected) {
        const int rc = pthread_cond_timedwait(&slow_dns_cond, &slow_dns_mutex, &until);
        CHECK(0, rc == 0);
    }
    CHECK(0, pthread_mutex_unlock(&slow_dns_mutex) == 0);
}

static void wait_slow_dns_exited(unsigned expected) {
    CHECK(0, pthread_mutex_lock(&slow_dns_mutex) == 0);
    struct timespec until;
    CHECK(0, clock_gettime(CLOCK_REALTIME, &until) == 0);
    until.tv_sec += 15;
    while (slow_dns_exited < expected) {
        const int rc = pthread_cond_timedwait(&slow_dns_cond, &slow_dns_mutex, &until);
        CHECK(0, rc == 0);
    }
    CHECK(0, pthread_mutex_unlock(&slow_dns_mutex) == 0);
}

static void release_slow_dns(void) {
    CHECK(0, pthread_mutex_lock(&slow_dns_mutex) == 0);
    slow_dns_release = true;
    CHECK(0, pthread_cond_broadcast(&slow_dns_cond) == 0);
    CHECK(0, pthread_mutex_unlock(&slow_dns_mutex) == 0);
}

static void test_dns_slow_isolation(void) {
    /* 1. 4 slow lookups occupying the default 4 DNS workers must not starve normal lookups. */
    reset_slow_dns();

    keel_os_thread_t slow_threads[4];
    slow_dns_arg_t slow_args[4] = {
        {"slow-dns-0.invalid", NULL, 0, false, false, 0},
        {"slow-dns-1.invalid", NULL, 0, false, false, 0},
        {"slow-dns-2.invalid", NULL, 0, false, false, 0},
        {"slow-dns-3.invalid", NULL, 0, false, false, 0},
    };
    for (size_t i = 0; i < 4; ++i) {
        slow_threads[i] = start_thread(slow_dns_worker_call, &slow_args[i]);
    }
    wait_slow_dns_entered(4);

    const uint64_t start = keel_monotonic_now_ns();
    const char* normal = keel_net_resolve_host("localhost", 443);
    const uint64_t elapsed = keel_monotonic_now_ns() - start;
    CHECK(0, normal && (strstr(normal, "127.0.0.1") || strstr(normal, "::1")));
    CHECK(0, elapsed < UINT64_C(2000000000));
    free((void*)normal);

    release_slow_dns();
    for (size_t i = 0; i < 4; ++i) {
        keel_os_thread_join(slow_threads[i]);
        CHECK(0, slow_args[i].resolved);
    }
    wait_slow_dns_exited(4);

    /* 2. 32 slow lookups saturating slow handoff quota must still allow normal lookups
     *    while rejecting a 33rd slow lookup explicitly without hanging. */
    reset_slow_dns();

    keel_os_thread_t exhaust_threads[32];
    slow_dns_arg_t exhaust_args[32];
    for (size_t i = 0; i < 32; ++i) {
        exhaust_args[i] = (slow_dns_arg_t){"slow-dns-exhaust.invalid", NULL, 0, false, false, 0};
        exhaust_threads[i] = start_thread(slow_dns_worker_call, &exhaust_args[i]);
    }
    wait_slow_dns_entered(32);
    sleep_ms(80);

    const uint64_t fast_start = keel_monotonic_now_ns();
    const char* fast_ok = keel_net_resolve_host("localhost", 443);
    const uint64_t fast_elapsed = keel_monotonic_now_ns() - fast_start;
    CHECK(0, fast_ok && (strstr(fast_ok, "127.0.0.1") || strstr(fast_ok, "::1")));
    CHECK(0, fast_elapsed < UINT64_C(2000000000));
    free((void*)fast_ok);

    const uint64_t exhaust_start = keel_monotonic_now_ns();
    const char* rejected = keel_net_resolve_host("slow-dns-overflow.invalid", 443);
    const uint64_t exhaust_elapsed = keel_monotonic_now_ns() - exhaust_start;
    CHECK(0, text_equals(rejected, ""));
    CHECK(0, exhaust_elapsed < UINT64_C(2000000000));

    release_slow_dns();
    for (size_t i = 0; i < 32; ++i) {
        keel_os_thread_join(exhaust_threads[i]);
        CHECK(0, exhaust_args[i].resolved);
    }
    wait_slow_dns_exited(33);

    /* 3. In-flight <50ms worker-slice timeouts & cancellations must immediately release
     *    normal and slow quotas even while underlying getaddrinfo calls remain blocked. */
    reset_slow_dns();
    for (unsigned batch = 0; batch < 8; ++batch) {
        keel_cancel_source_t cancel_src;
        keel_cancel_source_init(&cancel_src);
        keel_os_thread_t batch_threads[4];
        slow_dns_arg_t batch_args[4];
        const uint64_t short_timeout_ns = UINT64_C(35000000);
        for (size_t i = 0; i < 4; ++i) {
            batch_args[i] = (slow_dns_arg_t){
                "slow-dns-slice-reclaim.invalid",
                (i < 2) ? NULL : keel_cancel_source_token(&cancel_src),
                (i < 2) ? short_timeout_ns : 0,
                false,
                false,
                0,
            };
            batch_threads[i] = start_thread(slow_dns_worker_call, &batch_args[i]);
        }
        wait_slow_dns_entered((batch + 1) * 4);
        keel_cancel_source_cancel(&cancel_src);
        for (size_t i = 0; i < 4; ++i) {
            keel_os_thread_join(batch_threads[i]);
            CHECK(0, batch_args[i].empty_result);
            CHECK(0, batch_args[i].elapsed_ns < UINT64_C(2000000000));
        }
    }

    const uint64_t slice_fast_start = keel_monotonic_now_ns();
    const char* slice_fast = keel_net_resolve_host("localhost", 443);
    CHECK(0, slice_fast && (strstr(slice_fast, "127.0.0.1") || strstr(slice_fast, "::1")));
    CHECK(0, keel_monotonic_now_ns() - slice_fast_start < UINT64_C(2000000000));
    free((void*)slice_fast);

    slow_dns_arg_t slice_followup = {"slow-dns-after-slice.invalid", NULL, 0, false, false, 0};
    keel_os_thread_t slice_followup_thread = start_thread(slow_dns_worker_call, &slice_followup);
    wait_slow_dns_entered(33);
    sleep_ms(80);
    release_slow_dns();
    keel_os_thread_join(slice_followup_thread);
    CHECK(0, slice_followup.resolved);
    wait_slow_dns_exited(33);

    /* 4. In-flight >50ms handed-off timeouts & cancellations must reclaim slow and normal
     *    quotas while the 32 underlying getaddrinfo calls are still blocked. */
    reset_slow_dns();
    keel_cancel_source_t handoff_cancel_src;
    keel_cancel_source_init(&handoff_cancel_src);
    keel_os_thread_t handoff_threads[32];
    slow_dns_arg_t handoff_args[32];
    const uint64_t handoff_timeout_ns = UINT64_C(600000000);
    for (size_t i = 0; i < 32; ++i) {
        handoff_args[i] = (slow_dns_arg_t){
            "slow-dns-handoff-reclaim.invalid",
            (i < 16) ? NULL : keel_cancel_source_token(&handoff_cancel_src),
            (i < 16) ? handoff_timeout_ns : 0,
            false,
            false,
            0,
        };
        handoff_threads[i] = start_thread(slow_dns_worker_call, &handoff_args[i]);
    }
    wait_slow_dns_entered(32);
    sleep_ms(80);
    keel_cancel_source_cancel(&handoff_cancel_src);
    for (size_t i = 0; i < 32; ++i) {
        keel_os_thread_join(handoff_threads[i]);
        CHECK(0, handoff_args[i].empty_result);
        CHECK(0, handoff_args[i].elapsed_ns < UINT64_C(2000000000));
    }

    const uint64_t handoff_fast_start = keel_monotonic_now_ns();
    const char* handoff_fast = keel_net_resolve_host("localhost", 443);
    CHECK(0, handoff_fast && (strstr(handoff_fast, "127.0.0.1") || strstr(handoff_fast, "::1")));
    CHECK(0, keel_monotonic_now_ns() - handoff_fast_start < UINT64_C(2000000000));
    free((void*)handoff_fast);

    slow_dns_arg_t handoff_followup = {"slow-dns-after-handoff.invalid", NULL, 0, false, false, 0};
    keel_os_thread_t handoff_followup_thread = start_thread(slow_dns_worker_call, &handoff_followup);
    wait_slow_dns_entered(33);
    sleep_ms(80);
    release_slow_dns();
    keel_os_thread_join(handoff_followup_thread);
    CHECK(0, handoff_followup.resolved);
    wait_slow_dns_exited(33);

    const char* recovered = keel_net_resolve_host("localhost", 443);
    CHECK(0, recovered && (strstr(recovered, "127.0.0.1") || strstr(recovered, "::1")));
    free((void*)recovered);
}
#endif

static void check_denied_hostname_binds(void) {
    CHECK(267, keel_tcp_listen_addr("localhost", 0) < 0 && keel_udp_bind_addr("localhost", 0) < 0);
    const int64_t listener = SOCKET_AT(269, keel_tcp_listen_addr("127.0.0.1", 0));
    const int64_t receiver = SOCKET_AT(270, keel_udp_bind_addr("127.0.0.1", 0));
    CHECK(271, keel_net_local_port(listener) > 0 && keel_net_local_port(receiver) > 0);
    keel_udp_close(receiver);
    keel_tcp_close(listener);
}

static void test_bind_dns_authority(void) {
#if defined(__APPLE__) || defined(__linux__)
    const unsigned before = lookup_count();
#endif
    const keel_attenuation_cap_t previous = keel_cap_push_attenuated(
        (keel_attenuation_cap_t){KEEL_CAP_NET_LISTEN});
    check_denied_hostname_binds();
    keel_cap_pop(previous);

    keel_net_egress_policy_t policy;
    CHECK(282, keel_net_egress_push_allowlist(&policy, NULL, 0));
    check_denied_hostname_binds();
    keel_net_egress_pop(&policy);

    const char* addresses[] = {"127.0.0.0/8", "::1"};
    CHECK(287, keel_net_egress_push_allowlist(&policy, addresses, ARRAY_COUNT(addresses)));
    check_denied_hostname_binds();
    keel_net_egress_pop(&policy);
#if defined(__APPLE__) || defined(__linux__)
    CHECK(291, lookup_count() == before);
#endif

    const char* names[] = {"localhost"};
    CHECK(295, keel_net_egress_push_allowlist(&policy, names, ARRAY_COUNT(names)));
    const int64_t listener = SOCKET_AT(296, keel_tcp_listen_addr("localhost", 0));
    const int64_t receiver = SOCKET_AT(297, keel_udp_bind_addr("localhost", 0));
    keel_net_egress_pop(&policy);
#if defined(__APPLE__) || defined(__linux__)
    CHECK(300, lookup_count() == before + 2);
#endif
    keel_udp_close(receiver);
    keel_tcp_close(listener);
}

static char* save_test_env(const char* name) {
    const char* value = getenv(name);
    if (!value) return NULL;
    const size_t size = strlen(value) + 1;
    char* saved = malloc(size);
    CHECK(0, saved != NULL);
    memcpy(saved, value, size);
    return saved;
}

static void set_test_env(const char* name, const char* value) {
#if defined(_WIN32)
    const int status = _putenv_s(name, value ? value : "");
#else
    const int status = value ? setenv(name, value, 1) : unsetenv(name);
#endif
    CHECK(310, status == 0);
}

static void test_disabled(void) {
    char* saved = save_test_env("KEEL_TLS_DISABLE");
    set_test_env("KEEL_TLS_DISABLE", "1");
    CHECK(317, keel_tls_backend_status() == KEEL_TLS_BACKEND_UNAVAILABLE);
    CHECK(318, keel_tls_connect_fd(-1, "localhost", NULL, 0) == KEEL_TLS_BACKEND_UNAVAILABLE);
    CHECK(320, keel_tls_accept_fd(-1, "", "", 0) == KEEL_TLS_BACKEND_UNAVAILABLE);
    set_test_env("KEEL_TLS_DISABLE", saved);
    free(saved);
}

enum fixture_file {
    OPENSSL_LOG, OPENSSL_CONF, CA, CA_KEY, OTHER_CA, OTHER_CA_KEY, LEAF, LEAF_KEY, LEAF_CSR,
    ISSUER, ISSUER_KEY, ISSUER_CSR, CLIENT, CLIENT_KEY, CLIENT_CSR, CLIENT_CHAIN,
    UNTRUSTED, UNTRUSTED_KEY, UNTRUSTED_CSR, FIXTURE_COUNT
};

static const char* const fixture_names[FIXTURE_COUNT] = {
    [OPENSSL_LOG] = "openssl.log",
    [OPENSSL_CONF] = "openssl.conf",
    [CA] = "ca.pem",
    [CA_KEY] = "ca-key.pem",
    [OTHER_CA] = "other-ca.pem",
    [OTHER_CA_KEY] = "other-ca-key.pem",
    [LEAF] = "localhost.pem",
    [LEAF_KEY] = "localhost-key.pem",
    [LEAF_CSR] = "localhost.pem.csr",
    [ISSUER] = "client-issuer.pem",
    [ISSUER_KEY] = "client-issuer-key.pem",
    [ISSUER_CSR] = "client-issuer.pem.csr",
    [CLIENT] = "client.pem",
    [CLIENT_KEY] = "client-key.pem",
    [CLIENT_CSR] = "client.pem.csr",
    [CLIENT_CHAIN] = "client-chain.pem",
    [UNTRUSTED] = "untrusted-client.pem",
    [UNTRUSTED_KEY] = "untrusted-client-key.pem",
    [UNTRUSTED_CSR] = "untrusted-client.pem.csr",
};

enum { PATH_CAPACITY = 4096 };

static char scratch_dir[PATH_CAPACITY];
static char fixture[FIXTURE_COUNT][PATH_CAPACITY];
static bool creating_certificates;

static void clean_scratch(void) {
    if (creating_certificates) {
        FILE* log = fopen(fixture[OPENSSL_LOG], "rb");
        if (log) {
            char chunk[4096];
            size_t count;
            while ((count = fread(chunk, 1, sizeof(chunk), log)) > 0) {
                (void)fwrite(chunk, 1, count, stderr);
            }
            fclose(log);
        }
    }
    for (size_t i = 0; i < FIXTURE_COUNT; ++i) {
        if (fixture[i][0]) remove(fixture[i]);
    }
#if defined(_WIN32)
    RemoveDirectoryA(scratch_dir);
#else
    rmdir(scratch_dir);
#endif
}

static void create_scratch(void) {
#if defined(_WIN32)
    char temp[PATH_CAPACITY];
    const DWORD temp_length = GetTempPathA((DWORD)sizeof(temp), temp);
    CHECK(338, temp_length > 0 && temp_length < sizeof(temp));
    bool created = false;
    for (unsigned attempt = 0; attempt < 8 && !created; ++attempt) {
        const int length = snprintf(scratch_dir, sizeof(scratch_dir), "%skeel-net-tls-%lu-%u",
                                    temp, (unsigned long)GetCurrentProcessId(), attempt);
        CHECK(338, length > 0 && (size_t)length < sizeof(scratch_dir));
        created = CreateDirectoryA(scratch_dir, NULL) != 0;
    }
    CHECK(338, created);
#else
    const char* temp = getenv("TMPDIR");
    if (!temp || !*temp) temp = "/tmp";
    const int length = snprintf(scratch_dir, sizeof(scratch_dir), "%s/keel-net-tls-XXXXXX", temp);
    CHECK(338, length > 0 && (size_t)length < sizeof(scratch_dir));
    CHECK(338, mkdtemp(scratch_dir) != NULL);
#endif
    CHECK(0, atexit(clean_scratch) == 0);
    for (size_t i = 0; i < FIXTURE_COUNT; ++i) {
        const int length = snprintf(fixture[i], sizeof(fixture[i]), "%s/%s", scratch_dir,
                                    fixture_names[i]);
        CHECK(0, length > 0 && (size_t)length < sizeof(fixture[i]));
    }
}

typedef struct {
    int source_line;
    int line;
    const char* condition;
    int call_line;
    int64_t value;
} exchange_failure_t;

#define EXCHANGE_CHECK(failure, source, condition) \
    do { \
        if (!(condition)) { \
            (failure) = (exchange_failure_t){source, __LINE__, #condition, 0, 0}; \
            goto cleanup; \
        } \
    } while (0)

#define EXCHANGE_FIXTURE(failure, source, call, value, valid, description) \
    do { \
        if (!(valid)) { \
            (failure) = (exchange_failure_t){source, __LINE__, description, call, value}; \
            goto cleanup; \
        } \
    } while (0)

static void report_exchange_failure(const exchange_failure_t* failure) {
    if (!failure->condition) return;
    if (failure->call_line) {
        fprintf(stderr, "Fixture call at C++:%d returned %" PRId64 "\n",
                failure->call_line, failure->value);
    }
    report_failure(failure->source_line, failure->line, failure->condition);
}

static bool openssl_exit_code(const char* const argv[], int64_t* exit_code,
                              exchange_failure_t* failure) {
    keel_process_output_t output = {0};
    /* This subprocess timeout is relative and separate from the handshake deadline. */
    if (keel_process_run(argv, 128 * 1024, UINT64_C(12000000000), NULL, &output) != 0) {
        return false;
    }

    FILE* log = fopen(fixture[OPENSSL_LOG], "ab");
    EXCHANGE_CHECK(*failure, 0, log != NULL);
    const keel_process_bytes_t* streams[] = {&output.stdout_bytes, &output.stderr_bytes};
    for (size_t i = 0; i < ARRAY_COUNT(streams); ++i) {
        if (streams[i]->len != 0) {
            EXCHANGE_CHECK(*failure, 0, fwrite(streams[i]->data, 1, streams[i]->len, log) == streams[i]->len);
        }
    }
    const int close_status = fclose(log);
    log = NULL;
    EXCHANGE_CHECK(*failure, 0, close_status == 0);

    EXCHANGE_CHECK(*failure, 367, !output.timed_out);
    EXCHANGE_CHECK(*failure, 368, output.signal_num == 0);
    *exit_code = output.exit_code;

cleanup:
    if (log) (void)fclose(log);
    keel_process_output_destroy(&output);
    return failure->condition == NULL;
}

static bool openssl_call(const char* const argv[]) {
    exchange_failure_t failure = {0};
    int64_t exit_code;
    const bool ran = openssl_exit_code(argv, &exit_code, &failure);
    if (failure.condition) fail(failure.source_line, failure.line, failure.condition);
    return ran && exit_code == 0;
}

static const char* openssl_cli(void) {
    const char* candidates[] = {
#if defined(__APPLE__)
        "/opt/homebrew/opt/openssl@3/bin/openssl", "/usr/local/opt/openssl@3/bin/openssl",
#elif defined(_WIN32)
        "C:/Program Files/OpenSSL-Win64/bin/openssl.exe",
#endif
        "openssl",
    };
    for (size_t i = 0; i < ARRAY_COUNT(candidates); ++i) {
        const char* argv[] = {candidates[i], "version", NULL};
        if (openssl_call(argv)) return candidates[i];
    }
    return NULL;
}

static void make_ca(const char* openssl, const char* cert, const char* key, const char* subject) {
    const char* argv[] = {
        openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-sha256", "-config", fixture[OPENSSL_CONF], "-extensions", "ca", "-subj", subject,
        "-keyout", key, "-out", cert, NULL,
    };
    CHECK(430, openssl_call(argv));
}

static void make_signed(const char* openssl, enum fixture_file cert, enum fixture_file key,
                        enum fixture_file csr, const char* subject, const char* extensions,
                        const char* serial, enum fixture_file signing_ca,
                        enum fixture_file signing_key) {
    const char* request[] = {
        openssl, "req", "-new", "-newkey", "rsa:2048", "-nodes", "-sha256",
        "-config", fixture[OPENSSL_CONF], "-subj", subject,
        "-keyout", fixture[key], "-out", fixture[csr], NULL,
    };
    CHECK(440, openssl_call(request));
    const char* sign[] = {
        openssl, "x509", "-req", "-in", fixture[csr], "-CA", fixture[signing_ca],
        "-CAkey", fixture[signing_key], "-set_serial", serial, "-days", "1",
        "-sha256", "-extfile", fixture[OPENSSL_CONF], "-extensions", extensions,
        "-out", fixture[cert], NULL,
    };
    CHECK(443, openssl_call(sign));
}

static void append_pem(FILE* chain, const char* name) {
    FILE* pem = fopen(name, "rb");
    CHECK(458, pem != NULL);
    char chunk[4096];
    size_t count;
    bool copied = false;
    while ((count = fread(chunk, 1, sizeof(chunk), pem)) != 0) {
        CHECK(458, fwrite(chunk, 1, count, chain) == count);
        copied = true;
    }
    CHECK(458, copied && !ferror(pem));
    CHECK(0, fclose(pem) == 0);
}

static void create_certificates(const char* openssl) {
    const char config[] =
        "[req]\ndistinguished_name=dn\n[dn]\n[ca]\n"
        "basicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign,cRLSign\n"
        "subjectKeyIdentifier=hash\n"
        "[server]\nbasicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n"
        "subjectAltName=DNS:localhost,IP:127.0.0.1\n"
        "[client]\nbasicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature\nextendedKeyUsage=clientAuth\n";

    creating_certificates = true;
    FILE* script = fopen(fixture[OPENSSL_CONF], "wb");
    CHECK(428, script != NULL);
    CHECK(428, fputs(config, script) >= 0);
    CHECK(428, fclose(script) == 0);

    make_ca(openssl, fixture[CA], fixture[CA_KEY], "/CN=Keel Test CA");
    make_ca(openssl, fixture[OTHER_CA], fixture[OTHER_CA_KEY], "/CN=Keel Other CA");
    make_signed(openssl, LEAF, LEAF_KEY, LEAF_CSR, "/CN=localhost", "server", "2", CA, CA_KEY);
    make_signed(openssl, ISSUER, ISSUER_KEY, ISSUER_CSR, "/CN=Keel Client Issuer", "ca", "3", CA, CA_KEY);
    make_signed(openssl, CLIENT, CLIENT_KEY, CLIENT_CSR, "/CN=keel-client", "client", "2", ISSUER, ISSUER_KEY);
    make_signed(openssl, UNTRUSTED, UNTRUSTED_KEY, UNTRUSTED_CSR, "/CN=keel-untrusted", "client", "2",
                OTHER_CA, OTHER_CA_KEY);

    FILE* chain = fopen(fixture[CLIENT_CHAIN], "wb");
    CHECK(458, chain != NULL);
    append_pem(chain, fixture[CLIENT]);
    append_pem(chain, fixture[ISSUER]);
    CHECK(458, fclose(chain) == 0);
    creating_certificates = false;
}

static bool write_tls(int64_t stream, const char* bytes, size_t size, uint64_t until) {
    while (size != 0) {
        const int64_t count = keel_tls_write(stream, bytes, (int64_t)size, until);
        if (count <= 0 || (uint64_t)count > size) return false;
        bytes += (size_t)count;
        size -= (size_t)count;
    }
    return true;
}

static bool read_tls(int64_t stream, char* bytes, size_t size, uint64_t until) {
    size_t position = 0;
    while (position < size) {
        const size_t remaining = size - position;
        const int64_t count = keel_tls_read(stream, bytes + position, (int64_t)remaining, until);
        if (count <= 0 || (uint64_t)count > remaining) return false;
        position += (size_t)count;
    }
    return true;
}

enum { TRANSFER_SIZE = 8192 * sizeof(payload) };

typedef struct {
    int64_t listener;
    uint64_t until;
    const char* transfer;
    bool trusted;
    exchange_failure_t server_failure;
} tls_case_t;

static void serve_tls_case(void* arg) {
    tls_case_t* test = arg;
    int64_t peer = keel_tcp_accept(test->listener);
    int64_t stream = 0;
    EXCHANGE_FIXTURE(test->server_failure, 53, 491, peer, peer >= 0, "open socket");
    stream = keel_tls_accept_fd(peer, fixture[LEAF], fixture[LEAF_KEY], test->until);
    if (stream > 0) peer = -1;
    if (!test->trusted) {
        EXCHANGE_CHECK(test->server_failure, 494, stream == KEEL_TLS_HANDSHAKE_FAILED);
        goto cleanup;
    }

    EXCHANGE_FIXTURE(test->server_failure, 73, 497, stream, stream > 0, "TLS handshake");
    EXCHANGE_CHECK(test->server_failure, 498,
                   keel_tls_peer_cn(stream, NULL, 0) == KEEL_TLS_VERIFICATION_FAILED);
    char received[TRANSFER_SIZE];
    EXCHANGE_CHECK(test->server_failure, 475, read_tls(stream, received, sizeof(received), test->until));
    EXCHANGE_CHECK(test->server_failure, 500, memcmp(received, test->transfer, sizeof(received)) == 0);
    EXCHANGE_CHECK(test->server_failure, 465, write_tls(stream, test->transfer, sizeof(received), test->until));
    const int32_t close_status = keel_tls_close(stream, test->until);
    stream = 0;
    EXCHANGE_CHECK(test->server_failure, 502, close_status == KEEL_TLS_OK);

cleanup:
    if (stream > 0) (void)keel_tls_close(stream, 1);
    if (peer >= 0) keel_tcp_close(peer);
}

static void test_tls_case(const char* host, const char* ca_file, bool trusted) {
    const int64_t listener = SOCKET_AT(482, keel_tcp_listen_addr("127.0.0.1", 0));
    const int64_t client = SOCKET_AT(483, keel_tcp_connect_addr("127.0.0.1", keel_net_local_port(listener)));
    const uint64_t until = deadline();
    char transfer[TRANSFER_SIZE];
    for (size_t i = 0; i < sizeof(transfer); i += sizeof(payload)) {
        memcpy(transfer + i, payload, sizeof(payload));
    }
    tls_case_t test = {listener, until, transfer, trusted, {0}};
    const keel_os_thread_t server = start_thread(serve_tls_case, &test);

    exchange_failure_t client_failure = {0};
    const int64_t stream = keel_tls_connect_fd(client, host, ca_file, until);
    if (trusted) {
        EXCHANGE_FIXTURE(client_failure, 73, 510, stream, stream > 0, "TLS handshake");
        EXCHANGE_CHECK(client_failure, 511, keel_tls_read(stream, NULL, 0, until) == 0 &&
                       keel_tls_write(stream, NULL, 0, until) == 0);
        EXCHANGE_CHECK(client_failure, 514, keel_tls_read(stream, NULL, 1, until) == KEEL_TLS_IO_FAILED &&
                       keel_tls_write(stream, NULL, 1, until) == KEEL_TLS_IO_FAILED);
        EXCHANGE_CHECK(client_failure, 465, write_tls(stream, transfer, sizeof(transfer), until));
        char received[TRANSFER_SIZE];
        EXCHANGE_CHECK(client_failure, 475, read_tls(stream, received, sizeof(received), until));
        EXCHANGE_CHECK(client_failure, 518, memcmp(received, transfer, sizeof(received)) == 0);
        char byte = 0;
        EXCHANGE_CHECK(client_failure, 520, keel_tls_read(stream, &byte, 1, until) == 0);
    } else {
        EXCHANGE_CHECK(client_failure, 523, stream == KEEL_TLS_VERIFICATION_FAILED);
    }

cleanup:
    if (stream > 0) (void)keel_tls_close(stream, client_failure.condition ? 1 : until);
    else keel_tcp_close(client);
    keel_os_thread_join(server);
    keel_tcp_close(listener);
    if (client_failure.condition || test.server_failure.condition) {
        report_exchange_failure(&client_failure);
        report_exchange_failure(&test.server_failure);
        exit(EXIT_FAILURE);
    }
}

static void require_peer_cn(int64_t handle, const char* expected) {
    const size_t length = strlen(expected);
    char name[64], untouched[sizeof(name)];
    CHECK(0, length < sizeof(name));
    CHECK(531, keel_tls_peer_cn(handle, NULL, 0) == (int64_t)length);
    memset(untouched, '?', length + 1);
    memcpy(name, untouched, length + 1);
    CHECK(533, keel_tls_peer_cn(handle, name, (int64_t)length) == KEEL_TLS_BAD_CONFIG &&
               memcmp(name, untouched, length + 1) == 0);
    CHECK(535, keel_tls_peer_cn(handle, name, (int64_t)(length + 1)) == (int64_t)length &&
               name[length] == '\0' && memcmp(name, expected, length) == 0);
}

static const char verified[] = "verified";

typedef struct {
    int64_t listener;
    int64_t port;
    uint64_t until;
    const char* client_ca;
    const char* expected_cn;
} mtls_case_t;

static void serve_mtls_case(void* arg) {
    const mtls_case_t* test = arg;
    const int64_t peer = SOCKET_AT(549, keel_tcp_accept(test->listener));
    const int64_t result = keel_tls_accept_fd_ex(peer, fixture[LEAF], fixture[LEAF_KEY],
                                                 test->client_ca, KEEL_TLS_VERSION_1_3, test->until);
    if (!test->expected_cn && result <= 0) {
        CHECK(553, result == KEEL_TLS_VERIFICATION_FAILED);
        CHECK(554, keel_net_local_port(peer) == test->port);
        keel_tcp_close(peer);
        return;
    }

    const int64_t stream = TLS_AT(557, result);
    CHECK(558, test->expected_cn != NULL);
    require_peer_cn(stream, test->expected_cn);
    CHECK(465, write_tls(stream, verified, sizeof(verified) - 1, test->until));
    CHECK(561, keel_tls_close(stream, test->until) == KEEL_TLS_OK);
}

static void test_mtls_case(const char* client_ca, const char* cert, const char* key,
                           const char* expected_cn) {
    const int64_t listener = SOCKET_AT(542, keel_tcp_listen_addr("127.0.0.1", 0));
    const int64_t port = keel_net_local_port(listener);
    const int64_t client = SOCKET_AT(544, keel_tcp_connect_addr("127.0.0.1", port));
    const uint64_t until = deadline();
    mtls_case_t test = {listener, port, until, client_ca, expected_cn};
    const keel_os_thread_t server = start_thread(serve_mtls_case, &test);

    const int64_t result = keel_tls_connect_fd_ex(client, "localhost", fixture[CA], cert, key,
                                                  KEEL_TLS_VERSION_1_3, until);
    if (expected_cn) {
        const int64_t stream = TLS_AT(570, result);
        require_peer_cn(stream, "localhost");
        char received[sizeof(verified) - 1];
        CHECK(475, read_tls(stream, received, sizeof(received), until));
        CHECK(572, memcmp(received, verified, sizeof(received)) == 0);
        (void)keel_tls_close(stream, 1);
    } else if (result > 0) {
        /* TLS 1.3 can complete locally before the client receives the rejection alert. */
        const int64_t stream = TLS_AT(575, result);
        char byte;
        CHECK(577, keel_tls_read(stream, &byte, 1, until) == KEEL_TLS_IO_FAILED);
        (void)keel_tls_close(stream, 1);
    } else {
        CHECK(580, result == KEEL_TLS_HANDSHAKE_FAILED);
    }
    keel_os_thread_join(server);
    if (result <= 0) keel_tcp_close(client);
    keel_tcp_close(listener);
}

static void test_mtls_bad_config(void) {
    const int64_t listener = SOCKET_AT(587, keel_tcp_listen_addr("127.0.0.1", 0));
    const int64_t port = keel_net_local_port(listener);
    const int64_t client = SOCKET_AT(589, keel_tcp_connect_addr("127.0.0.1", port));
    const int64_t peer = SOCKET_AT(590, keel_tcp_accept(listener));
    const struct { const char* cert; const char* key; } invalid_credentials[] = {
        {"", NULL},
        {NULL, ""},
        {"", ""},
        {fixture[CLIENT_CHAIN], NULL},
        {NULL, fixture[CLIENT_KEY]},
        {fixture[CLIENT_CHAIN], ""},
        {"", fixture[CLIENT_KEY]},
    };
    for (size_t i = 0; i < ARRAY_COUNT(invalid_credentials); ++i) {
        CHECK(601, keel_tls_connect_fd_ex(client, "localhost", fixture[CA],
                                          invalid_credentials[i].cert, invalid_credentials[i].key,
                                          KEEL_TLS_VERSION_1_3, 1) == KEEL_TLS_BAD_CONFIG);
    }

    const uint64_t until = deadline();
    CHECK(606, keel_tls_connect_fd_ex(client, "localhost", fixture[CA], fixture[CLIENT_CHAIN],
                                      fixture[UNTRUSTED_KEY], KEEL_TLS_VERSION_1_3, until) == KEEL_TLS_BAD_CONFIG);
    CHECK(609, keel_tls_accept_fd_ex(peer, fixture[LEAF], fixture[LEAF_KEY], "", KEEL_TLS_VERSION_1_3,
                                     until) == KEEL_TLS_BAD_CONFIG);
    CHECK(611, keel_tls_accept_fd_ex(peer, fixture[LEAF], fixture[LEAF_KEY], NULL, 0,
                                     until) == KEEL_TLS_BAD_CONFIG);
    keel_tcp_close(peer);
    keel_tcp_close(client);
    keel_tcp_close(listener);
}

typedef struct {
    int64_t listener;
    uint64_t until;
    bool require_tls13;
    exchange_failure_t server_failure;
} tls12_case_t;

static void serve_tls12_client(void* arg) {
    tls12_case_t* test = arg;
    int64_t peer = -1;
    int64_t stream = 0;
    EXCHANGE_CHECK(test->server_failure, 623,
                   keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)test->listener,
                                        KEEL_REACTOR_READ, NULL, test->until) == KEEL_IO_OK);
    peer = keel_tcp_accept(test->listener);
    EXCHANGE_FIXTURE(test->server_failure, 53, 626, peer, peer >= 0, "open socket");
    const int64_t result = test->require_tls13
        ? keel_tls_accept_fd_ex(peer, fixture[LEAF], fixture[LEAF_KEY], NULL,
                               KEEL_TLS_VERSION_1_3, test->until)
        : keel_tls_accept_fd(peer, fixture[LEAF], fixture[LEAF_KEY], test->until);
    if (test->require_tls13 && result <= 0) {
        EXCHANGE_CHECK(test->server_failure, 632, result == KEEL_TLS_HANDSHAKE_FAILED);
        goto cleanup;
    }

    EXCHANGE_FIXTURE(test->server_failure, 73, 635, result, result > 0, "TLS handshake");
    stream = result;
    peer = -1;
    EXCHANGE_CHECK(test->server_failure, 636, !test->require_tls13);
    const char greeting[] = "legacy TLS 1.2\n";
    EXCHANGE_CHECK(test->server_failure, 465, write_tls(stream, greeting, sizeof(greeting) - 1, test->until));
    const int32_t close_status = keel_tls_close(stream, test->until);
    stream = 0;
    EXCHANGE_CHECK(test->server_failure, 638, close_status == KEEL_TLS_OK);

cleanup:
    if (stream > 0) (void)keel_tls_close(stream, 1);
    if (peer >= 0) keel_tcp_close(peer);
}

#undef EXCHANGE_FIXTURE
#undef EXCHANGE_CHECK

static void test_tls12_client(const char* openssl, bool require_tls13) {
    const int64_t listener = SOCKET_AT(617, keel_tcp_listen_addr("127.0.0.1", 0));
    char address[64];
    const int length = snprintf(address, sizeof(address), "127.0.0.1:%" PRId64,
                                keel_net_local_port(listener));
    CHECK(0, length > 0 && (size_t)length < sizeof(address));
    tls12_case_t test = {listener, deadline(), require_tls13, {0}};
    const keel_os_thread_t server = start_thread(serve_tls12_client, &test);

    const char* argv[] = {
        openssl, "s_client", "-connect", address, "-tls1_2", "-ign_eof",
        "-CAfile", fixture[CA], "-verify_return_error", NULL,
    };
    exchange_failure_t process_failure = {0};
    int64_t exit_code = 0;
    const bool ran = openssl_exit_code(argv, &exit_code, &process_failure);
    keel_os_thread_join(server);
    keel_tcp_close(listener);
    if (test.server_failure.condition || process_failure.condition) {
        report_exchange_failure(&test.server_failure);
        report_exchange_failure(&process_failure);
        exit(EXIT_FAILURE);
    }
    CHECK(647, ran && (exit_code == 0) == !require_tls13);
}

static void test_tls_timeout(void) {
    const int64_t listener = SOCKET_AT(652, keel_tcp_listen_addr("127.0.0.1", 0));
    const int64_t client = SOCKET_AT(653, keel_tcp_connect_addr("127.0.0.1", keel_net_local_port(listener)));
    const int64_t peer = SOCKET_AT(654, keel_tcp_accept(listener));
    const uint64_t until = keel_monotonic_now_ns() + UINT64_C(150000000);
    CHECK(656, keel_tls_connect_fd(client, "localhost", fixture[CA], until) == KEEL_TLS_TIMED_OUT);
    keel_tcp_close(peer);
    keel_tcp_close(client);
    keel_tcp_close(listener);
}

typedef struct {
    int64_t listener;
    bool reply;
    keel_completion_t client_closed;
} tls_shutdown_case_t;

static void serve_tls_shutdown(void* arg) {
    tls_shutdown_case_t* test = arg;
    const int64_t fd = SOCKET_AT(0, keel_tcp_accept(test->listener));
    const uint64_t until = deadline();
    const int64_t tls = TLS_AT(0, keel_tls_accept_fd(fd, fixture[LEAF], fixture[LEAF_KEY], until));
    CHECK(0, write_tls(tls, "x", 1, until));
    char byte;
    CHECK(0, keel_tls_read(tls, &byte, 1, until) == 0);
    if (test->reply) {
        CHECK(0, keel_reactor_sleep_ns(keel_default_reactor(), UINT64_C(20000000), NULL) == KEEL_IO_OK);
        CHECK(0, keel_tls_close(tls, until) == KEEL_TLS_OK);
    } else {
        CHECK(0, keel_completion_wait(&test->client_closed, NULL, (int64_t)until) == KEEL_WAIT_OK);
        CHECK(0, keel_tls_close(tls, 1) == KEEL_TLS_TIMED_OUT);
    }
}

static void test_tls_shutdown(bool reply) {
    tls_shutdown_case_t test = {
        .listener = SOCKET_AT(0, keel_tcp_listen_addr("127.0.0.1", 0)),
        .reply = reply,
    };
    keel_completion_init(&test.client_closed);
    const keel_os_thread_t peer = start_thread(serve_tls_shutdown, &test);
    const int64_t fd = SOCKET_AT(0, keel_tcp_connect_addr("127.0.0.1", keel_net_local_port(test.listener)));
    const uint64_t until = deadline();
    const int64_t tls = TLS_AT(0, keel_tls_connect_fd(fd, "localhost", fixture[CA], until));
    char byte;
    CHECK(0, keel_tls_read(tls, &byte, 1, until) == 1 && byte == 'x');
    const uint64_t close_deadline = reply ? until : keel_monotonic_now_ns() + UINT64_C(100000000);
    CHECK(0, keel_tls_close_graceful(tls, close_deadline) == (reply ? KEEL_TLS_OK : KEEL_TLS_TIMED_OUT));
    keel_completion_complete(&test.client_closed);
    keel_os_thread_join(peer);
    keel_tcp_close(test.listener);
}

typedef struct {
    int64_t listener;
    bool stale_readiness;
    keel_completion_t send_first;
    keel_completion_t first_sent;
    keel_completion_t send_next;
} tls_keep_alive_server_t;

static void serve_tls_keep_alive(void* arg) {
    tls_keep_alive_server_t* server = arg;
    const int64_t peer = SOCKET_AT(0, keel_tcp_accept(server->listener));
    const uint64_t until = deadline();
    const int64_t tls = TLS_AT(0, keel_tls_accept_fd_ex(peer, fixture[LEAF], fixture[LEAF_KEY], NULL,
                                                       KEEL_TLS_VERSION_1_3, until));
    if (server->stale_readiness) {
        CHECK(0, write_tls(tls, "x", 1, until));
        CHECK(0, keel_completion_wait(&server->send_first, NULL, (int64_t)until) == KEEL_WAIT_OK);
    }
    CHECK(0, write_tls(tls, "first", 5, until));
    keel_completion_complete(&server->first_sent);
    CHECK(0, keel_completion_wait(&server->send_next, NULL, (int64_t)until) == KEEL_WAIT_OK);
    if (server->stale_readiness) CHECK(0, write_tls(tls, "secondthird", 11, until));
    CHECK(0, keel_tls_close(tls, until) == KEEL_TLS_OK);
}

typedef struct {
    int64_t wire;
    int64_t count;
    keel_completion_t started;
} tls_keep_alive_scan_t;

static void scan_tls_keep_alive(void* arg) {
    tls_keep_alive_scan_t* scan = arg;
    keel_completion_complete(&scan->started);
    scan->count = keel_http_wire_scan_begin(scan->wire, 0, 6);
}

static uint64_t tls_read_buffer_checkouts(void) {
    const keel_http_buf_pool_stats_t stats = keel_http_buf_pool_stats();
    return stats.total_allocated + stats.total_reused;
}

static void test_tls_keep_alive_buffer(bool stale_readiness) {
    tls_keep_alive_server_t server = {
        .listener = SOCKET_AT(0, keel_tcp_listen_addr("127.0.0.1", 0)),
        .stale_readiness = stale_readiness,
    };
    keel_completion_init(&server.send_first);
    keel_completion_init(&server.first_sent);
    keel_completion_init(&server.send_next);
    const keel_os_thread_t peer = start_thread(serve_tls_keep_alive, &server);
    const int64_t fd = SOCKET_AT(0, keel_tcp_connect_addr("127.0.0.1", keel_net_local_port(server.listener)));
    const int64_t tls = TLS_AT(0, keel_tls_connect_fd(fd, "localhost", fixture[CA], deadline()));
    const int64_t wire = keel_http_wire_try_open(fd, tls, "localhost");
    CHECK(0, wire > 0);
    keel_http_wire_timeouts(wire, 0, UINT64_C(8000000000));
    if (!stale_readiness) {
        CHECK(0, keel_completion_wait(&server.first_sent, NULL, (int64_t)deadline()) == KEEL_WAIT_OK);
    }
    CHECK(0, keel_http_wire_wait_readable(wire) == 1);
    if (stale_readiness) {
        /* Session tickets need not arrive until the first write. Drain a
         * known record after readiness so the scanner must release its
         * buffer and park again regardless of the TLS provider. */
        char byte;
        CHECK(0, read_tls(tls, &byte, 1, deadline()) && byte == 'x');
        const uint64_t before = tls_read_buffer_checkouts();
        tls_keep_alive_scan_t scan = {.wire = wire};
        keel_completion_init(&scan.started);
        const keel_os_thread_t reader = start_thread(scan_tls_keep_alive, &scan);
        const uint64_t until = deadline();
        while (tls_read_buffer_checkouts() == before) {
            CHECK(0, keel_monotonic_now_ns() < until);
            CHECK(0, keel_reactor_sleep_ns(keel_default_reactor(), UINT64_C(1000000), NULL) == KEEL_IO_OK);
        }
        CHECK(0, keel_reactor_sleep_ns(keel_default_reactor(), UINT64_C(20000000), NULL) == KEEL_IO_OK);
        CHECK(0, keel_http_buf_pool_stats().checked_out == 0);
        keel_completion_complete(&server.send_first);
        keel_os_thread_join(reader);
        CHECK(0, scan.count == 5);
    } else {
        CHECK(0, keel_http_wire_scan_begin(wire, 0, 5) == 5);
    }
    const char* first = keel_http_wire_scan_take(wire, 5);
    CHECK(0, text_equals(first, "first"));
    free((void*)first);

    if (!stale_readiness) {
        /* The initial fill consumed the readiness hint. An idle scan must wait
         * out its deadline without even briefly borrowing another buffer. */
        const uint64_t before = tls_read_buffer_checkouts();
        keel_http_wire_timeouts(wire, 0, UINT64_C(30000000));
        CHECK(0, keel_http_wire_scan_begin(wire, 0, 5) == KEEL_HTTP_TIMED_OUT);
        CHECK(0, tls_read_buffer_checkouts() == before);
        keel_completion_complete(&server.send_next);
        keel_os_thread_join(peer);
        keel_http_wire_destroy(wire);
        keel_tcp_close(server.listener);
        return;
    }

    tls_keep_alive_scan_t scan = {.wire = wire};
    keel_completion_init(&scan.started);
    const keel_os_thread_t reader = start_thread(scan_tls_keep_alive, &scan);
    CHECK(0, keel_completion_wait(&scan.started, NULL, (int64_t)deadline()) == KEEL_WAIT_OK);
    CHECK(0, keel_reactor_sleep_ns(keel_default_reactor(), UINT64_C(20000000), NULL) == KEEL_IO_OK);
    CHECK(0, keel_http_buf_pool_stats().checked_out == 0);
    keel_completion_complete(&server.send_next);
    keel_os_thread_join(reader);
    CHECK(0, scan.count == 11);
    const char* second = keel_http_wire_scan_take(wire, 6);
    CHECK(0, text_equals(second, "second"));
    free((void*)second);
    CHECK(0, keel_http_wire_scan_begin(wire, 0, 5) == 5);
    const char* third = keel_http_wire_scan_take(wire, 5);
    CHECK(0, text_equals(third, "third"));
    free((void*)third);
    CHECK(0, keel_http_buf_pool_stats().checked_out == 0);
    keel_http_wire_destroy(wire);
    keel_os_thread_join(peer);
    keel_tcp_close(server.listener);
}

static void test_tls(void) {
#if defined(KEEL_TEST_STATIC_MUSL)
    CHECK(0, keel_tls_backend_status() == KEEL_TLS_OK);
#else
    if (keel_tls_backend_status() != KEEL_TLS_OK) {
        puts("TLS exchange skipped: OpenSSL 3 backend unavailable");
        return;
    }
#endif
    create_scratch();
    const char* openssl = openssl_cli();
    if (!openssl) {
        puts("TLS exchange skipped: OpenSSL CLI unavailable");
        return;
    }

    create_certificates(openssl);
    test_tls_case("localhost", fixture[CA], true);
    test_tls_case("127.0.0.1", fixture[CA], true);
    test_tls_keep_alive_buffer(false);
    test_tls_keep_alive_buffer(true);
    test_tls_shutdown(true);
    test_tls_shutdown(false);
    test_tls_case("localhost", NULL, false);
    test_tls_case("wrong.localhost", fixture[CA], false);

    /* Trust the issuing CA by default, then provide an explicit unrelated CA. */
    char* saved = save_test_env("SSL_CERT_FILE");
    set_test_env("SSL_CERT_FILE", fixture[CA]);
    test_tls_case("localhost", NULL, true);
    test_tls_case("localhost", fixture[OTHER_CA], false);
    set_test_env("SSL_CERT_FILE", saved);
    free(saved);

    test_mtls_bad_config();
    test_mtls_case(fixture[CA], fixture[CLIENT_CHAIN], fixture[CLIENT_KEY], "keel-client");
    test_mtls_case(fixture[CA], NULL, NULL, NULL);
    test_mtls_case(fixture[CA], fixture[UNTRUSTED], fixture[UNTRUSTED_KEY], NULL);
    test_mtls_case(fixture[OTHER_CA], fixture[UNTRUSTED], fixture[UNTRUSTED_KEY], "keel-untrusted");
    test_tls12_client(openssl, false);
    test_tls12_client(openssl, true);
    test_tls_timeout();
}

int main(void) {
    test_bytes();
    test_egress_allowlist();
    test_deny_all_egress();
    /* These tests intercept getaddrinfo() to assert system fallback, egress, and offload pool contracts. */
    char* saved_dns_mode = save_test_env("KOVA_DNS_MODE");
    set_test_env("KOVA_DNS_MODE", "system");
    test_bind_dns_authority();
    test_dns();
#if defined(__APPLE__) || defined(__linux__)
    test_dns_slow_isolation();
#endif
    set_test_env("KOVA_DNS_MODE", saved_dns_mode);
    free(saved_dns_mode);
    test_network("0.0.0.0", "127.0.0.1", "localhost");
    test_network("::", "::1", "::1");
    test_tcp_recv_string_oom();
    test_disabled();
    test_tls();
    puts("Bytes, public TCP/UDP, DNS, and dynamic TLS tests passed");
    return EXIT_SUCCESS;
}
