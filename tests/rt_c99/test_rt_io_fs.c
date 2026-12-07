#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_fs.h"
#include "keel/runtime/rt_io.h"
#include "keel/runtime/rt_keel_abi.h"
#include <errno.h>
#include <inttypes.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#if defined(_WIN32)
#include <winioctl.h>
#include <wchar.h>
#else
#include <dirent.h>
#include <fcntl.h>
#include <ftw.h>
#include <netinet/in.h>
#include <signal.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>
#endif
extern void* keel_arena_create(int64_t capacity);
extern void keel_arena_destroy(void* arena);
#define ARRAY_COUNT(array) (sizeof(array) / sizeof((array)[0]))
#define MS(value) (UINT64_C(1000000) * (value))
#define SECOND_NS UINT64_C(1000000000)
static uint64_t deadline_after(unsigned seconds) { return keel_monotonic_now_ns() + seconds * SECOND_NS; }
static bool ws_spawned(keel_ws_sched_t* sched, keel_coro_fn_t fn, void* state) { return keel_ws_sched_spawn(sched, fn, state) == KEEL_SPAWN_OK; }
static bool local_spawned(keel_local_sched_t* sched, keel_coro_fn_t fn, void* state) { return keel_local_sched_spawn(sched, fn, state) == KEEL_SPAWN_OK; }
static const char reactor_payload[] = "reactor payload";
static void fail(int line, const char* expression) { fprintf(stderr, "%s:%d: %s\n", __FILE__, line, expression); fflush(stderr); _Exit(EXIT_FAILURE); }
#define CHECK(...) do { if (!(__VA_ARGS__)) fail(__LINE__, #__VA_ARGS__); } while (0)
/* The test handshakes must also work on raw threads and in switch observers.
 * Keep their waits separate from the runtime's cooperative wait queues. */
typedef unsigned test_signal_t;
static keel_os_mutex_t signal_mutex;
static keel_os_cond_t signal_changed;
static void signal_post(test_signal_t* signal) {
    keel_os_mutex_lock(&signal_mutex); ++*signal; keel_os_cond_broadcast(&signal_changed); keel_os_mutex_unlock(&signal_mutex);
}
static bool signal_take(test_signal_t* signal, uint64_t timeout_ns) {
    uint64_t deadline = timeout_ns ? keel_monotonic_now_ns() + timeout_ns : 0; keel_os_mutex_lock(&signal_mutex);
    while (!*signal && deadline && keel_os_cond_wait(&signal_changed, &signal_mutex, deadline)) {}
    bool acquired = *signal != 0;
    if (acquired) --*signal;
    keel_os_mutex_unlock(&signal_mutex);
    return acquired;
}
typedef struct { unsigned arrived; unsigned generation; } test_barrier_t;
static void barrier_wait(test_barrier_t* barrier, unsigned participants) {
    keel_os_mutex_lock(&signal_mutex); unsigned generation = barrier->generation;
    if (++barrier->arrived == participants) {
        barrier->arrived = 0; ++barrier->generation; keel_os_cond_broadcast(&signal_changed);
    } else {
        while (barrier->generation == generation) keel_os_cond_wait(&signal_changed, &signal_mutex, 0);
    }
    keel_os_mutex_unlock(&signal_mutex);
}
static keel_os_thread_t start_thread(keel_os_thread_fn_t fn, void* arg) {
    keel_os_thread_t thread; CHECK(keel_os_thread_start(&thread, fn, arg));
    return thread;
}
static void sleep_us(unsigned us) {
#if defined(_WIN32)
    Sleep((us + 999) / 1000);
#else
    struct timespec remaining = {us / 1000000, (long)(us % 1000000) * 1000};
    while (nanosleep(&remaining, &remaining) != 0) CHECK(errno == EINTR);
#endif
}
static bool text_equals(const char* actual, const char* expected) { return actual && strcmp(actual, expected) == 0; }
static keel_attenuation_cap_t push_cap(uint64_t mask) { return keel_cap_push_attenuated((keel_attenuation_cap_t){mask}); }
static int64_t trap_attenuated_closure(void* arg) {
    keel_cap_push_attenuated(*(keel_attenuation_cap_t*)arg); CHECK(keel_cap_current().mask == 0); keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "attenuated closure trap");
    return 0;
}

static void test_attenuation_cap(void) {
    const keel_attenuation_cap_t ambient = keel_cap_current(); keel_domain_t domain;
    keel_domain_boot_with_cap(&domain, 1, 0, 1,
                              (keel_attenuation_cap_t){KEEL_CAP_FS_READ | KEEL_CAP_FS_WRITE});
    keel_context_frame_t** frame_slot = keel_current_frame_slot(); keel_context_frame_t* saved_frame = *frame_slot; keel_context_frame_t frame = *saved_frame; frame.domain = &domain;
    *frame_slot = &frame;
    keel_attenuation_cap_t creation =
        push_cap(KEEL_CAP_FS_READ | KEEL_CAP_NET_EGRESS);
    keel_attenuation_cap_t captured = keel_cap_snapshot(); CHECK(captured.mask == KEEL_CAP_FS_READ); keel_cap_pop(creation); keel_cap_scope_t invocation;
    keel_cap_scope_push(&invocation, captured); keel_attenuation_cap_t nested = push_cap(UINT64_MAX); CHECK(keel_cap_require(KEEL_CAP_FS_READ) && !keel_cap_require(KEEL_CAP_FS_WRITE));
    keel_cap_pop(nested); keel_cap_scope_pop(&invocation); keel_attenuation_cap_t caller = push_cap(KEEL_CAP_FS_WRITE); CHECK(keel_cap_intersect(captured, keel_cap_current()).mask == 0);
    keel_trap_info_t trap = {0}; CHECK(!keel_rt_isolate_call(trap_attenuated_closure, &captured, NULL, NULL, NULL, &trap) && trap.kind == KEEL_TRAP_KIND_EXPLICIT_PANIC);
    CHECK(keel_cap_current().mask == KEEL_CAP_FS_WRITE); keel_cap_pop(caller);
    *frame_slot = saved_frame;
    CHECK(keel_cap_current().mask == ambient.mask);
}
enum { budget_workers = 16, budget_charge = 3, budget_root_limit = 22, budget_rounds = 32 };
typedef struct { test_barrier_t phase; _Atomic int64_t granted; } budget_test_t;
typedef struct { budget_test_t* test; keel_budget_ledger_t child; } budget_worker_t;
static void charge_child_budget(void* arg) {
    budget_worker_t* worker = arg; budget_test_t* test = worker->test; keel_budget_ledger_t* child = &worker->child;
    for (unsigned round = 0; round < budget_rounds; ++round) {
        barrier_wait(&test->phase, budget_workers + 1); bool charged = keel_budget_ledger_try_charge(child, budget_charge);
        if (charged) CHECK(atomic_fetch_add(&test->granted, budget_charge) + budget_charge <= budget_root_limit);
        CHECK(keel_budget_ledger_used(child) == (charged ? budget_charge : 0)); barrier_wait(&test->phase, budget_workers + 1); barrier_wait(&test->phase, budget_workers + 1);
        if (charged) CHECK(keel_budget_ledger_release(child, budget_charge));
        barrier_wait(&test->phase, budget_workers + 1);
    }
}
static void test_hierarchical_budget(void) {
    keel_domain_t domain; keel_domain_boot(&domain, 1, budget_root_limit, 1); keel_budget_ledger_t group; keel_budget_ledger_init(&group, &domain.budget_ledger, 100); budget_test_t test = {0};
    budget_worker_t children[budget_workers]; keel_os_thread_t workers[budget_workers];
    for (size_t i = 0; i < budget_workers; ++i) {
        children[i].test = &test; keel_budget_ledger_init(&children[i].child, &group, budget_charge); workers[i] = start_thread(charge_child_budget, &children[i]);
    }
    for (unsigned round = 0; round < budget_rounds; ++round) {
        atomic_store(&test.granted, 0); barrier_wait(&test.phase, budget_workers + 1); barrier_wait(&test.phase, budget_workers + 1);
        CHECK(atomic_load(&test.granted) == 21 && keel_budget_ledger_used(&group) == 21 && keel_domain_budget_used(&domain) == 21); CHECK(keel_budget_ledger_remaining(&group) == 1);
        CHECK(!keel_budget_ledger_release(&group, 1)); barrier_wait(&test.phase, budget_workers + 1); barrier_wait(&test.phase, budget_workers + 1);
        CHECK(keel_budget_ledger_used(&group) == 0 && keel_domain_budget_used(&domain) == 0);
    }
    for (size_t i = 0; i < budget_workers; ++i) keel_os_thread_join(workers[i]);
    keel_task_scope_t legacy; keel_task_scope_init(&legacy, &domain, 0, 0, budget_root_limit); CHECK(keel_task_budget_charge(&legacy, budget_root_limit));
    CHECK(!keel_budget_ledger_try_charge(&children[0].child, 1)); CHECK(keel_task_budget_release(&legacy, budget_root_limit) && keel_domain_budget_used(&domain) == 0);
    keel_domain_shutdown(&domain);
}
typedef struct { intptr_t reader; intptr_t writer; } io_pair_t;
#if defined(_WIN32)
typedef SOCKET test_socket_t;
#else
typedef int test_socket_t;
#endif
static io_pair_t make_io_pair(void) {
#if defined(_WIN32)
    const SOCKET listener = socket(AF_INET, SOCK_STREAM, 0); CHECK(listener != INVALID_SOCKET); struct sockaddr_in addr = {0}; addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK); int size = sizeof(addr);
    CHECK(bind(listener, (struct sockaddr*)&addr, size) == 0 && getsockname(listener, (struct sockaddr*)&addr, &size) == 0 && listen(listener, 1) == 0);
    const SOCKET writer = socket(AF_INET, SOCK_STREAM, 0); CHECK(writer != INVALID_SOCKET && connect(writer, (struct sockaddr*)&addr, size) == 0);
    const SOCKET reader = accept(listener, NULL, NULL); closesocket(listener); CHECK(reader != INVALID_SOCKET);
    return (io_pair_t){(intptr_t)reader, (intptr_t)writer};
#else
    int fds[2]; CHECK(pipe(fds) == 0);
    return (io_pair_t){fds[0], fds[1]};
#endif
}
static void write_payload(intptr_t fd, const char* payload) {
    size_t remaining = strlen(payload);
    while (remaining) {
#if defined(_WIN32)
        int n = send((SOCKET)fd, payload, (int)remaining, 0);
#else
        ssize_t n = write((int)fd, payload, remaining);
#endif
        CHECK(n > 0); payload += n; remaining -= (size_t)n;
    }
}
static void read_payload(intptr_t fd) {
    char bytes[sizeof(reactor_payload) - 1]; size_t received = 0;
    while (received < sizeof(bytes)) {
#if defined(_WIN32)
        int n = recv((SOCKET)fd, bytes + received, (int)(sizeof(bytes) - received), 0);
#else
        ssize_t n = read((int)fd, bytes + received, sizeof(bytes) - received);
#endif
        CHECK(n > 0); received += (size_t)n;
    }
    CHECK(memcmp(bytes, reactor_payload, sizeof(bytes)) == 0);
}
static void before_park(void* arg, keel_switch_stage_t stage) { if (stage == KEEL_SWITCH_BEFORE_PARK) signal_post(arg); }
typedef struct {
    keel_reactor_t* reactor; intptr_t fd; keel_cancel_state_t* cancel; test_signal_t parking; test_signal_t readable; test_signal_t done; keel_io_err_t result;
} read_wait_t;
static read_wait_t make_read_wait(keel_reactor_t* reactor, intptr_t fd, keel_cancel_state_t* cancel) {
    return (read_wait_t){.reactor = reactor, .fd = fd, .cancel = cancel, .result = KEEL_IO_OTHER};
}
static void wait_for_read(void* arg) {
    read_wait_t* wait = arg; keel_carrier_set_switch_observer(before_park, &wait->parking);
    wait->result = keel_reactor_wait_fd(wait->reactor, wait->fd, KEEL_REACTOR_READ,
                                        wait->cancel, deadline_after(4));
    keel_carrier_set_switch_observer(NULL, NULL);
    if (wait->result == KEEL_IO_OK) {
        signal_post(&wait->readable); read_payload(wait->fd);
    }
    signal_post(&wait->done);
}
static void heartbeat(void* arg) { signal_post(arg); }
static void signal_first_park(void* arg, keel_switch_stage_t stage) {
    if (stage != KEEL_SWITCH_BEFORE_PARK) return;
    keel_carrier_set_switch_observer(NULL, NULL); signal_post(arg);
}
typedef struct {
    int64_t listener, client, server; char* payload; size_t payload_size; test_signal_t accepting, receiving, sending;
} tcp_transfer_t;
static void tcp_accept_and_receive(void* arg) {
    tcp_transfer_t* test = arg; keel_carrier_set_switch_observer(signal_first_park, &test->accepting); test->server = keel_tcp_accept(test->listener); CHECK(test->server >= 0);
    keel_carrier_set_switch_observer(signal_first_park, &test->receiving); const char* text = keel_tcp_recv_str(test->server, 128); CHECK(text_equals(text, "ready")); free((char*)text);
}
static void tcp_write_transfer(void* arg) {
    tcp_transfer_t* test = arg;
    keel_carrier_set_switch_observer(signal_first_park, &test->sending);
    // Keep writes below the send buffer so Winsock can queue several bursts.
    const size_t burst = 8 * 1024;
    for (size_t sent = 0; sent < test->payload_size;) {
        size_t remaining = test->payload_size - sent;
        size_t size = remaining < burst ? remaining : burst;
        CHECK(keel_tcp_send_bytes(test->client, test->payload + sent, (int64_t)size) == (int64_t)size);
        sent += size;
    }
    keel_carrier_set_switch_observer(NULL, NULL);
}
static void tcp_read_transfer(void* arg) {
    tcp_transfer_t* test = arg; size_t received = 0, largest = 0;
    while (received < test->payload_size) {
        const char* chunk = keel_tcp_recv_str(test->server, 256 * 1024); size_t size = chunk ? strlen(chunk) : 0;
        CHECK(size && size <= test->payload_size - received && memcmp(test->payload + received, chunk, size) == 0);
        if (size > largest) largest = size;
        received += size; free((char*)chunk);
    }
    CHECK(largest > 4096);
}

static void test_socket_reactor(size_t workers) {
    tcp_transfer_t state = {
        .listener = keel_tcp_listen_loopback(0), .client = -1, .server = -1,
#if defined(_WIN32)
        .payload_size = 16 * 1024 * 1024,
#else
        .payload_size = 2 * 1024 * 1024,
#endif
    }; CHECK(state.listener >= 0);
#if !defined(_WIN32)
    CHECK((fcntl((int)state.listener, F_GETFL) & O_NONBLOCK) != 0);
#else
    // Bound the listener's receive window before the handshake.
    const int receive_buffer = 64 * 1024;
    CHECK(setsockopt((test_socket_t)state.listener, SOL_SOCKET, SO_RCVBUF,
                     (const char*)&receive_buffer, sizeof(receive_buffer)) == 0);
#endif
    int64_t port = keel_tcp_local_port(state.listener); CHECK(port > 0); state.payload = malloc(state.payload_size + 1); CHECK(state.payload);
    for (size_t i = 0; i < state.payload_size; ++i) state.payload[i] = (char)('a' + i % 26);
    state.payload[state.payload_size] = '\0'; keel_ws_sched_t* sched = keel_ws_sched_create(workers, 8); CHECK(sched);
    CHECK(ws_spawned(sched, tcp_accept_and_receive, &state) && signal_take(&state.accepting, 2 * SECOND_NS)); state.client = keel_tcp_connect_loopback(port);
    CHECK(state.client >= 0 &&
          signal_take(&state.receiving, 2 * SECOND_NS)); CHECK(keel_tcp_send_str(state.client, "ready") == 5); CHECK(keel_ws_sched_wait_idle(sched, deadline_after(5)));
#if defined(_WIN32)
    CHECK(setsockopt((test_socket_t)state.server, SOL_SOCKET, SO_RCVBUF,
                     (const char*)&receive_buffer, sizeof(receive_buffer)) == 0);
#endif
    const int socket_buffer = 16 * 1024; CHECK(setsockopt((test_socket_t)state.client, SOL_SOCKET, SO_SNDBUF, (const char*)&socket_buffer, sizeof(socket_buffer)) == 0);
    CHECK(ws_spawned(sched, tcp_write_transfer, &state) && signal_take(&state.sending, 2 * SECOND_NS)); CHECK(ws_spawned(sched, tcp_read_transfer, &state));
    CHECK(keel_ws_sched_wait_idle(sched, deadline_after(5))); keel_tcp_close(state.server); keel_tcp_close(state.client); keel_tcp_close(state.listener); keel_ws_sched_destroy(sched);
    free(state.payload);
}
typedef struct { int64_t fd; test_signal_t parking; } udp_receive_t;
static void udp_receive_pair(void* arg) {
    udp_receive_t* receive = arg; keel_carrier_set_switch_observer(signal_first_park, &receive->parking); const char* first = keel_udp_recv_from(receive->fd, 2048);
    const char* second = keel_udp_recv_from(receive->fd, 2048); CHECK(text_equals(first, "datagram") && text_equals(second, "second")); free((char*)first); free((char*)second);
}
static void test_udp_reactor(void) {
    udp_receive_t receiver = {.fd = keel_udp_bind_loopback(0)}; int64_t sender = keel_udp_bind_loopback(0); int64_t port = keel_udp_local_port(receiver.fd);
    CHECK(receiver.fd >= 0 && sender >= 0 && port > 0); keel_ws_sched_t* sched = keel_ws_sched_create(1, 4); CHECK(sched);
    CHECK(ws_spawned(sched, udp_receive_pair, &receiver) && signal_take(&receiver.parking, 2 * SECOND_NS));
    CHECK(keel_udp_send_to_loopback(sender, port, "datagram", 8) == 8 &&
          keel_udp_send_to_loopback(sender, port, "second", 6) == 6); CHECK(keel_ws_sched_wait_idle(sched, deadline_after(5)));
    keel_ws_sched_destroy(sched); keel_udp_close(sender); keel_udp_close(receiver.fd);
}
static char* repeated_text(const char* prefix, char fill, size_t count, const char* suffix) {
    size_t prefix_size = strlen(prefix); size_t suffix_size = strlen(suffix); char* text = malloc(prefix_size + count + suffix_size + 1); CHECK(text); memcpy(text, prefix, prefix_size);
    memset(text + prefix_size, fill, count); memcpy(text + prefix_size + count, suffix, suffix_size + 1);
    return text;
}
static char* join_text(const char* const* parts, size_t count) {
    size_t size = 0;
    for (size_t i = 0; i < count; ++i) size += strlen(parts[i]);
    char* text = malloc(size + 1); CHECK(text); char* next = text;
    for (size_t i = 0; i < count; ++i) {
        size_t len = strlen(parts[i]); memcpy(next, parts[i], len); next += len;
    }
    *next = '\0';
    return text;
}
static keel_chunk_mgr_t* create_arena(int64_t size) {
    keel_chunk_mgr_t* arena = keel_chunk_mgr_create(size); CHECK(arena);
    return arena;
}
static const int64_t http_limit = 128 * 1024;
static const char http_get[] = "GET /health HTTP/1.1\r\nHost: localhost\r\n\r\n";
static const char keep_alive_response[] =
    "HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: keep-alive\r\n\r\nok";
enum { persistent_exchanges = 2000, large_http_body_size = 72 * 1024 };
static char* large_http_request(char fill) {
    char header[128];
    int len = snprintf(header, sizeof(header),
                       "POST /echo HTTP/1.1\r\nHost: localhost\r\ncOnTeNt-LeNgTh:\t%d \r\n\r\n",
                       large_http_body_size);
    CHECK(len > 0 && (size_t)len < sizeof(header));
    return repeated_text(header, fill, large_http_body_size, "");
}
typedef struct { int64_t listener; const char* large_request; const char* pipeline; } http_exchange_t;
static void persistent_http_server(void* arg) {
    const http_exchange_t* state = arg; int64_t stream = keel_tcp_accept(state->listener); CHECK(stream >= 0);
    for (int i = 0; i < persistent_exchanges + 2; ++i) {
        keel_chunk_mgr_t* arena = create_arena(http_limit); keel_mem_push(arena); const char* wire = keel_tcp_recv_http(stream, http_limit);
        const char* expected = i == persistent_exchanges ? state->large_request : http_get;
        CHECK(text_equals(wire, expected) && keel_chunk_validate((keel_managed_ref_t){(char*)wire, arena->generation}));
        CHECK(keel_tcp_send_str(stream, keep_alive_response) == (int64_t)sizeof(keep_alive_response) - 1); keel_mem_pop(); keel_chunk_mgr_dispose(arena);
    }
    const char* eof = keel_tcp_recv_http(stream, http_limit); CHECK(eof && !*eof); keel_tcp_close(stream);
}
static void receive_persistent_response(int64_t stream) {
    const char* wire = keel_tcp_recv_http(stream, http_limit); CHECK(text_equals(wire, keep_alive_response)); free((char*)wire);
}
static void persistent_http_client(void* arg) {
    const http_exchange_t* state = arg; int64_t stream = keel_tcp_connect_loopback(keel_tcp_local_port(state->listener)); CHECK(stream >= 0);
    for (int i = 0; i < persistent_exchanges; ++i) {
        CHECK(keel_tcp_send_str(stream, http_get) == (int64_t)sizeof(http_get) - 1); receive_persistent_response(stream);
    }
    CHECK(keel_tcp_send_str(stream, state->pipeline) == (int64_t)strlen(state->pipeline)); receive_persistent_response(stream); receive_persistent_response(stream); keel_tcp_close(stream);
}

static void test_http_keep_alive(void) {
    int64_t listener = keel_tcp_listen_loopback(0); char* large_request = large_http_request('x'); char* pipeline = join_text((const char*[]){large_request, http_get}, 2);
    http_exchange_t test = {listener, large_request, pipeline}; CHECK(test.listener >= 0); size_t baseline = keel_global_chunk_pool_stats().checked_out;
    keel_ws_sched_t* sched = keel_ws_sched_create(1, 4); CHECK(sched);
    CHECK(ws_spawned(sched, persistent_http_server, &test) && ws_spawned(sched, persistent_http_client, &test) && keel_ws_sched_wait_idle(sched, deadline_after(15)));
    keel_ws_sched_destroy(sched); keel_tcp_close(test.listener); CHECK(keel_global_chunk_pool_stats().checked_out == baseline); free(pipeline); free(large_request);
}
static void test_http_incomplete_message(void) {
    const int64_t listener = keel_tcp_listen_loopback(0); const int64_t client = keel_tcp_connect_loopback(keel_tcp_local_port(listener)); const int64_t server = keel_tcp_accept(listener);
    CHECK(client >= 0 && server >= 0); const char partial[] = "POST / HTTP/1.1\r\nHost: localhost\r\nContent-Length: 4\r\n\r\nab";
    CHECK(keel_tcp_send_str(client, partial) == (int64_t)sizeof(partial) - 1); keel_tcp_close(client); CHECK(!keel_tcp_recv_http(server, 4096)); keel_tcp_close(server); keel_tcp_close(listener);
}
typedef struct { int64_t client; int64_t conn; } http_pair_t;
static http_pair_t open_http_pair(int64_t listener) {
    const int64_t client = keel_tcp_connect_loopback(keel_tcp_local_port(listener)); const int64_t server = keel_tcp_accept(listener); CHECK(client >= 0 && server >= 0);
    const int64_t conn = keel_http_conn_create(server); CHECK(conn != 0);
    return (http_pair_t){client, conn};
}
static void send_http_bytes(int64_t fd, const char* data, size_t size) { CHECK(keel_tcp_send_bytes(fd, data, (int64_t)size) == (int64_t)size); }
static void send_http(int64_t fd, const char* text) { send_http_bytes(fd, text, strlen(text)); }
static void expect_http(const char* wire, const char* expected) { CHECK(text_equals(wire, expected)); free((char*)wire); }
static void reject_legacy_http(int64_t listener, const char* message, bool response) {
    const http_pair_t pair = open_http_pair(listener); send_http(pair.client, message); const int64_t fd = keel_http_conn_fd(pair.conn);
    const char* wire = response ? keel_tcp_recv_http_response(fd, http_limit, 0)
                                : keel_tcp_recv_http(fd, http_limit);
    CHECK(!wire); keel_http_conn_destroy(pair.conn); keel_tcp_close(pair.client);
}
static void test_http_header_syntax(void) {
    const int64_t listener = keel_tcp_listen_loopback(0); CHECK(listener >= 0); const http_pair_t pair = open_http_pair(listener); const int64_t client = keel_http_conn_create(pair.client);
    CHECK(client != 0); const int64_t server_fd = keel_http_conn_fd(pair.conn); const char request[] = "GET / HTTP/1.1\r\nHost: localhost\r\nX_Request_Id: 1\r\n\r\n";
    const char response[] = "HTTP/1.1 200 OK\r\nX_Request_Id: 1\r\nContent-Length: 2\r\n\r\nok"; send_http(pair.client, request);
    expect_http(keel_http_conn_recv_http(pair.conn, http_limit), request); send_http(server_fd, response); expect_http(keel_http_conn_recv_http_response(client, http_limit, 0), response);
    keel_http_conn_destroy(client); keel_http_conn_destroy(pair.conn); reject_legacy_http(listener, "GET / HTTP/1.1\r\nHost: local\nhost\r\n\r\n", false);
    reject_legacy_http(listener, "HTTP/1.1 200 OK\r\nX_Request_Id: 1\n2\r\nContent-Length: 0\r\n\r\n", true); keel_tcp_close(listener);
}
typedef struct { int64_t fd; const char* text; } http_send_t;
static void send_http_fragments(void* arg) {
    const http_send_t* sender = arg;
    for (const char* byte = sender->text; *byte; ++byte) {
        send_http_bytes(sender->fd, byte, 1); sleep_us(250);
    }
}
static void send_http_and_close(void* arg) { const http_send_t* sender = arg; send_http(sender->fd, sender->text); keel_tcp_close(sender->fd); }
static void test_buffered_http_requests(void) {
    const int64_t listener = keel_tcp_listen_loopback(0); CHECK(listener >= 0); const http_pair_t pair = open_http_pair(listener);
    const char post[] = "POST /echo HTTP/1.1\r\nHost: localhost\r\nContent-Length: 4\r\n\r\ndata"; const char* messages[] = {http_get, post, http_get};
    char* burst = join_text(messages, ARRAY_COUNT(messages)); size_t burst_size = strlen(burst); CHECK(send((test_socket_t)pair.client, burst, (int)burst_size, 0) == (int)burst_size);
    free(burst);
    for (size_t i = 0; i < ARRAY_COUNT(messages); ++i) expect_http(keel_http_conn_recv_http(pair.conn, http_limit), messages[i]);
    // Force separate read episodes, including inside the CRLF separator and body.
    http_send_t fragment_send = {pair.client, post}; keel_os_thread_t fragments = start_thread(send_http_fragments, &fragment_send);
    expect_http(keel_http_conn_recv_http(pair.conn, http_limit), post); keel_os_thread_join(fragments);
    char* large_head = repeated_text("GET /wide HTTP/1.1\r\nHost: localhost\r\nLong: ",
                                     'x', 19 * 1024, "\r\n\r\n");
    char* large_body = large_http_request('b'); char* pipeline = join_text((const char*[]){http_get, large_head, large_body, http_get}, 4); http_send_t spill_send = {pair.client, pipeline};
    keel_os_thread_t spill = start_thread(send_http_and_close, &spill_send); keel_chunk_mgr_t* arena = create_arena(http_limit); keel_mem_push(arena);
    const char* wire = keel_http_conn_recv_http(pair.conn, http_limit); CHECK(text_equals(wire, http_get) && keel_chunk_validate((keel_managed_ref_t){(char*)wire, arena->generation}));
    keel_mem_pop(); keel_chunk_mgr_dispose(arena); expect_http(keel_http_conn_recv_http(pair.conn, http_limit), large_head);
    expect_http(keel_http_conn_recv_http(pair.conn, http_limit), large_body); expect_http(keel_http_conn_recv_http(pair.conn, http_limit), http_get);
    const char* eof = keel_http_conn_recv_http(pair.conn, http_limit); CHECK(eof && !*eof); keel_os_thread_join(spill); keel_http_conn_destroy(pair.conn); keel_tcp_close(listener);
    free(pipeline); free(large_body); free(large_head);
}
#define HTTP_BYTES(literal) {literal, sizeof(literal) - 1}
static void test_buffered_http_rejections(void) {
    const int64_t listener = keel_tcp_listen_loopback(0); CHECK(listener >= 0);
    char* oversized_head = repeated_text("GET / HTTP/1.1\r\nHost: localhost\r\nLong: ",
                                         'x', 32 * 1024, "\r\n\r\n");
    const struct {
        const char* data; size_t size;
    } invalid[] = {
        HTTP_BYTES("GET / HTTP/1.1\nHost: localhost\r\n\r\n"),
        HTTP_BYTES("GET / HTTP/1.1\r\nHost: local\nhost\r\n\r\n"),
        HTTP_BYTES("GET / HTTP/1.1\r\nHost: localhost\r\nTransfer-Encoding: chunked\r\n\r\n"),
        HTTP_BYTES("GET / HTTP/1.1\r\nHost: localhost\r\nTransfer-Encoding : chunked\r\n\r\n"),
        HTTP_BYTES("POST / HTTP/1.1\r\nContent-Length: 1\r\ncOnTeNt-LeNgTh: 1\r\n\r\na"),
        HTTP_BYTES("POST / HTTP/1.1\r\nContent-Length: 1, 1\r\n\r\na"),
        HTTP_BYTES("POST / HTTP/1.1\r\nContent-Length: -1\r\n\r\n"),
        HTTP_BYTES("POST / HTTP/1.1\r\nContent-Length: 18446744073709551616\r\n\r\n"),
        HTTP_BYTES("POST / HTTP/1.1\r\nContent-Length: 131072\r\n\r\n"),
        HTTP_BYTES("POST / HTTP/1.1\r\nContent-Length: 4\r\n\r\nabc"),
        HTTP_BYTES("GET / HTTP/1.1\r\nHost: localhost\r\n"),
        HTTP_BYTES("GET / HTTP/1.1\r\nHost: local\0host\r\n\r\n"),
        HTTP_BYTES("POST / HTTP/1.1\r\nHost: localhost\r\nContent-Length: 1\r\n\r\n\0"),
        {oversized_head, strlen(oversized_head)},
    };
    for (size_t i = 0; i < ARRAY_COUNT(invalid); ++i) {
        const http_pair_t pair = open_http_pair(listener); send_http_bytes(pair.client, invalid[i].data, invalid[i].size); keel_tcp_close(pair.client);
        CHECK(!keel_http_conn_recv_http(pair.conn, http_limit)); keel_http_conn_destroy(pair.conn);
    }
    const http_pair_t pair = open_http_pair(listener); send_http(pair.client, http_get); CHECK(!keel_http_conn_recv_http(pair.conn, (int64_t)sizeof(http_get) - 2));
    keel_http_conn_destroy(pair.conn); keel_tcp_close(pair.client); keel_tcp_close(listener); free(oversized_head);
}
typedef struct {
    int64_t writer;
    int64_t fd;
    const char* body;
    size_t expected_size;
} http_response_send_t;
static void send_large_http_response(void* arg) {
    const http_response_send_t* sender = arg;
    const char head[] =
        "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 73728\r\nConnection: close\r\n\r\n";
    CHECK(keel_tcp_send_bytes(sender->fd, head, (int64_t)sizeof(head) - 1) == (int64_t)sizeof(head) - 1);
    CHECK(keel_tcp_send_bytes(sender->fd, sender->body, (int64_t)sender->expected_size - (int64_t)sizeof(head) + 1) ==
          (int64_t)sender->expected_size - (int64_t)sizeof(head) + 1);
    keel_http_conn_destroy(sender->writer);
}
static void test_buffered_http_responses(void) {
    const int64_t listener = keel_tcp_listen_loopback(0); CHECK(listener >= 0); const http_pair_t pair = open_http_pair(listener);
    const char* parts[] = {
        "HTTP/1.1 200 OK\r\nContent-Length: 999\r\n\r\n",
        "HTTP/1.1 100 Continue\r\n\r\n",
        "HTTP/1.1 204 No Content\r\n\r\n",
        "HTTP/1.1 205 Reset Content\r\nContent-Length: 0\r\n\r\n",
        "HTTP/1.1 304 Not Modified\r\nContent-Length: 500\r\n\r\n",
        "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n",
        "close-delimited",
    }; char* pipeline = join_text(parts, ARRAY_COUNT(parts)); send_http(pair.client, pipeline); free(pipeline); keel_tcp_close(pair.client); const size_t no_body_count = ARRAY_COUNT(parts) - 2;
    for (size_t i = 0; i < no_body_count; ++i) expect_http(keel_http_conn_recv_http_response(pair.conn, http_limit, i == 0), parts[i]);
    expect_http(keel_http_conn_recv_http_response(pair.conn, http_limit, 0), parts[no_body_count]); char close_body[sizeof("close-delimited")] = {0}; size_t used = 0;
    for (;;) {
        const char* chunk = keel_http_conn_recv_chunk(pair.conn, 5); CHECK(chunk);
        if (!*chunk) break;
        size_t len = strlen(chunk); CHECK(len <= 5); CHECK(len < sizeof(close_body) - used); memcpy(close_body + used, chunk, len); used += len; free((char*)chunk);
    }
    CHECK(text_equals(close_body, "close-delimited")); keel_http_conn_destroy(pair.conn); const http_pair_t response_pair = open_http_pair(listener); const int64_t writer = response_pair.conn;
    const int64_t reader = keel_http_conn_create(response_pair.client); CHECK(reader != 0);
    const char head[] =
        "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\nConnection: keep-alive\r\n\r\n";
    char* small = join_text((const char*[]){head, "ok"}, 2);
    CHECK(keel_tcp_send_bytes(keel_http_conn_fd(writer), small, (int64_t)strlen(small)) == (int64_t)strlen(small));
    expect_http(keel_http_conn_recv_http_response(reader, http_limit, 0), small); free(small);
    keel_http_conn_set_request_flags(writer, 1); char header[128];
    int len = snprintf(header, sizeof(header),
                       "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: %d\r\nConnection: close\r\n\r\n",
                       large_http_body_size);
    CHECK(len > 0 && (size_t)len < sizeof(header)); char* body = repeated_text("", 'z', large_http_body_size, ""); char* large = join_text((const char*[]){header, body}, 2);
    http_response_send_t response_send = {
        writer, keel_http_conn_fd(writer), body, strlen(large)
    };
    keel_os_thread_t sender = start_thread(send_large_http_response, &response_send);
    expect_http(keel_http_conn_recv_http_response(reader, http_limit, 0), large); const char* eof = keel_http_conn_recv_http_response(reader, http_limit, 0); CHECK(eof && !*eof);
    keel_os_thread_join(sender); keel_http_conn_destroy(reader); keel_tcp_close(listener); free(large); free(body);
}
enum { sharded_connections = 64, sharded_exchanges = 64 };
typedef struct { int64_t conn; keel_completion_t* start; } http_peer_t;
static void sharded_http_server(void* arg) {
    const int64_t conn = *(const int64_t*)arg;
    for (int j = 0; j < sharded_exchanges; ++j) {
        expect_http(keel_http_conn_recv_http(conn, http_limit), http_get);
        const char keep[] = "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n"
            "Connection: keep-alive\r\n\r\nok";
        const char close[] = "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n"
            "Connection: close\r\n\r\nok";
        const char* reply = j + 1 < sharded_exchanges ? keep : close;
        const int64_t reply_size = (int64_t)strlen(reply);
        CHECK(keel_tcp_send_bytes(keel_http_conn_fd(conn), reply, reply_size) == reply_size);
    }
    keel_http_conn_destroy(conn);
}
static void sharded_http_client(void* arg) {
    const http_peer_t* peer = arg; CHECK(keel_completion_wait(peer->start, NULL, 0) == KEEL_WAIT_OK); const int64_t fd = keel_http_conn_fd(peer->conn);
    static const char keep[] =
        "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\nConnection: keep-alive\r\n\r\nok";
    static const char last[] =
        "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok";
    for (int j = 0; j < sharded_exchanges; ++j) {
        send_http(fd, http_get);
        expect_http(keel_http_conn_recv_http_response(peer->conn, http_limit, 0),
                    j + 1 < sharded_exchanges ? keep : last);
    }
    const char* eof = keel_http_conn_recv_http_response(peer->conn, http_limit, 0); CHECK(eof && !*eof); keel_http_conn_destroy(peer->conn);
}
static void test_sharded_http_keep_alive(void) {
    const int64_t listener = keel_tcp_listen_loopback(0); keel_ws_sched_t* scheduler = keel_ws_sched_create(4, 0); CHECK(listener >= 0 && scheduler);
    keel_reactor_t* reactor = keel_default_reactor(); CHECK(reactor && keel_default_reactor() == reactor); keel_completion_t start; keel_completion_init(&start);
    http_peer_t clients[sharded_connections]; int64_t servers[sharded_connections];
    for (int i = 0; i < sharded_connections; ++i) {
        const http_pair_t pair = open_http_pair(listener); servers[i] = pair.conn; clients[i] = (http_peer_t){keel_http_conn_create(pair.client), &start}; CHECK(clients[i].conn != 0);
        CHECK(ws_spawned(scheduler, sharded_http_server, &servers[i])); CHECK(ws_spawned(scheduler, sharded_http_client, &clients[i]));
    }
    keel_completion_signal(&start); CHECK(keel_ws_sched_wait_idle(scheduler, deadline_after(15))); keel_ws_sched_destroy(scheduler); keel_tcp_close(listener);
}
typedef struct {
    keel_local_sched_t* local; keel_ws_sched_t* ws; read_wait_t* reader; intptr_t writer; test_signal_t beat;
} interleaving_t;
static keel_spawn_err_t spawn_interleaving(interleaving_t* test, keel_coro_fn_t fn, void* arg) {
    return test->ws ? keel_ws_sched_spawn(test->ws, fn, arg)
                    : keel_local_sched_spawn(test->local, fn, arg);
}
static void produce_interleaved_read(void* arg) {
    interleaving_t* test = arg; CHECK(signal_take(&test->reader->parking, 2 * SECOND_NS)); CHECK(spawn_interleaving(test, heartbeat, &test->beat) == KEEL_SPAWN_OK);
    CHECK(signal_take(&test->beat, 2 * SECOND_NS)); CHECK(!signal_take(&test->reader->readable, 0)); write_payload(test->writer, reactor_payload);
}
static bool close_watched_fd(keel_reactor_t* reactor, intptr_t fd) { return keel_reactor_close_fd(reactor, fd) == KEEL_IO_OK; }

static void test_read_interleaving(bool work_stealing) {
    keel_reactor_t* reactor = keel_reactor_create(); CHECK(reactor); io_pair_t pair = make_io_pair(); read_wait_t reader = make_read_wait(reactor, pair.reader, NULL);
    interleaving_t test = {
        .local = work_stealing ? NULL : keel_local_sched_create(4),
        .ws = work_stealing ? keel_ws_sched_create(2, 4) : NULL,
        .reader = &reader, .writer = pair.writer,
    }; CHECK(test.local || test.ws); CHECK(spawn_interleaving(&test, wait_for_read, &reader) == KEEL_SPAWN_OK); keel_os_thread_t producer = start_thread(produce_interleaved_read, &test);
    const uint64_t deadline = deadline_after(5); CHECK(test.ws ? keel_ws_sched_wait_idle(test.ws, deadline) : keel_local_sched_wait_idle(test.local, deadline)); keel_os_thread_join(producer);
    CHECK(signal_take(&reader.done, 0) && reader.result == KEEL_IO_OK);
    if (test.ws) keel_ws_sched_destroy(test.ws);
    else keel_local_sched_destroy(test.local);
    CHECK(close_watched_fd(reactor, pair.reader)); CHECK(close_watched_fd(reactor, pair.writer)); keel_reactor_destroy(reactor);
}
typedef struct { read_wait_t* reader; keel_cancel_source_t* source; } cancel_read_t;
static void cancel_parked_read(void* arg) {
    const cancel_read_t* test = arg; CHECK(signal_take(&test->reader->parking, 2 * SECOND_NS)); keel_cancel_source_cancel(test->source); CHECK(signal_take(&test->reader->done, 2 * SECOND_NS));
}
static void wait_for_reactor_shutdown(void* arg) {
    read_wait_t* timer = arg; keel_carrier_set_switch_observer(before_park, &timer->parking); timer->result = keel_reactor_sleep_ns(timer->reactor, 4 * SECOND_NS, NULL);
    keel_carrier_set_switch_observer(NULL, NULL);
}
static void test_reactor_deadlines_and_cancel(void) {
    keel_reactor_t* reactor = keel_reactor_create(); CHECK(reactor); io_pair_t pair = make_io_pair(); uint64_t now = keel_monotonic_now_ns();
    CHECK(keel_reactor_sleep_ns(reactor, MS(5), NULL) == KEEL_IO_OK && keel_monotonic_now_ns() - now >= MS(5));
    CHECK(keel_reactor_wait_fd(reactor, pair.reader, KEEL_REACTOR_READ, NULL, keel_monotonic_now_ns() + MS(5)) == KEEL_IO_WOULD_BLOCK);
    CHECK(keel_reactor_wait_fd(reactor, pair.writer, KEEL_REACTOR_WRITE, NULL, deadline_after(1)) == KEEL_IO_OK); keel_cancel_source_t source; keel_cancel_source_init(&source);
    keel_cancel_state_t child; keel_cancel_init(&child, keel_cancel_source_token(&source), 0); read_wait_t reader = make_read_wait(reactor, pair.reader, &child);
    keel_local_sched_t* sched = keel_local_sched_create(2); CHECK(sched && local_spawned(sched, wait_for_read, &reader)); cancel_read_t cancellation = {&reader, &source};
    keel_os_thread_t canceler = start_thread(cancel_parked_read, &cancellation); CHECK(keel_local_sched_wait_idle(sched, deadline_after(3))); keel_os_thread_join(canceler);
    CHECK(reader.result == KEEL_IO_CANCELED); CHECK(keel_reactor_sleep_ns(reactor, SECOND_NS, &child) == KEEL_IO_CANCELED); keel_local_sched_destroy(sched);
    read_wait_t closing = make_read_wait(reactor, pair.reader, NULL); keel_os_thread_t raw_waiter = start_thread(wait_for_read, &closing); CHECK(signal_take(&closing.parking, 2 * SECOND_NS));
    CHECK(close_watched_fd(reactor, pair.reader)); keel_os_thread_join(raw_waiter); CHECK(closing.result == KEEL_IO_CLOSED); CHECK(close_watched_fd(reactor, pair.writer));
    read_wait_t timer = make_read_wait(reactor, -1, NULL); keel_os_thread_t sleeper = start_thread(wait_for_reactor_shutdown, &timer); CHECK(signal_take(&timer.parking, 2 * SECOND_NS));
    keel_reactor_destroy(reactor); keel_os_thread_join(sleeper); CHECK(timer.result == KEEL_IO_CLOSED);
}
static void test_reactor_watch_rehash_stress(void) {
    enum { watch_count = 160 };
    struct watch {
        io_pair_t pair; read_wait_t wait;
    } watches[watch_count]; keel_reactor_t* reactor = keel_reactor_create(); CHECK(reactor); keel_ws_sched_t* sched = keel_ws_sched_create(4, 0); CHECK(sched);
    for (size_t i = 0; i < watch_count; ++i) {
        struct watch* watch = &watches[i]; watch->pair = make_io_pair(); watch->wait = make_read_wait(reactor, watch->pair.reader, NULL); CHECK(ws_spawned(sched, wait_for_read, &watch->wait));
    }
    for (size_t i = 0; i < watch_count; ++i) CHECK(signal_take(&watches[i].wait.parking, 2 * SECOND_NS));
    for (size_t i = 0; i < watch_count; ++i) write_payload(watches[i].pair.writer, reactor_payload);
    CHECK(keel_ws_sched_wait_idle(sched, deadline_after(5)));
    for (size_t i = 0; i < watch_count; ++i) {
        struct watch* watch = &watches[i]; CHECK(signal_take(&watch->wait.done, 0) && watch->wait.result == KEEL_IO_OK);
        CHECK(close_watched_fd(reactor, watch->pair.reader) && close_watched_fd(reactor, watch->pair.writer));
    }
    keel_ws_sched_destroy(sched); keel_reactor_destroy(reactor);
}
typedef struct { _Atomic int calls; keel_io_err_t result; uint64_t completed_at; test_signal_t done; } async_watch_t;
static bool watch_finished(async_watch_t* watch, keel_io_err_t expected) {
    return signal_take(&watch->done, 2 * SECOND_NS) && watch->result == expected && atomic_load(&watch->calls) == 1;
}
static void async_watch_cb(void* ctx, keel_io_err_t status) {
    async_watch_t* watch = ctx; watch->completed_at = keel_monotonic_now_ns(); watch->result = status;
    atomic_fetch_add_explicit(&watch->calls, 1, memory_order_relaxed); signal_post(&watch->done);
}
typedef struct { test_signal_t* older_done; _Atomic bool saw_older; _Atomic int calls; keel_io_err_t result; } ordered_close_t;
static void ordered_close_cb(void* ctx, keel_io_err_t status) {
    ordered_close_t* close = ctx;
    atomic_store_explicit(&close->saw_older, signal_take(close->older_done, 2 * SECOND_NS),
                          memory_order_release);
    close->result = status; atomic_fetch_add_explicit(&close->calls, 1, memory_order_relaxed);
}
static void test_reactor_close_wake_order(void) {
    keel_reactor_t* reactor = keel_reactor_create(); CHECK(reactor); io_pair_t pair = make_io_pair(); read_wait_t older = make_read_wait(reactor, pair.reader, NULL);
    keel_os_thread_t waiter = start_thread(wait_for_read, &older); CHECK(signal_take(&older.parking, 2 * SECOND_NS));
    ordered_close_t ordered = {.older_done = &older.done, .result = KEEL_IO_OTHER};
    CHECK(keel_reactor_watch_fd_async(reactor, pair.reader, KEEL_REACTOR_READ, 0, ordered_close_cb, &ordered) == KEEL_IO_OK); CHECK(close_watched_fd(reactor, pair.reader));
    keel_os_thread_join(waiter);
    CHECK(atomic_load_explicit(&ordered.saw_older, memory_order_acquire) && atomic_load_explicit(&ordered.calls, memory_order_relaxed) == 1 &&
          ordered.result == KEEL_IO_CLOSED && older.result == KEEL_IO_CLOSED);
    CHECK(close_watched_fd(reactor, pair.writer)); keel_reactor_destroy(reactor);
}
static void test_reactor_async_watch(void) {
    keel_reactor_t* reactor = keel_reactor_create(); CHECK(reactor); io_pair_t pair = make_io_pair(); async_watch_t readable = {.result = KEEL_IO_OTHER};
    CHECK(keel_reactor_watch_fd_async(reactor, pair.reader, KEEL_REACTOR_READ, 0, async_watch_cb, &readable) == KEEL_IO_OK); write_payload(pair.writer, reactor_payload);
    CHECK(watch_finished(&readable, KEEL_IO_OK)); async_watch_t still_readable = {.result = KEEL_IO_OTHER};
    CHECK(keel_reactor_watch_fd_async(reactor, pair.reader, KEEL_REACTOR_READ, 0, async_watch_cb, &still_readable) == KEEL_IO_OK && watch_finished(&still_readable, KEEL_IO_OK));
    read_payload(pair.reader);
#if defined(__APPLE__)
    async_watch_t invalid = {.result = KEEL_IO_OTHER};
    CHECK(keel_reactor_watch_fd_async(reactor, INT_MAX, KEEL_REACTOR_READ | KEEL_REACTOR_WRITE, 0, async_watch_cb, &invalid) == KEEL_IO_OK && watch_finished(&invalid, KEEL_IO_CLOSED));
#endif
    async_watch_t pending = {.result = KEEL_IO_OTHER};
    CHECK(keel_reactor_watch_fd_async(reactor, pair.reader, KEEL_REACTOR_READ, deadline_after(5), async_watch_cb, &pending) == KEEL_IO_OK);
    CHECK(!signal_take(&pending.done, MS(5))); write_payload(pair.writer, reactor_payload);
    CHECK(watch_finished(&pending, KEEL_IO_OK)); read_payload(pair.reader);

    async_watch_t timeout = {.result = KEEL_IO_OTHER};
    const uint64_t timeout_deadline = keel_monotonic_now_ns() + MS(20);
    CHECK(keel_reactor_watch_fd_async(reactor, pair.reader, KEEL_REACTOR_READ, timeout_deadline, async_watch_cb, &timeout) == KEEL_IO_OK);
    CHECK(watch_finished(&timeout, KEEL_IO_WOULD_BLOCK) && timeout.completed_at >= timeout_deadline);

    async_watch_t closed = {.result = KEEL_IO_OTHER};
    CHECK(keel_reactor_watch_fd_async(reactor, pair.reader, KEEL_REACTOR_READ, 0, async_watch_cb, &closed) == KEEL_IO_OK); CHECK(close_watched_fd(reactor, pair.reader));
    CHECK(watch_finished(&closed, KEEL_IO_CLOSED)); CHECK(close_watched_fd(reactor, pair.writer)); io_pair_t drained_pair = make_io_pair(); async_watch_t drained = {.result = KEEL_IO_OTHER};
    CHECK(keel_reactor_watch_fd_async(reactor, drained_pair.reader, KEEL_REACTOR_READ, 0, async_watch_cb, &drained) == KEEL_IO_OK);
    // Keep the writer open so EOF cannot complete the watch before shutdown.
    keel_reactor_destroy(reactor); CHECK(atomic_load(&drained.calls) == 1 && drained.result == KEEL_IO_CLOSED);
#if defined(_WIN32)
    CHECK(closesocket((SOCKET)drained_pair.reader) == 0); CHECK(closesocket((SOCKET)drained_pair.writer) == 0);
#else
    CHECK(close((int)drained_pair.reader) == 0); CHECK(close((int)drained_pair.writer) == 0);
#endif
}
#if defined(_WIN32)
static void test_reactor_socket_close_during_poll(keel_reactor_t* reactor) {
    CHECK(reactor); io_pair_t survivor = make_io_pair(); read_wait_t live = make_read_wait(reactor, survivor.reader, NULL); keel_os_thread_t unaffected = start_thread(wait_for_read, &live);
    CHECK(signal_take(&live.parking, 2 * SECOND_NS));
    for (int i = 0; i < 24; ++i) {
        io_pair_t pair = make_io_pair(); read_wait_t closing = make_read_wait(reactor, pair.reader, NULL); keel_os_thread_t waiter = start_thread(wait_for_read, &closing);
        CHECK(signal_take(&closing.parking, 2 * SECOND_NS) && keel_reactor_sleep_ns(reactor, MS(1), NULL) == KEEL_IO_OK); CHECK(close_watched_fd(reactor, pair.reader)); char byte;
        DWORD timeout_ms = 2000; CHECK(setsockopt((SOCKET)pair.writer, SOL_SOCKET, SO_RCVTIMEO, (const char*)&timeout_ms, sizeof(timeout_ms)) == 0 && recv((SOCKET)pair.writer, &byte, 1, 0) == 0);
        keel_os_thread_join(waiter); CHECK(closing.result == KEEL_IO_CLOSED && close_watched_fd(reactor, pair.writer));
    }
    write_payload(survivor.writer, reactor_payload); keel_os_thread_join(unaffected); CHECK(live.result == KEEL_IO_OK);
    CHECK(close_watched_fd(reactor, survivor.reader) && close_watched_fd(reactor, survivor.writer));
}
#else
static void test_reactor_descriptor_reuse(keel_reactor_t* reactor) {
    CHECK(reactor); io_pair_t old_pair = make_io_pair(); io_pair_t replacement = make_io_pair(); const int reused_fd = (int)old_pair.reader; const int old_alias = dup(reused_fd);
    CHECK(old_alias >= 0); read_wait_t old = make_read_wait(reactor, reused_fd, NULL); keel_os_thread_t original = start_thread(wait_for_read, &old);
    CHECK(signal_take(&old.parking, 2 * SECOND_NS)); CHECK(close_watched_fd(reactor, reused_fd)); CHECK(dup2((int)replacement.reader, reused_fd) == reused_fd); keel_os_thread_join(original);
    CHECK(old.result == KEEL_IO_CLOSED); read_wait_t current = make_read_wait(reactor, reused_fd, NULL); keel_os_thread_t renewed = start_thread(wait_for_read, &current);
    CHECK(signal_take(&current.parking, 2 * SECOND_NS)); write_payload(old_pair.writer, "stale payload"); CHECK(!signal_take(&current.readable, MS(20)));
    write_payload(replacement.writer, reactor_payload); CHECK(signal_take(&current.done, 2 * SECOND_NS)); keel_os_thread_join(renewed); CHECK(current.result == KEEL_IO_OK);
    CHECK(close_watched_fd(reactor, reused_fd)); CHECK(close(old_alias) == 0 && close((int)old_pair.writer) == 0 && close((int)replacement.reader) == 0 &&
          close((int)replacement.writer) == 0);
}
#endif
typedef struct {
    keel_offload_pool_t* pool; keel_cancel_state_t* cancel; bool block; test_signal_t entered, release, parking, done; keel_io_err_t result; int64_t value;
} offload_call_t;
static offload_call_t offload_call(keel_offload_pool_t* pool, keel_cancel_state_t* cancel, bool block) {
    return (offload_call_t){.pool = pool, .cancel = cancel, .block = block,
                            .result = KEEL_IO_OTHER, .value = -1};
}
static int64_t blocking_call(void* arg) {
    offload_call_t* call = arg; CHECK(!keel_current_carrier().hooks->is_coro); signal_post(&call->entered);
    if (call->block) {
        CHECK(signal_take(&call->release, 4 * SECOND_NS)); sleep_us(2000);
    }
    return 42;
}
static void submit_offload(void* arg) {
    offload_call_t* call = arg; keel_carrier_set_switch_observer(before_park, &call->parking);
    if (call->pool) {
        call->result = keel_offload_pool_run(call->pool, blocking_call, call, call->cancel, &call->value);
    } else {
        call->value = keel_ffi_offload_blocking(blocking_call, call); call->result = KEEL_IO_OK;
    }
    keel_carrier_set_switch_observer(NULL, NULL); signal_post(&call->done);
}
typedef struct {
    keel_local_sched_t* sched; offload_call_t* first; offload_call_t* second; offload_call_t* queued; offload_call_t* excess; keel_cancel_source_t* running_cancel;
    keel_cancel_source_t* queued_cancel;
} offload_saturation_t;
static void spawn_offload(keel_local_sched_t* sched, offload_call_t* call) { CHECK(local_spawned(sched, submit_offload, call)); }
static void control_offload_saturation(void* arg) {
    const offload_saturation_t* test = arg; CHECK(signal_take(&test->first->entered, 2 * SECOND_NS)); spawn_offload(test->sched, test->second);
    CHECK(signal_take(&test->second->entered, 2 * SECOND_NS)); spawn_offload(test->sched, test->queued); CHECK(signal_take(&test->queued->parking, 2 * SECOND_NS));
    spawn_offload(test->sched, test->excess); CHECK(signal_take(&test->excess->done, 2 * SECOND_NS) && test->excess->result == KEEL_IO_WOULD_BLOCK); test_signal_t beat = 0;
    CHECK(local_spawned(test->sched, heartbeat, &beat) && signal_take(&beat, 2 * SECOND_NS)); keel_cancel_source_cancel(test->queued_cancel);
    CHECK(signal_take(&test->queued->done, 2 * SECOND_NS) && test->queued->result == KEEL_IO_CANCELED); keel_cancel_source_cancel(test->running_cancel);
    CHECK(!signal_take(&test->first->done, 0)); signal_post(&test->first->release); signal_post(&test->second->release);
}

static void test_offload_saturation(void) {
    keel_offload_pool_t* pool = keel_offload_pool_create(2, 1); keel_local_sched_t* sched = keel_local_sched_create(8); CHECK(pool && sched); keel_cancel_source_t running_cancel, queued_cancel;
    keel_cancel_source_init(&running_cancel); keel_cancel_source_init(&queued_cancel); offload_call_t first = offload_call(pool, keel_cancel_source_token(&running_cancel), true);
    offload_call_t second = offload_call(pool, NULL, true); offload_call_t queued = offload_call(pool, keel_cancel_source_token(&queued_cancel), false);
    offload_call_t excess = offload_call(pool, NULL, false); offload_saturation_t test = {sched, &first, &second, &queued, &excess, &running_cancel, &queued_cancel}; spawn_offload(sched, &first);
    keel_os_thread_t controller = start_thread(control_offload_saturation, &test); CHECK(keel_local_sched_wait_idle(sched, deadline_after(6))); keel_os_thread_join(controller);
    CHECK(first.result == KEEL_IO_CANCELED && first.value == -1); CHECK(second.result == KEEL_IO_OK && second.value == 42);
    CHECK(!signal_take(&queued.entered, 0) && !signal_take(&excess.entered, 0)); keel_local_sched_destroy(sched); keel_offload_pool_destroy(pool);
}
typedef struct { keel_offload_pool_t* pool; test_signal_t destroying; } offload_shutdown_t;
static void shutdown_offload_pool(void* arg) { offload_shutdown_t* test = arg; signal_post(&test->destroying); keel_offload_pool_destroy(test->pool); }
static void test_offload_shutdown(void) {
    keel_offload_pool_t* pool = keel_offload_pool_create(1, 1); CHECK(pool); offload_call_t running = offload_call(pool, NULL, true); offload_call_t queued = offload_call(pool, NULL, false);
    keel_os_thread_t first = start_thread(submit_offload, &running); CHECK(signal_take(&running.entered, 2 * SECOND_NS)); keel_os_thread_t second = start_thread(submit_offload, &queued);
    CHECK(signal_take(&queued.parking, 2 * SECOND_NS)); offload_shutdown_t test = {.pool = pool}; keel_os_thread_t shutdown = start_thread(shutdown_offload_pool, &test);
    CHECK(signal_take(&test.destroying, 2 * SECOND_NS)); signal_post(&running.release); keel_os_thread_join(shutdown); keel_os_thread_join(first); keel_os_thread_join(second);
    CHECK(running.result == KEEL_IO_OK && queued.result == KEEL_IO_OK && queued.value == 42);
}
typedef struct { keel_local_sched_t* sched; offload_call_t* running; offload_call_t* queued; } offload_deadline_t;
static void control_offload_deadlines(void* arg) {
    const offload_deadline_t* test = arg; CHECK(signal_take(&test->running->entered, 2 * SECOND_NS));
    CHECK(local_spawned(test->sched, submit_offload, test->queued) && signal_take(&test->queued->parking, 2 * SECOND_NS));
    CHECK(signal_take(&test->queued->done, 2 * SECOND_NS) && test->queued->result == KEEL_IO_WOULD_BLOCK && test->queued->value == -1);
    CHECK(!signal_take(&test->queued->entered, 0) && !signal_take(&test->running->done, 0)); signal_post(&test->running->release);
}
static void test_offload_deadlines(void) {
    keel_offload_pool_t* pool = keel_offload_pool_create(1, 1); keel_local_sched_t* sched = keel_local_sched_create(2); CHECK(pool && sched); keel_cancel_state_t expired;
    keel_cancel_init(&expired, NULL, 1); offload_call_t rejected = offload_call(pool, &expired, false); submit_offload(&rejected);
    CHECK(rejected.result == KEEL_IO_WOULD_BLOCK && rejected.value == -1 && !signal_take(&rejected.entered, 0)); keel_cancel_state_t running_deadline, queued_deadline;
    uint64_t now = keel_monotonic_now_ns(); keel_cancel_init(&running_deadline, NULL, now + SECOND_NS / 5); keel_cancel_init(&queued_deadline, NULL, now + SECOND_NS / 3);
    offload_call_t running = offload_call(pool, &running_deadline, true); offload_call_t queued = offload_call(pool, &queued_deadline, false);
    CHECK(local_spawned(sched, submit_offload, &running)); offload_deadline_t test = {sched, &running, &queued}; keel_os_thread_t controller = start_thread(control_offload_deadlines, &test);
    CHECK(keel_local_sched_wait_idle(sched, deadline_after(4))); keel_os_thread_join(controller); CHECK(running.result == KEEL_IO_WOULD_BLOCK && running.value == -1);
    keel_local_sched_destroy(sched); keel_offload_pool_destroy(pool);
}
static int64_t check_thread(void* arg) { return keel_os_thread_is_current(*(const keel_os_thread_id_t*)arg) ? 42 : -1; }
static void test_legacy_offload(void) {
    offload_call_t raw = offload_call(NULL, NULL, false); keel_os_thread_id_t thread = keel_os_thread_id(); CHECK(keel_ffi_offload_blocking(check_thread, &thread) == 42);
    CHECK(keel_ffi_offload_blocking(NULL, NULL) == 0); keel_local_sched_t* sched = keel_local_sched_create(1); CHECK(sched && local_spawned(sched, submit_offload, &raw));
    CHECK(keel_local_sched_wait_idle(sched, deadline_after(2)) && raw.result == KEEL_IO_OK && raw.value == 42); keel_local_sched_destroy(sched);
}
static void single_carrier_sleep(void* arg) {
    read_wait_t* wait = arg; keel_carrier_set_switch_observer(before_park, &wait->parking); wait->result = keel_reactor_sleep_ns(wait->reactor, 10 * SECOND_NS, NULL);
    keel_carrier_set_switch_observer(NULL, NULL);
}
static void single_carrier_destroy_offload(void* arg) {
    offload_call_t* task = arg; CHECK(signal_take(&task->parking, 0)); keel_offload_pool_destroy(task->pool);
    CHECK(signal_take(&task->done, 0) && task->result == KEEL_IO_OK && task->value == 42);
}
static void single_carrier_destroy_reactor(void* arg) {
    read_wait_t* wait = arg; CHECK(signal_take(&wait->parking, 0)); keel_reactor_destroy(wait->reactor); CHECK(wait->result == KEEL_IO_CLOSED);
}
static void single_carrier_watchdog(void* arg) { CHECK(signal_take(arg, 5 * SECOND_NS)); }
static void test_single_carrier_destroy(void) {
    keel_local_sched_t* sched = keel_local_sched_create(3); CHECK(sched);
    for (int offload = 0; offload < 2; ++offload) {
        keel_reactor_t* reactor = offload ? NULL : keel_reactor_create(); keel_offload_pool_t* pool = offload ? keel_offload_pool_create(1, 1) : NULL; CHECK(reactor || pool);
        read_wait_t sleeper = make_read_wait(reactor, -1, NULL); offload_call_t call = offload_call(pool, NULL, true); test_signal_t destroyed = 0;
        void* arg = offload ? (void*)&call : (void*)&sleeper;
        CHECK(local_spawned(sched, offload ? submit_offload : single_carrier_sleep, arg) &&
              local_spawned(sched, offload ? single_carrier_destroy_offload : single_carrier_destroy_reactor, arg));
        if (offload) CHECK(local_spawned(sched, heartbeat, &call.release));
        keel_os_thread_t watchdog = start_thread(single_carrier_watchdog, &destroyed); CHECK(keel_local_sched_wait_idle(sched, deadline_after(4))); signal_post(&destroyed);
        keel_os_thread_join(watchdog);
    }
    keel_local_sched_destroy(sched);
}
enum { test_path_capacity = 4096 };
typedef struct { char text[test_path_capacity]; } test_path_t;
static test_path_t join_path(const char* parent, const char* name) {
#if defined(_WIN32)
    const char separator = '\\';
#else
    const char separator = '/';
#endif
    test_path_t path; int len = snprintf(path.text, sizeof(path.text), "%s%c%s", parent, separator, name); CHECK(len > 0 && (size_t)len < sizeof(path.text));
    return path;
}
#if defined(_WIN32)
static void path_wide(const char* path, wchar_t* wide, int capacity) {
    CHECK(MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, path, -1, wide, capacity) > 0);
}
static void path_utf8(const wchar_t* wide, char* path, int capacity) {
    CHECK(WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, wide, -1, path, capacity, NULL, NULL) > 0);
}
static void current_path(test_path_t* cwd) {
    wchar_t wide[test_path_capacity]; DWORD size = GetCurrentDirectoryW(ARRAY_COUNT(wide), wide); CHECK(size > 0 && size < ARRAY_COUNT(wide)); path_utf8(wide, cwd->text, sizeof(cwd->text));
}
static bool create_directory(const char* path) {
    wchar_t wide[test_path_capacity]; path_wide(path, wide, ARRAY_COUNT(wide));
    if (CreateDirectoryW(wide, NULL)) return true;
    CHECK(GetLastError() == ERROR_ALREADY_EXISTS);
    return false;
}
static DWORD path_attributes(const char* path) {
    wchar_t wide[test_path_capacity]; path_wide(path, wide, ARRAY_COUNT(wide)); DWORD attributes = GetFileAttributesW(wide);
    if (attributes == INVALID_FILE_ATTRIBUTES) {
        DWORD error = GetLastError(); CHECK(error == ERROR_FILE_NOT_FOUND || error == ERROR_PATH_NOT_FOUND);
    }
    return attributes;
}
static bool path_is_dir(const char* path) {
    DWORD attributes = path_attributes(path);
    return attributes != INVALID_FILE_ATTRIBUTES && (attributes & FILE_ATTRIBUTE_DIRECTORY);
}
static bool path_is_symlink(const char* path) {
    wchar_t wide[test_path_capacity]; path_wide(path, wide, ARRAY_COUNT(wide)); WIN32_FIND_DATAW entry; HANDLE search = FindFirstFileW(wide, &entry);
    if (search == INVALID_HANDLE_VALUE) return false;
    CHECK(FindClose(search));
    return (entry.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) &&
           entry.dwReserved0 == IO_REPARSE_TAG_SYMLINK;
}
static bool path_exists(const char* path) { return path_attributes(path) != INVALID_FILE_ATTRIBUTES; }
static FILE* open_test_file(const char* path, bool for_write) {
    wchar_t wide[test_path_capacity]; path_wide(path, wide, ARRAY_COUNT(wide));
    return _wfopen(wide, for_write ? L"wb" : L"rb");
}
static void remove_tree(const char* path) {
    wchar_t wide[test_path_capacity]; path_wide(path, wide, ARRAY_COUNT(wide)); DWORD attributes = GetFileAttributesW(wide); CHECK(attributes != INVALID_FILE_ATTRIBUTES);
    if (!(attributes & FILE_ATTRIBUTE_DIRECTORY)) {
        CHECK(DeleteFileW(wide)); return;
    }
    if (!(attributes & FILE_ATTRIBUTE_REPARSE_POINT)) {
        test_path_t pattern = join_path(path, "*"); wchar_t wildcard[test_path_capacity]; path_wide(pattern.text, wildcard, ARRAY_COUNT(wildcard)); WIN32_FIND_DATAW entry;
        HANDLE search = FindFirstFileW(wildcard, &entry);
        if (search == INVALID_HANDLE_VALUE) {
            CHECK(GetLastError() == ERROR_FILE_NOT_FOUND);
        } else {
            do {
                if (wcscmp(entry.cFileName, L".") == 0 || wcscmp(entry.cFileName, L"..") == 0) continue;
                test_path_t name; path_utf8(entry.cFileName, name.text, sizeof(name.text)); test_path_t child = join_path(path, name.text); remove_tree(child.text);
            } while (FindNextFileW(search, &entry)); CHECK(GetLastError() == ERROR_NO_MORE_FILES && FindClose(search));
        }
    }
    CHECK(RemoveDirectoryW(wide));
}
#else
static void current_path(test_path_t* cwd) { CHECK(getcwd(cwd->text, sizeof(cwd->text)) != NULL); }
static bool create_directory(const char* path) {
    if (mkdir(path, 0700) == 0) return true;
    CHECK(errno == EEXIST);
    return false;
}
static bool stat_path(const char* path, struct stat* info, bool follow) {
    if ((follow ? stat(path, info) : lstat(path, info)) == 0) return true;
    CHECK(errno == ENOENT || errno == ENOTDIR);
    return false;
}
static bool path_is_dir(const char* path) {
    struct stat info;
    return stat_path(path, &info, true) && S_ISDIR(info.st_mode);
}
static bool path_is_symlink(const char* path) {
    struct stat info;
    return stat_path(path, &info, false) && S_ISLNK(info.st_mode);
}
static bool path_exists(const char* path) {
    struct stat info;
    return stat_path(path, &info, true);
}
static FILE* open_test_file(const char* path, bool for_write) { return fopen(path, for_write ? "wb" : "rb"); }
static int remove_tree_entry(const char* path, const struct stat* info, int type, struct FTW* walk) {
    (void)info; (void)type; (void)walk;
    return remove(path);
}
static void remove_tree(const char* path) { CHECK(nftw(path, remove_tree_entry, 16, FTW_DEPTH | FTW_PHYS) == 0); }
#endif
typedef struct { test_path_t scratch, root, outside; keel_osfs_t os; } fs_fixture_t;
static void fs_fixture_init(fs_fixture_t* fixture) {
    test_path_t cwd; current_path(&cwd); uint64_t stamp = keel_monotonic_now_ns();
    for (int attempt = 0; attempt < 32; ++attempt) {
        char name[64]; snprintf(name, sizeof(name), ".keel-iofs-%" PRIu64 "-%d", stamp, attempt); fixture->scratch = join_path(cwd.text, name);
        if (create_directory(fixture->scratch.text)) break;
        fixture->scratch.text[0] = '\0';
    }
    CHECK(*fixture->scratch.text); fixture->root = join_path(fixture->scratch.text, "root"); fixture->outside = join_path(fixture->scratch.text, "outside");
    CHECK(create_directory(fixture->root.text) &&
          create_directory(fixture->outside.text)); fixture->os = (keel_osfs_t){0}; CHECK(keel_osfs_init(&fixture->os, fixture->root.text) == KEEL_IO_OK);
}
static void fs_fixture_destroy(fs_fixture_t* fixture) { keel_osfs_destroy(&fixture->os); remove_tree(fixture->scratch.text); }
static void write_test_file(const char* path, const char* text) {
    FILE* file = open_test_file(path, true); CHECK(file); size_t size = strlen(text); CHECK(fwrite(text, 1, size, file) == size && fclose(file) == 0);
}
static keel_path_view_t path_view(const char* text) { return (keel_path_view_t){text, strlen(text)}; }
static keel_io_err_t atomic_write(keel_fs_t fs, const char* path, const char* payload) {
    return fs.write_atomic(fs.ctx, fs.read_only, path_view(path),
                           (const uint8_t*)payload, strlen(payload));
}
static bool bounded_read_equals(keel_fs_t fs, const char* path, const char* expected) {
    uint8_t buffer[128]; size_t n = 0; CHECK(fs.read_bounded(fs.ctx, path_view(path), buffer, sizeof(buffer), &n) == KEEL_IO_OK);
    return n == strlen(expected) && memcmp(buffer, expected, n) == 0;
}

static void test_linear_io_native(void) {
    fs_fixture_t fixture; fs_fixture_init(&fixture); test_path_t path = join_path(fixture.root.text, "linear-io.bin");
#if defined(_WIN32)
    wchar_t wide[test_path_capacity]; path_wide(path.text, wide, ARRAY_COUNT(wide));
    HANDLE file = CreateFileW(wide, GENERIC_READ | GENERIC_WRITE,
                            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, NULL,
                            CREATE_NEW, FILE_FLAG_OVERLAPPED, NULL);
    CHECK(file != INVALID_HANDLE_VALUE); intptr_t fd = (intptr_t)file; SYSTEM_INFO info = {0}; GetSystemInfo(&info); size_t page_size = info.dwPageSize;
#else
    int fd = open(path.text, O_CREAT | O_EXCL | O_RDWR | O_CLOEXEC, 0600); CHECK(fd >= 0); long system_page_size = sysconf(_SC_PAGESIZE); CHECK(system_page_size > 0);
    size_t page_size = (size_t)system_page_size;
#endif
#if defined(__linux__)
    const char* uring_env = getenv("KEEL_IO_URING"); const bool was_set = uring_env != NULL; char* previous = was_set ? strdup(uring_env) : NULL; CHECK(!was_set || previous);
    CHECK(unsetenv("KEEL_IO_URING") == 0); keel_io_loop_t* default_loop = keel_io_loop_create(); CHECK(default_loop && keel_io_loop_backend(default_loop) == KEEL_IO_BACKEND_EPOLL);
    keel_io_loop_destroy(default_loop); CHECK(setenv("KEEL_IO_URING", "1", 1) == 0);
#endif
    keel_io_loop_t* loop = keel_io_loop_create();
#if defined(__linux__)
    CHECK((was_set ? setenv("KEEL_IO_URING", previous, 1) : unsetenv("KEEL_IO_URING")) == 0); free(previous);
#endif
    CHECK(loop);
#if defined(_WIN32)
    CHECK(keel_io_loop_backend(loop) == KEEL_IO_BACKEND_IOCP);
#elif defined(__linux__)
    CHECK(keel_io_loop_backend(loop) == KEEL_IO_BACKEND_IO_URING || keel_io_loop_backend(loop) == KEEL_IO_BACKEND_EPOLL);
#else
    CHECK(keel_io_loop_backend(loop) == KEEL_IO_BACKEND_KQUEUE);
#endif
    const size_t payload_size = sizeof(reactor_payload) - 1; keel_iobuf_t* buf = keel_iobuf_alloc(payload_size); void* data = keel_iobuf_data(buf);
    CHECK(data &&
          (uintptr_t)data % page_size == 0); keel_iobuf_t* identity = buf; memcpy(data, reactor_payload, payload_size); keel_attenuation_cap_t narrow = push_cap(KEEL_CAP_FS_READ);
    CHECK(!keel_io_submit_write(loop, fd, &buf, 4) && buf == identity); keel_cap_pop(narrow);
#if defined(_WIN32)
    HANDLE read_only = CreateFileW(wide, GENERIC_READ,
                                 FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, NULL,
                                 OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    CHECK(read_only != INVALID_HANDLE_VALUE); CHECK(!keel_io_submit_write(loop, (intptr_t)read_only, &buf, 4) && buf == identity); CloseHandle(read_only);
#endif
    keel_inflight_io_t* write = keel_io_submit_write(loop, fd, &buf, 4);
    CHECK(write && !buf && keel_iobuf_state(identity) == KEEL_IOBUF_IN_FLIGHT_KERNEL && !keel_iobuf_data(identity) && !keel_iobuf_free(identity)); keel_io_result_t result = {0};
    CHECK(keel_io_await_inflight(write, &result, &buf) == KEEL_IO_OK && result.error == KEEL_IO_OK && result.transferred == payload_size && buf == identity);
    CHECK(keel_iobuf_state(buf) == KEEL_IOBUF_OWNED_USER); memset(keel_iobuf_data(buf), 0, keel_iobuf_size(buf)); keel_inflight_io_t* read = keel_io_submit_read(loop, fd, &buf, 4);
    CHECK(read && !buf && keel_io_await_inflight(read, &result, &buf) == KEEL_IO_OK && result.error == KEEL_IO_OK && result.transferred == payload_size &&
          buf == identity && memcmp(keel_iobuf_data(buf), reactor_payload, result.transferred) == 0);
    read = keel_io_submit_read(loop, fd, &buf, 1024);
    CHECK(read && keel_io_await_inflight(read, &result, &buf) == KEEL_IO_OK && result.error == KEEL_IO_EOF && !result.transferred && buf == identity);
    read = keel_io_submit_read(loop, fd, &buf, 4); CHECK(read && !buf);
#if defined(_WIN32)
    CloseHandle(file);
#else
    close(fd);
#endif
    keel_io_cancel_inflight(read); CHECK(keel_io_loop_destroy(loop) && !keel_iobuf_live_count()); fs_fixture_destroy(&fixture);
}
typedef struct { keel_io_loop_t* loop; uint64_t id; } trap_io_t;
static int64_t trap_pending_io(void* arg) {
    trap_io_t* state = arg; keel_iobuf_t* buf = keel_iobuf_alloc(64); keel_inflight_io_t* io = keel_io_submit_write(state->loop, -1, &buf, 0);
    CHECK(io && !buf &&
          keel_cleanup_top()->kind == KEEL_CLEANUP_KIND_USING); state->id = keel_io_inflight_id(io); keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "trap while I/O is pending");
    return 0;
}
static void test_linear_io_simulated(void) {
    keel_io_loop_t* loop = keel_io_loop_create_simulated(); CHECK(loop); keel_chunk_mgr_t* arena = create_arena(KEEL_CHUNK_SIZE); keel_managed_ref_t ref = keel_chunk_mgr_alloc(arena, 64);
    CHECK(ref.ptr); keel_iobuf_t* forged = ref.ptr; CHECK(!keel_io_submit_read(loop, -1, &forged, 0) && forged == ref.ptr && !keel_iobuf_free(forged)); keel_chunk_mgr_dispose(arena);
    keel_iobuf_t* buf = keel_iobuf_alloc(64); keel_iobuf_t* observed = buf; uint8_t* bytes = keel_iobuf_data(buf); CHECK(bytes); bytes[0] = 42;
    keel_inflight_io_t* read = keel_io_submit_read(loop, -1, &buf, 0); uint64_t id = keel_io_inflight_id(read); CHECK(read && !buf && !keel_io_loop_destroy(loop)); keel_io_cancel_inflight(read);
    CHECK(keel_iobuf_state(observed) == KEEL_IOBUF_ORPHANED_AWAITING_CQE && keel_io_orphan_count(loop) == 1 && keel_iobuf_live_count() == 1 &&
          bytes[0] == 42 && !keel_iobuf_data(observed) && !keel_iobuf_free(observed));
    CHECK(!keel_io_sim_post_cqe(loop, 0, (keel_io_result_t){0, KEEL_IO_OK}) && !keel_io_reap_orphans(loop) && !keel_io_loop_destroy(loop)); trap_io_t trap_io = {loop, 0};
    keel_trap_info_t trap = {0}; keel_cleanup_node_t* mark = keel_cleanup_top();
    CHECK(!keel_rt_isolate_call(trap_pending_io, &trap_io, NULL, NULL, NULL, &trap) && trap.kind == KEEL_TRAP_KIND_EXPLICIT_PANIC &&
          keel_cleanup_top() == mark && keel_io_orphan_count(loop) == 2 && keel_iobuf_live_count() == 2);
    CHECK(keel_io_sim_post_cqe(loop, trap_io.id, (keel_io_result_t){0, KEEL_IO_CANCELED}) &&
          !keel_io_sim_post_cqe(loop, trap_io.id, (keel_io_result_t){0, KEEL_IO_CANCELED}) && keel_io_reap_orphans(loop) == 1 &&
          keel_io_orphan_count(loop) == 1 && keel_iobuf_live_count() == 1 && bytes[0] == 42);
    CHECK(keel_io_sim_post_cqe(loop, id, (keel_io_result_t){1, KEEL_IO_OK}) && keel_iobuf_live_count() == 1 && keel_io_reap_orphans(loop) == 1 && !keel_iobuf_live_count());
    buf = keel_iobuf_alloc(64); read = keel_io_submit_read(loop, -1, &buf, 0); uint64_t later = keel_io_inflight_id(read);
    CHECK(read && !keel_io_sim_post_cqe(loop, id, (keel_io_result_t){0, KEEL_IO_CANCELED}) &&
          keel_io_sim_post_cqe(loop, later, (keel_io_result_t){1, KEEL_IO_OK}) && !keel_io_reap_orphans(loop));
    keel_io_cancel_inflight(read); CHECK(keel_io_reap_orphans(loop) == 1 && !keel_iobuf_live_count() && keel_io_loop_destroy(loop));
}
typedef struct { keel_io_loop_t* loop; keel_exec_rec_t* exec; uint64_t id; test_signal_t parking; } await_io_t;
static void await_canceled_io(void* arg) {
    await_io_t* state = arg; state->exec = keel_task_current_exec(); keel_iobuf_t* buf = keel_iobuf_alloc(64); keel_inflight_io_t* read = keel_io_submit_read(state->loop, -1, &buf, 0);
    CHECK(read && !buf); state->id = keel_io_inflight_id(read); keel_carrier_set_switch_observer(before_park, &state->parking); keel_io_result_t result = {0};
    CHECK(keel_io_await_inflight(read, &result, &buf) == KEEL_IO_CANCELED && !buf); keel_carrier_set_switch_observer(NULL, NULL); buf = keel_iobuf_alloc(64);
    CHECK(buf && !keel_io_submit_read(state->loop, -1, &buf, 0) && keel_iobuf_free(buf));
}
static void test_linear_io_await_cancellation(void) {
    await_io_t state = {.loop = keel_io_loop_create_simulated()}; keel_ws_sched_t* scheduler = keel_ws_sched_create(1, 4); CHECK(state.loop && scheduler);
    CHECK(ws_spawned(scheduler, await_canceled_io, &state)); CHECK(signal_take(&state.parking, 4 * SECOND_NS)); keel_task_cancel_exec(state.exec);
    CHECK(keel_ws_sched_wait_idle(scheduler, deadline_after(4)) && keel_io_orphan_count(state.loop) == 1 && keel_iobuf_live_count() == 1);
    CHECK(keel_io_sim_post_cqe(state.loop, state.id, (keel_io_result_t){0, KEEL_IO_CANCELED}) && keel_io_reap_orphans(state.loop) == 1 &&
          !keel_iobuf_live_count() && keel_io_loop_destroy(state.loop));
    keel_ws_sched_destroy(scheduler);
}
static void test_linear_io_backpressure(void) {
    keel_io_loop_t* loop = keel_io_loop_create_simulated(); CHECK(loop); uint64_t orphans[128]; size_t admitted = 0;
    for (; admitted < ARRAY_COUNT(orphans); ++admitted) {
        keel_iobuf_t* buf = keel_iobuf_alloc(64); CHECK(buf); keel_inflight_io_t* read = keel_io_submit_read(loop, -1, &buf, 0);
        if (!read) {
            CHECK(buf && keel_iobuf_free(buf)); break;
        }
        CHECK(!buf); orphans[admitted] = keel_io_inflight_id(read); keel_io_cancel_inflight(read);
    }
    CHECK(admitted && admitted < ARRAY_COUNT(orphans) && keel_io_orphan_count(loop) == admitted && keel_iobuf_live_count() == admitted);
    for (size_t i = 0; i < admitted; ++i) {
        CHECK(keel_io_sim_post_cqe(loop, orphans[i], (keel_io_result_t){0, KEEL_IO_CANCELED}));
    }
    CHECK(keel_io_reap_orphans(loop) == admitted &&
          !keel_iobuf_live_count()); keel_iobuf_t* buf = keel_iobuf_alloc(64); keel_inflight_io_t* read = keel_io_submit_read(loop, -1, &buf, 0);
    CHECK(read && keel_io_sim_post_cqe(loop, keel_io_inflight_id(read), (keel_io_result_t){0, KEEL_IO_OTHER}) && keel_io_reap_orphans(loop) == 0); keel_io_result_t result = {0};
    CHECK(keel_io_await_inflight(read, &result, &buf) == KEEL_IO_OK && result.error == KEEL_IO_OTHER && buf && keel_iobuf_free(buf) &&
          !keel_iobuf_live_count() && keel_io_loop_destroy(loop));
}

static void test_fs_attenuation(void) {
    fs_fixture_t fixture; fs_fixture_init(&fixture); const keel_path_view_t path = path_view("file"); const uint8_t value = 42; uint8_t output = 0; size_t count = 0;
    keel_fs_t disk = keel_osfs_as_fs(&fixture.os); CHECK(disk.write_atomic(disk.ctx, false, path, &value, 1) == KEEL_IO_OK); keel_attenuation_cap_t read_only = push_cap(KEEL_CAP_FS_READ);
    CHECK(disk.read_bounded(disk.ctx, path, &output, 1, &count) == KEEL_IO_OK && output == value);
    CHECK(disk.write_atomic(disk.ctx, false, path, &value, 1) == KEEL_IO_PERMISSION_DENIED &&
          keel_osfs_write_at(&fixture.os, path, 0, &value, 1, &count) == KEEL_IO_PERMISSION_DENIED &&
          keel_osfs_remove(&fixture.os, path) == KEEL_IO_PERMISSION_DENIED &&
          keel_osfs_mkdir_all(&fixture.os, path_view("dir")) == KEEL_IO_PERMISSION_DENIED);
    keel_attenuation_cap_t denied = push_cap(KEEL_CAP_FS_WRITE); CHECK(keel_osfs_read_at(&fixture.os, path, 0, &output, 1, &count) == KEEL_IO_PERMISSION_DENIED); keel_cap_pop(denied);
    keel_cap_pop(read_only); keel_memfs_t mem = {0}; keel_fs_t mem_view = keel_memfs_as_fs(&mem); keel_attenuation_cap_t write_only = push_cap(KEEL_CAP_FS_WRITE);
    CHECK(mem_view.write_atomic(mem_view.ctx, false, path, &value, 1) == KEEL_IO_OK && mem_view.read_bounded(mem_view.ctx, path, &output, 1, &count) == KEEL_IO_PERMISSION_DENIED);
    keel_cap_pop(write_only); keel_memfs_destroy(&mem); fs_fixture_destroy(&fixture);
}
static void test_fs_os_scalars_and_scoped_strings(void) {
    fs_fixture_t fixture; fs_fixture_init(&fixture); int64_t fs = keel_fs_os_open(fixture.root.text); CHECK(fs != 0);
    CHECK(keel_fs_os_exists(fs, "missing") == 0 && keel_fs_os_is_file(fs, "missing") == 0);
    CHECK(keel_fs_os_mkdir_all(fs, "nested") == KEEL_IO_OK && keel_fs_os_write_atomic(fs, "a.txt", "hello") == KEEL_IO_OK &&
          keel_fs_os_write_atomic(fs, "nested/b.txt", "old") == KEEL_IO_OK);
    CHECK(keel_fs_os_exists(fs, "nested") == 1 && keel_fs_os_is_dir(fs, "nested") == 1 && keel_fs_os_exists(fs, "a.txt") == 1 &&
          keel_fs_os_is_file(fs, "a.txt") == 1 && keel_fs_os_is_dir(fs, "a.txt") == 0);
    CHECK(keel_fs_os_rename(fs, "a.txt", "nested/b.txt") == KEEL_IO_OK && !keel_fs_os_exists(fs, "a.txt") && keel_fs_os_is_file(fs, "nested/b.txt"));
    CHECK(keel_fs_os_write_atomic(fs, "nested/a-\xe2\x80\x93.txt", "unicode name") == KEEL_IO_OK);
    keel_chunk_mgr_t* arena = keel_arena_create(KEEL_CHUNK_SIZE); keel_mem_push(arena); const char* text = keel_fs_os_read_string(fs, "nested/b.txt", 64);
    CHECK(text_equals(text, "hello") && keel_chunk_validate((keel_managed_ref_t){(char*)text, arena->generation})); const char* entries = keel_fs_os_read_dir(fs, "nested");
    CHECK(text_equals(entries, "a-\xe2\x80\x93.txt\nb.txt\n") && keel_chunk_validate((keel_managed_ref_t){(char*)entries, arena->generation})); keel_managed_ref_t entries_ref = {(char*)entries, arena->generation};
    keel_mem_pop(); keel_arena_destroy(arena); CHECK(!keel_chunk_validate(entries_ref)); const char* cwd = keel_os_cwd(); CHECK(cwd && *cwd && strlen(cwd) > 1); free((char*)cwd);
    CHECK(keel_os_pid() > 0 && keel_wall_now_ns() > INT64_C(1700000000000000000)); CHECK(keel_os_args_count() >= 0); keel_fs_os_destroy(fs); fs_fixture_destroy(&fixture);
}
static void test_osfs_and_mounts(void) {
    fs_fixture_t fixture; fs_fixture_init(&fixture); keel_osfs_t* os = &fixture.os; keel_fs_t disk = keel_osfs_as_fs(os); const keel_path_view_t file = path_view("nested/child/state");
    CHECK(keel_osfs_mkdir_all(os, path_view("nested/./child//")) == KEEL_IO_OK && keel_osfs_mkdir_all(os, path_view("nested/child")) == KEEL_IO_OK);
    CHECK(atomic_write(disk, "nested/child/state", "abcdef") == KEEL_IO_OK); size_t n; uint8_t buf[8] = {0};
    CHECK(keel_osfs_read_at(os, file, 3, buf, sizeof(buf), &n) == KEEL_IO_OK && n == 3 && memcmp(buf, "def", n) == 0); const uint8_t patch[] = {'X', 'Y'};
    CHECK(keel_osfs_write_at(os, file, 2, patch, sizeof(patch), &n) == KEEL_IO_OK && n == 2); CHECK(bounded_read_equals(disk, "nested/child/state", "abXYef"));
    CHECK(keel_osfs_write_at(os, file, UINT64_MAX, patch, sizeof(patch), &n) == KEEL_IO_LIMIT_EXCEEDED && n == 0);
    CHECK(disk.read_bounded(disk.ctx, file, buf, 1, &n) == KEEL_IO_LIMIT_EXCEEDED && n == 0);
    CHECK(atomic_write(disk, "nested/child/state", "new") == KEEL_IO_OK && bounded_read_equals(disk, "nested/child/state", "new"));
    keel_fs_t readonly_disk = keel_fs_read_only(keel_fs_read_only(disk));
    CHECK(atomic_write(readonly_disk, "nested/child/state", "unexpected") == KEEL_IO_READ_ONLY &&
          readonly_disk.write_atomic(readonly_disk.ctx, false, file, patch, sizeof(patch)) == KEEL_IO_READ_ONLY &&
          readonly_disk.remove_file(readonly_disk.ctx, false, file) == KEEL_IO_READ_ONLY &&
          bounded_read_equals(readonly_disk, "nested/child/state", "new"));
    keel_memfs_t memory; keel_memfs_init(&memory); const uint8_t asset_data[] = {'o', 'k'}; const keel_embed_entry_t asset = {"logo", asset_data, sizeof(asset_data)};
    const keel_embedfs_t assets = {&asset, 1}; keel_mountfs_t router; keel_mountfs_init(&router);
    CHECK(keel_mountfs_mount(&router, "disk", disk) && keel_mountfs_mount(&router, "locked", readonly_disk) &&
          keel_mountfs_mount(&router, "assets", keel_embedfs_as_fs(&assets)) && keel_mountfs_mount(&router, "memory", keel_memfs_as_fs(&memory)));
    keel_fs_t vfs = keel_mountfs_as_fs(&router);
    CHECK(atomic_write(vfs, "disk/nested/child/state", "mounted") == KEEL_IO_OK && atomic_write(vfs, "memory/state", "volatile") == KEEL_IO_OK &&
          bounded_read_equals(vfs, "disk/nested/child/state", "mounted") && bounded_read_equals(vfs, "locked/nested/child/state", "mounted") &&
          bounded_read_equals(vfs, "assets/logo", "ok") && bounded_read_equals(vfs, "memory/state", "volatile"));
    CHECK(atomic_write(vfs, "locked/nested/child/state", "bad") == KEEL_IO_READ_ONLY && atomic_write(vfs, "assets/logo", "bad") == KEEL_IO_READ_ONLY &&
          atomic_write(keel_fs_read_only(vfs), "memory/state", "bad") == KEEL_IO_READ_ONLY);
    keel_memfs_destroy(&memory); char first[64], second[64];
    CHECK(keel_osfs_temp_dir(os, first, 1) == KEEL_IO_LIMIT_EXCEEDED && keel_osfs_temp_dir(os, first, sizeof(first)) == KEEL_IO_OK &&
          keel_osfs_temp_dir(os, second, sizeof(second)) == KEEL_IO_OK && strcmp(first, second) != 0 &&
          path_is_dir(join_path(fixture.root.text, first).text) && path_is_dir(join_path(fixture.root.text, second).text));
    CHECK(keel_osfs_remove(os, path_view(first)) == KEEL_IO_OK && keel_osfs_remove(os, path_view(second)) == KEEL_IO_OK &&
          vfs.remove_file(vfs.ctx, vfs.read_only, path_view("disk/nested/child/state")) == KEEL_IO_OK &&
          keel_osfs_remove(os, path_view("nested/child")) == KEEL_IO_OK);
    fs_fixture_destroy(&fixture);
}
#if defined(_WIN32)
static void make_directory_link(const char* link, const char* target) {
    CHECK(create_directory(link)); wchar_t wide_link[test_path_capacity], wide_target[test_path_capacity]; path_wide(link, wide_link, ARRAY_COUNT(wide_link));
    path_wide(target, wide_target, ARRAY_COUNT(wide_target)); static const wchar_t nt_prefix[] = L"\\??\\";
    struct {
        DWORD tag; WORD length, reserved; WORD substitute_offset, substitute_length, print_offset, print_length; wchar_t names[2048];
    } point = {0}; size_t prefix_len = ARRAY_COUNT(nt_prefix) - 1; size_t target_len = wcslen(wide_target); CHECK(prefix_len + 2 * target_len + 2 < ARRAY_COUNT(point.names));
    point.tag = IO_REPARSE_TAG_MOUNT_POINT; point.substitute_length = (WORD)((prefix_len + target_len) * sizeof(wchar_t)); point.print_offset = (WORD)(point.substitute_length + sizeof(wchar_t));
    point.print_length = (WORD)(target_len * sizeof(wchar_t)); point.length = (WORD)(8 + point.print_offset + point.print_length + sizeof(wchar_t));
    memcpy(point.names, nt_prefix, prefix_len * sizeof(wchar_t)); memcpy(point.names + prefix_len, wide_target, (target_len + 1) * sizeof(wchar_t));
    memcpy((char*)point.names + point.print_offset, wide_target, point.print_length + sizeof(wchar_t));
    HANDLE handle = CreateFileW(wide_link, GENERIC_WRITE, 0, NULL, OPEN_EXISTING,
                                FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS, NULL);
    CHECK(handle != INVALID_HANDLE_VALUE); DWORD bytes;
    BOOL created = DeviceIoControl(handle, FSCTL_SET_REPARSE_POINT, &point, 8 + point.length,
                                   NULL, 0, &bytes, NULL);
    CloseHandle(handle); CHECK(created != 0);
}
static bool make_file_link(const char* link, const char* target) {
    wchar_t wide_link[test_path_capacity], wide_target[test_path_capacity]; path_wide(link, wide_link, ARRAY_COUNT(wide_link)); path_wide(target, wide_target, ARRAY_COUNT(wide_target));
    const DWORD allow_unprivileged = 0x2;
    if (CreateSymbolicLinkW(wide_link, wide_target, allow_unprivileged)) return true;
    if (GetLastError() == ERROR_INVALID_PARAMETER &&
        CreateSymbolicLinkW(wide_link, wide_target, 0)) return true;
    CHECK(GetLastError() == ERROR_PRIVILEGE_NOT_HELD); fputs("file symlink case skipped on Windows without symlink privilege\n", stderr);
    return false;
}
#else
static void make_directory_link(const char* link, const char* target) { CHECK(symlink(target, link) == 0); }
static bool make_file_link(const char* link, const char* target) {
    CHECK(symlink(target, link) == 0);
    return true;
}
#endif
static bool path_denied(keel_io_err_t status) { return status == KEEL_IO_PERMISSION_DENIED || status == KEEL_IO_INVALID_PATH; }
static void assert_blocked(keel_osfs_t* os, keel_path_view_t path) {
    keel_fs_t disk = keel_osfs_as_fs(os); uint8_t buffer[32]; const uint8_t changed[] = "changed"; uint8_t byte = 'X'; size_t n;
    CHECK(path_denied(disk.read_bounded(disk.ctx, path, buffer, sizeof(buffer), &n)) &&
          path_denied(disk.write_atomic(disk.ctx, disk.read_only, path, changed, sizeof(changed) - 1)) &&
          path_denied(keel_osfs_write_at(os, path, 0, &byte, 1, &n)) && path_denied(keel_osfs_remove(os, path)));
}
#if !defined(_WIN32)
typedef struct { const char* stable; const char* staged; const char* link; test_signal_t started; } path_substitution_t;
static void substitute_path(void* arg) {
    path_substitution_t* paths = arg; CHECK(rename(paths->stable, paths->staged) == 0 && rename(paths->link, paths->stable) == 0); signal_post(&paths->started);
    for (int i = 0; i < 200; ++i) {
        CHECK(rename(paths->stable, paths->link) == 0 && rename(paths->staged, paths->stable) == 0 && rename(paths->stable, paths->staged) == 0 &&
              rename(paths->link, paths->stable) == 0);
    }
}
#endif

static void test_osfs_confinement(void) {
    fs_fixture_t fixture; fs_fixture_init(&fixture); const test_path_t sentinel = join_path(fixture.outside.text, "sentinel"); const test_path_t hop = join_path(fixture.root.text, "hop");
    const test_path_t escape = join_path(fixture.root.text, "escape"); write_test_file(sentinel.text, "outside"); make_directory_link(hop.text, fixture.outside.text);
    bool file_link = make_file_link(escape.text, sentinel.text); keel_osfs_t* os = &fixture.os; assert_blocked(os, path_view("../outside/sentinel")); assert_blocked(os, path_view(sentinel.text));
    assert_blocked(os, path_view("hop/sentinel")); const char embedded_nul[] = "sentinel\0/hidden"; assert_blocked(os, (keel_path_view_t){embedded_nul, sizeof(embedded_nul) - 1});
    assert_blocked(os, path_view("C:\\outside\\sentinel"));
    if (file_link) {
        assert_blocked(os, path_view("escape")); CHECK(path_is_symlink(escape.text));
    }
    const test_path_t created = join_path(fixture.outside.text, "created"); CHECK(keel_osfs_mkdir_all(os, path_view("hop/created")) != KEEL_IO_OK && !path_exists(created.text));
#if !defined(_WIN32)
    const test_path_t stable = join_path(fixture.root.text, "stable"); const test_path_t staged = join_path(fixture.root.text, "staged");
    const test_path_t link = join_path(fixture.root.text, "alternate"); CHECK(create_directory(stable.text)); make_directory_link(link.text, fixture.outside.text);
    path_substitution_t paths = {.stable = stable.text, .staged = staged.text, .link = link.text}; keel_os_thread_t substitution = start_thread(substitute_path, &paths);
    CHECK(signal_take(&paths.started, 2 * SECOND_NS));
    for (int i = 0; i < 200; ++i) {
        uint8_t payload = 'X'; size_t n; keel_osfs_write_at(os, path_view("stable/sentinel"), 0, &payload, 1, &n);
    }
    keel_os_thread_join(substitution);
#endif
    FILE* check = open_test_file(sentinel.text, false); CHECK(check); char actual[sizeof("outside")]; size_t n = fread(actual, 1, sizeof(actual), check);
    CHECK(!ferror(check) && fclose(check) == 0); CHECK(n == sizeof("outside") - 1 && memcmp(actual, "outside", n) == 0); fs_fixture_destroy(&fixture);
}
#if defined(__APPLE__) || defined(__linux__)
static void test_osfs_root_path_identity(void) {
    fs_fixture_t fixture; fs_fixture_init(&fixture); keel_fs_t disk = keel_osfs_as_fs(&fixture.os); const test_path_t directory = join_path(fixture.root.text, "directory");
    CHECK(create_directory(directory.text)); CHECK(atomic_write(disk, "directory/record", "original") == KEEL_IO_OK && bounded_read_equals(disk, "directory//./record", "original"));
    const test_path_t moved = join_path(fixture.scratch.text, "root-neighbor"); CHECK(rename(fixture.root.text, moved.text) == 0); CHECK(create_directory(fixture.root.text));
    const test_path_t replacement = join_path(fixture.root.text, "record"); write_test_file(replacement.text, "different directory");
#if defined(__APPLE__)
    // The sibling shares the original path prefix but is outside its boundary.
    assert_blocked(&fixture.os, path_view("directory/record")); const test_path_t moved_directory = join_path(moved.text, "directory");
    const test_path_t moved_new = join_path(moved_directory.text, "new"); const test_path_t moved_record = join_path(moved_directory.text, "record");
    CHECK(keel_osfs_mkdir_all(&fixture.os, path_view("directory/new")) == KEEL_IO_PERMISSION_DENIED && !path_exists(moved_new.text)); CHECK(path_exists(moved_record.text));
#else
    CHECK(bounded_read_equals(disk, "directory/record", "original")); uint8_t byte; size_t count;
    CHECK(keel_osfs_read_at(&fixture.os, path_view("record"), 0, &byte, 1, &count) == KEEL_IO_NOT_FOUND);
#endif
    fs_fixture_destroy(&fixture);
}
#endif
enum { old_record_size = 8192, fresh_record_size = 16384 };
typedef struct {
    keel_fs_t disk; const char* old; const char* fresh; test_signal_t started; _Atomic bool done;
} atomic_visibility_t;
static void read_while_replacing(void* arg) {
    atomic_visibility_t* test = arg; uint8_t bytes[fresh_record_size]; bool first_read = true;
    do {
        size_t n; CHECK(test->disk.read_bounded(test->disk.ctx, path_view("record"), bytes, sizeof(bytes), &n) == KEEL_IO_OK);
        CHECK((n == old_record_size && memcmp(bytes, test->old, n) == 0) || (n == fresh_record_size && memcmp(bytes, test->fresh, n) == 0));
        if (first_read) {
            signal_post(&test->started); first_read = false;
        }
    } while (!atomic_load_explicit(&test->done, memory_order_acquire));
}
static void test_osfs_atomic_visibility(void) {
    fs_fixture_t fixture; fs_fixture_init(&fixture); keel_fs_t disk = keel_osfs_as_fs(&fixture.os); char* old = repeated_text("", 'a', old_record_size, "");
    char* fresh = repeated_text("", 'b', fresh_record_size, ""); CHECK(atomic_write(disk, "record", old) == KEEL_IO_OK);
#if defined(_WIN32)
    enum { reader_count = 4, replacements = 128 };
#else
    enum { reader_count = 1, replacements = 24 };
#endif
    atomic_visibility_t test = {.disk = disk, .old = old, .fresh = fresh}; keel_os_thread_t readers[reader_count];
    for (size_t i = 0; i < reader_count; ++i) readers[i] = start_thread(read_while_replacing, &test);
    for (size_t i = 0; i < reader_count; ++i)
        CHECK(signal_take(&test.started, 2 * SECOND_NS));
    for (int i = 0; i < replacements; ++i)
        CHECK(atomic_write(disk, "record", i % 2 ? old : fresh) == KEEL_IO_OK);
    atomic_store_explicit(&test.done, true, memory_order_release);
    for (size_t i = 0; i < reader_count; ++i) keel_os_thread_join(readers[i]);
    free(fresh); free(old); fs_fixture_destroy(&fixture);
}
#if !defined(_WIN32)
static void test_osfs_temp_entry_identity(void) {
    fs_fixture_t fixture; fs_fixture_init(&fixture); const test_path_t owned = join_path(fixture.root.text, "owned"); const test_path_t other = join_path(fixture.root.text, "other");
    const test_path_t link = join_path(fixture.root.text, "link"); write_test_file(owned.text, "open file"); write_test_file(other.text, "different file");
    CHECK(symlink("owned", link.text) == 0); int parent = open(fixture.root.text, O_RDONLY | O_DIRECTORY); CHECK(parent >= 0); int file = openat(parent, "owned", O_RDONLY); CHECK(file >= 0);
    CHECK(keel_osfs_same_file_entry(file, parent, "owned") && !keel_osfs_same_file_entry(file, parent, "other") &&
          !keel_osfs_same_file_entry(file, parent, "link") && !keel_osfs_same_file_entry(file, parent, "missing"));
    CHECK(close(file) == 0 && close(parent) == 0); fs_fixture_destroy(&fixture);
}
static void test_osfs_failed_write_cleans_up(void) {
    fs_fixture_t fixture; fs_fixture_init(&fixture); keel_fs_t disk = keel_osfs_as_fs(&fixture.os); CHECK(atomic_write(disk, "record", "stable") == KEEL_IO_OK); struct rlimit initial = {0};
    CHECK(getrlimit(RLIMIT_FSIZE, &initial) == 0); void (*previous)(int) = signal(SIGXFSZ, SIG_IGN); CHECK(previous != SIG_ERR); struct rlimit limit = initial; limit.rlim_cur = 1;
    CHECK(setrlimit(RLIMIT_FSIZE, &limit) == 0); keel_io_err_t failure = atomic_write(disk, "record", "replacement");
    CHECK(setrlimit(RLIMIT_FSIZE, &initial) == 0 && signal(SIGXFSZ, previous) != SIG_ERR); CHECK(failure != KEEL_IO_OK && bounded_read_equals(disk, "record", "stable"));
    DIR* dir = opendir(fixture.root.text); CHECK(dir); size_t entries = 0; struct dirent* entry; errno = 0;
    while ((entry = readdir(dir)) != NULL) {
        if (strcmp(entry->d_name, ".") == 0 || strcmp(entry->d_name, "..") == 0) continue;
        CHECK(strcmp(entry->d_name, "record") == 0); ++entries;
    }
    CHECK(errno == 0 && closedir(dir) == 0); CHECK(entries == 1); fs_fixture_destroy(&fixture);
}
#endif

int main(void) {
    CHECK(keel_os_mutex_init(&signal_mutex) && keel_os_cond_init(&signal_changed));
    test_attenuation_cap(); test_hierarchical_budget();
    test_linear_io_native(); test_linear_io_simulated(); test_linear_io_await_cancellation(); test_linear_io_backpressure();
#if !defined(_WIN32)
    test_osfs_temp_entry_identity(); test_osfs_failed_write_cleans_up();
#endif
    test_read_interleaving(false); test_read_interleaving(true);
    test_socket_reactor(1); test_socket_reactor(4); test_udp_reactor();
    test_http_keep_alive(); test_http_incomplete_message(); test_http_header_syntax();
    test_buffered_http_requests(); test_buffered_http_rejections(); test_buffered_http_responses(); test_sharded_http_keep_alive();
    test_reactor_deadlines_and_cancel(); test_reactor_watch_rehash_stress(); test_reactor_async_watch(); test_reactor_close_wake_order();
    keel_reactor_t* standalone = keel_reactor_create();
    keel_reactor_t* reactors[] = {standalone, keel_default_reactor()};
    for (size_t i = 0; i < ARRAY_COUNT(reactors); ++i) {
#if defined(_WIN32)
        test_reactor_socket_close_during_poll(reactors[i]);
#else
        test_reactor_descriptor_reuse(reactors[i]);
#endif
    }
    keel_reactor_destroy(standalone);
    test_offload_saturation(); test_offload_shutdown(); test_offload_deadlines(); test_single_carrier_destroy(); test_legacy_offload();
    test_fs_os_scalars_and_scoped_strings(); test_fs_attenuation(); test_osfs_and_mounts(); test_osfs_confinement();
#if defined(__APPLE__) || defined(__linux__)
    test_osfs_root_path_identity();
#endif
    test_osfs_atomic_visibility();
    keel_os_cond_destroy(&signal_changed); keel_os_mutex_destroy(&signal_mutex);
    return EXIT_SUCCESS;
}
