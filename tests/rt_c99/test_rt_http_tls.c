#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#elif !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif

#include "kova/runtime/rt_http_tls.h"
#include "kova/runtime/rt_collections.h"
#include "kova/runtime/rt_tls_dyn.h"
#include "../../runtime/native/rt_tls_config.h"

#if defined(__clang__)
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wc11-extensions"
#pragma clang diagnostic ignored "-Wtypedef-redefinition"
#elif defined(__GNUC__)
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wpedantic"
#endif
#include "kova/runtime/rt_io.h"
#if defined(__clang__)
#pragma clang diagnostic pop
#elif defined(__GNUC__)
#pragma GCC diagnostic pop
#endif

#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
#include <process.h>
#include <winsock2.h>
#include <windows.h>
#else
#if !defined(KEEL_TLS_STATIC_OPENSSL) && !defined(KEEL_TLS_STATIC_AWS_LC)
#include <dlfcn.h>
#endif
#include <errno.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/ioctl.h>
#include <time.h>
#include <sys/wait.h>
#include <unistd.h>
#endif

/*
 * Assertion mapping from tests/test_rt_http_tls.cpp at 8f4419a4.
 *
 * - test_chunk_codec is now covered by tests/fixtures/std_http_wire_demo.kova.
 *   The pipeline tests compare exact frames with coalesced and split reads.
 * - test_rejection -> reject_frame, with all ten inputs in source order.
 * - test_response_writer_bytes and its rejection cases are now covered by
 *   tests/fixtures/std_http_wire_demo.kova. This C suite retains the transport
 *   round-trip and large-body delivery checks.
 * - test_wire_tail_aliases, test_idle_wire_borrows_no_buffer and
 *   test_oversized_body_grows_and_releases retain the alias and pool checks.
 * - test_timeout, test_keep_alive_idle_timeout and the trusted TLS server
 *   share expect_timeout. test_drain_deadline and
 *   test_managed_wait_readable_shutdown retain shutdown checks in order.
 * - Scratch, shell_path and issue_certs map to create_scratch,
 *   append_openssl_path and issue_certs. OpenSSL runs from the launch directory
 *   with quoted scratch paths, the same CA pair and localhost extensions.
 * - test_https -> serve_https and test_https, with the trusted, wrong CA
 *   and wrong hostname calls in main. test_idle_https_shutdown ->
 *   serve_managed_https and test_idle_https_shutdown, including clean EOF
 *   on close_notify. main retains the backend-disabled assertion.
 * - Socket, Wire, Peers, and Shutdown setup checks map to open_socket,
 *   open_wire, open_peers, open_managed_wire, open_shutdown and accept_peer.
 *   Wire::expect and Wire::send map to expect_frame and send_frame.
 */

uint64_t keel_monotonic_now_ns(void);
const char* keel_http_wire_tail(const char* text, int64_t start);
int64_t keel_net_dns_burst_for_test(void);
int64_t keel_str_byte_at(const char* text, int64_t index);
int64_t keel_str_byte_at_known(const char* bytes, int64_t length, int64_t index);

#define REQUEST_HEAD "POST / HTTP/1.1\r\nHost: localhost\r\n"
#define CHUNKED_REQUEST REQUEST_HEAD "Transfer-Encoding: Chunked\r\n\r\n" \
    "3;tag=\"a\\\"b\"\r\none\r\n03\r\ntwo\r\n0\r\nX-Trace: done\r\n\r\n"
#define FIXED_REQUEST REQUEST_HEAD "Content-Length: 3\r\n\r\nend"

static const char chunked[] = CHUNKED_REQUEST;
static const char fixed[] = FIXED_REQUEST;
static const char request_pipeline[] = CHUNKED_REQUEST FIXED_REQUEST;
static const uint64_t second = 1000000000;
static const uint64_t timeout_deadline = 150 * 1000000;
static const uint64_t idle_deadline = 200 * 1000000;
static const uint64_t happy_path_deadline = 1500 * 1000000;
static const long readiness_sleep_us = 10000;
static const long stream_progress_sleep_us = 1000;
static const int64_t max_frame = 1048576 + 32768;

static void require(bool condition, const char* message) {
    if (!condition) {
        fprintf(stderr, "FAIL: %s\n", message);
        exit(EXIT_FAILURE);
    }
}

typedef struct {
#ifdef _WIN32
    HANDLE handle;
#else
    pthread_t handle;
#endif
    void (*run)(void*);
    void* arg;
} worker_t;

#ifdef _WIN32
static unsigned __stdcall run_worker(void* arg) {
#else
static void* run_worker(void* arg) {
#endif
    worker_t* worker = arg;
    worker->run(worker->arg);
    return 0;
}

static void start_worker(worker_t* worker, void (*run)(void*), void* arg) {
    worker->run = run;
    worker->arg = arg;
#ifdef _WIN32
    worker->handle = (HANDLE)_beginthreadex(NULL, 0, run_worker, worker, 0, NULL);
    require(worker->handle != NULL, "start test thread");
#else
    require(pthread_create(&worker->handle, NULL, run_worker, worker) == 0, "start test thread");
#endif
}

static void join_worker(worker_t* worker) {
#ifdef _WIN32
    require(WaitForSingleObject(worker->handle, INFINITE) == WAIT_OBJECT_0, "join test thread");
    CloseHandle(worker->handle);
#else
    require(pthread_join(worker->handle, NULL) == 0, "join test thread");
#endif
}

static void sleep_us(long micros) {
#ifdef _WIN32
    Sleep((DWORD)(micros / 1000));
#else
    struct timespec delay = {micros / 1000000, (micros % 1000000) * 1000};
    while (nanosleep(&delay, &delay) != 0) {
        require(errno == EINTR, "sleep in test thread");
    }
#endif
}

typedef struct {
    int64_t wire;
    int64_t result;
    bool scan;
#ifdef _WIN32
    HANDLE started;
#else
    pthread_mutex_t mutex;
    pthread_cond_t ready;
    bool started;
#endif
} readiness_t;

static void wait_readable(void* arg) {
    readiness_t* state = arg;
#ifdef _WIN32
    require(SetEvent(state->started) != 0, "signal readiness thread start");
#else
    pthread_mutex_lock(&state->mutex);
    state->started = true;
    pthread_cond_signal(&state->ready);
    pthread_mutex_unlock(&state->mutex);
#endif
    state->result = state->scan ? keel_http_wire_scan_begin(state->wire, 0, max_frame)
                                : keel_http_wire_wait_readable(state->wire);
}

static void start_wire_wait(worker_t* worker, readiness_t* state, int64_t wire, bool scan) {
    state->wire = wire;
    state->scan = scan;
#ifdef _WIN32
    state->started = CreateEventA(NULL, TRUE, FALSE, NULL);
    require(state->started != NULL, "create readiness thread event");
    start_worker(worker, wait_readable, state);
    require(WaitForSingleObject(state->started, INFINITE) == WAIT_OBJECT_0, "wait for readiness thread start");
#else
    state->started = false;
    require(pthread_mutex_init(&state->mutex, NULL) == 0, "create readiness thread mutex");
    require(pthread_cond_init(&state->ready, NULL) == 0, "create readiness thread condition");
    pthread_mutex_lock(&state->mutex);
    start_worker(worker, wait_readable, state);
    while (!state->started) {
        require(pthread_cond_wait(&state->ready, &state->mutex) == 0, "wait for readiness thread start");
    }
    pthread_mutex_unlock(&state->mutex);
#endif
    /* Give the waiter time to enter the runtime after the start signal. */
    sleep_us(readiness_sleep_us);
}

static void start_readiness_wait(worker_t* worker, readiness_t* state, int64_t wire) {
    start_wire_wait(worker, state, wire, false);
}

static int64_t finish_readiness_wait(worker_t* worker, readiness_t* state) {
    join_worker(worker);
#ifdef _WIN32
    CloseHandle(state->started);
#else
    pthread_cond_destroy(&state->ready);
    pthread_mutex_destroy(&state->mutex);
#endif
    return state->result;
}

static int64_t open_socket(int64_t fd) {
    require(fd >= 0, "open socket");
    return fd;
}

static int64_t open_wire(int64_t* fd, int64_t tls) {
    const int64_t wire = keel_http_wire_open(*fd, tls, NULL);
    *fd = -1;
    require(wire > 0, "open HTTP wire");
    keel_http_wire_timeouts(wire, happy_path_deadline, happy_path_deadline);
    return wire;
}

static int64_t open_managed_wire(int64_t peer, int64_t tls) {
    const int64_t wire = keel_http_wire_open_peer(peer, tls);
    require(wire > 0, "open managed HTTP wire");
    keel_http_wire_timeouts(wire, happy_path_deadline, happy_path_deadline);
    return wire;
}

static bool frame_equals(const char* raw, const char* expected) {
    const bool equal = raw && strcmp(raw, expected) == 0;
    /* Clean EOF is a borrowed empty string. Nonempty frames are owned. */
    if (raw && *raw) free((void*)raw);
    return equal;
}

int64_t keel_test_http_frame_length(int64_t handle, int64_t limit, int32_t mode);
int64_t kova_http_step_scan_next(int64_t handle, int32_t header, int64_t limit,
                                 int64_t* out_fd, uint32_t* out_events, uint64_t* out_deadline);
int64_t kova_http_step_send_parts(int64_t handle, const void* head, int64_t head_size,
                                  const void* body, int64_t body_size,
                                  int64_t* sent_inout, uint64_t pending_deadline, int64_t* out_fd,
                                  uint32_t* out_events, uint64_t* out_deadline);

static const char* receive_frame(int64_t wire, int64_t limit, int32_t mode) {
    const int64_t count = keel_test_http_frame_length(wire, limit, mode);
    if (count < 0) return NULL;
    if (count == 0) return "";
    return keel_http_wire_scan_take(wire, count);
}

static void expect_frame(int64_t wire, const char* expected, int32_t response) {
    const char* raw = receive_frame(wire, max_frame, response);
    const size_t received = raw ? strlen(raw) : 0;
    if (frame_equals(raw, expected)) return;
    fprintf(stderr, "FAIL: unexpected HTTP frame (mode %d, wire error %d, expected %zu bytes, received %zu)\n",
            (int)response, (int)keel_http_wire_error(wire), strlen(expected), received);
    exit(EXIT_FAILURE);
}

static void send_frame(int64_t wire, const char* bytes) {
    const int64_t size = (int64_t)strlen(bytes);
    require(keel_http_wire_send(wire, bytes, size) == size, "write HTTP frame");
}

typedef struct {
    int64_t listener;
    int64_t client;
    int64_t server;
} peers_t;

static peers_t open_peers(void) {
    peers_t peers;
    peers.listener = open_socket(keel_tcp_listen_loopback(0));
    peers.client = open_socket(keel_tcp_connect_loopback(keel_tcp_local_port(peers.listener)));
    peers.server = open_socket(keel_tcp_accept(peers.listener));
    return peers;
}

static void close_peers(const peers_t* peers) {
    if (peers->server >= 0) keel_tcp_close(peers->server);
    if (peers->client >= 0) keel_tcp_close(peers->client);
    keel_tcp_close(peers->listener);
}

static void expect_closed_writer(int64_t wire, uint64_t generation) {
    require(keel_http_wire_writer_begin(wire, 4) == 0, "closed wire cannot start a writer");
    require(keel_http_wire_writer_take(wire, generation, 0) == KEEL_HTTP_MALFORMED,
            "stale writer rejects even an empty chunk");
    require(keel_http_wire_writer_take(wire, generation, 1) == KEEL_HTTP_MALFORMED,
            "stale writer rejects a payload chunk");
    require(keel_http_wire_writer_finish(wire, generation) == 0,
            "stale writer completion is harmless");
}

static void test_writer_after_wire_destroy(void) {
    const int64_t handles = keel_rt_audit_live_handles();
    const int64_t bytes = keel_rt_audit_live_bytes();
    peers_t peers = open_peers();
    const int64_t wire = open_wire(&peers.server, 0);
    const uint64_t generation = keel_http_wire_writer_begin(wire, 4);
    require(generation != 0, "start writer before destroying wire");
    require(keel_http_wire_writer_take(wire, generation, 3) == 0, "spend live writer budget");
    require(keel_http_wire_writer_finish(wire, generation) == 1, "finish writer before close");
    keel_http_wire_destroy(wire);
    expect_closed_writer(wire, generation);
    require(!keel_http_wire_opened(wire) && keel_http_wire_flags(wire) == -1,
            "destroyed wire is closed");
    require(strcmp(keel_http_wire_host(wire), "") == 0, "destroyed wire has no borrowed host");
    require(!keel_http_wire_claim(wire) && !keel_http_wire_can_keep_alive(wire) &&
            !keel_http_wire_complete(wire), "destroyed wire rejects keep-alive gates");
    require(keel_http_wire_send(wire, "x", 1) == KEEL_HTTP_IO_FAILED,
            "destroyed wire rejects transport writes");
    keel_http_wire_set_flags(wire, 7);
    keel_http_wire_timeouts(wire, happy_path_deadline, happy_path_deadline);
    keel_http_wire_scan_fail(wire, KEEL_HTTP_MALFORMED);
    keel_http_wire_disconnect(wire);
    keel_http_wire_destroy(wire);
    close_peers(&peers);

    // Cross registry bucket reuse as well as allocator address reuse. A stale
    // ID must never resolve to a replacement, even with the same generation.
    for (int i = 0; i < 512; ++i) {
        peers = open_peers();
        const int64_t replacement = open_wire(&peers.server, 0);
        require(replacement != wire, "wire IDs are never reused");
        const uint64_t current = keel_http_wire_writer_begin(replacement, 4);
        require(current == generation, "replacement has the same writer generation");
        expect_closed_writer(wire, generation);
        keel_http_wire_destroy(wire);
        require(keel_http_wire_writer_take(replacement, current, 4) == 0,
                "stale copy cannot consume replacement writer budget");
        require(keel_http_wire_writer_finish(replacement, current) == 1,
                "stale copy cannot finish replacement writer");
        const uint64_t unfinished = keel_http_wire_writer_begin(replacement, 4);
        keel_http_wire_disconnect(replacement);
        expect_closed_writer(replacement, unfinished);
        keel_http_wire_destroy(replacement);
        expect_closed_writer(replacement, unfinished);
        close_peers(&peers);
    }
    require(keel_rt_audit_live_handles() == handles && keel_rt_audit_live_bytes() == bytes,
            "retiring wire IDs leaks no handles or connection storage");
}

static void test_pipelined(const char* first) {
    const size_t first_size = strlen(first);
    const size_t size = first_size + sizeof(fixed) - 1;
    char* pipeline = malloc(size);
    require(pipeline != NULL, "allocate request pipeline");
    memcpy(pipeline, first, first_size);
    memcpy(pipeline + first_size, fixed, sizeof(fixed) - 1);

    peers_t peers = open_peers();
    const int64_t wire = open_wire(&peers.server, 0);
    require(keel_tcp_send_bytes(peers.client, pipeline, (int64_t)size) == (int64_t)size,
            "write pipelined requests");
    free(pipeline);
    expect_frame(wire, first, 0);
    expect_frame(wire, fixed, 0);
    keel_http_wire_destroy(wire);
    close_peers(&peers);
}

static void test_fragmented_pipeline(void) {
    const char format[] = REQUEST_HEAD "X-Pad: %*s\r\nTransfer-Encoding: Chunked\r\n\r\n"
                          "%x;tag=\"a\\\"b\"\r\n%0*d\r\n0\r\nX-Trace: done\r\n\r\n";
    /* Queue the whole pipeline. The header exceeds the 16 KiB receive
     * buffer and the chunk extends past its first growth to 32 KiB. */
    enum { header_padding = 16 * 1024, chunk_size = 20 * 1024 };
    char first[header_padding + chunk_size + sizeof(format)];
    const int size = snprintf(first, sizeof(first), format, header_padding, "",
                              (unsigned)chunk_size, chunk_size, 0);
    require(size > 0 && (size_t)size < sizeof(first), "format fragmented request");
    test_pipelined(first);
}

static void reject_frame(const char* bytes, int64_t size, int32_t expected, int64_t limit) {
    peers_t peers = open_peers();
    const int64_t wire = open_wire(&peers.server, 0);
    require(keel_tcp_send_bytes(peers.client, bytes, size) == size, "write rejected frame");
    keel_tcp_close(peers.client);
    peers.client = -1;
    require(!receive_frame(wire, limit, 0), "reject invalid frame");
    require(keel_http_wire_error(wire) == expected, "specific framing error");
    keel_http_wire_destroy(wire);
    close_peers(&peers);
}

static void test_receive_binary_chunk(void) {
    const char expected[] = REQUEST_HEAD "Transfer-Encoding: chunked\r\n\r\n"
                           "3\r\na\0\xff\r\n0\r\n\r\n";
    const int64_t size = sizeof(expected) - 1;
    peers_t peers = open_peers();
    const int64_t wire = open_wire(&peers.server, 0);
    require(keel_tcp_send_bytes(peers.client, expected, size) == size, "send counted binary chunk");
    const int64_t count = keel_test_http_frame_length(wire, max_frame, 0);
    require(count == size, "measure binary chunk frame");
    const char* frame = keel_http_wire_scan_take(wire, count);
    require(frame && memcmp(frame, expected, (size_t)count) == 0, "receive counted binary chunk");
    free((void*)frame);
    keel_http_wire_destroy(wire);
    close_peers(&peers);
}

static void test_rejection(void) {
#define TE "Transfer-Encoding: chunked\r\n"
#define CL "Content-Length: 0\r\n"
#define REJECT(bytes, error) reject_frame(bytes, sizeof(bytes) - 1, error, max_frame)

    REJECT(REQUEST_HEAD TE CL "\r\n0\r\n\r\n", KEEL_HTTP_MALFORMED);
    REJECT(REQUEST_HEAD CL TE "\r\n0\r\n\r\n", KEEL_HTTP_MALFORMED);
    REJECT(REQUEST_HEAD CL CL "\r\n", KEEL_HTTP_MALFORMED);
    REJECT(REQUEST_HEAD TE "\r\ng\r\n", KEEL_HTTP_MALFORMED);
    REJECT(REQUEST_HEAD TE "\r\n1\r\na\n0\r\n\r\n", KEEL_HTTP_MALFORMED);
    REJECT(REQUEST_HEAD TE "\r\n0\r\n" CL "\r\n", KEEL_HTTP_MALFORMED);
    REJECT(REQUEST_HEAD TE "\r\n200000\r\n", KEEL_HTTP_TOO_LARGE);
    reject_frame(chunked, sizeof(chunked) - 1, KEEL_HTTP_TOO_LARGE, sizeof(chunked) - 2);
    REJECT(REQUEST_HEAD TE "\r\n0\r\n", KEEL_HTTP_INCOMPLETE);

#undef REJECT
#undef CL
#undef TE
}

static void check_send_parts(const char* head, const char* body, int32_t parse_as) {
    peers_t peers = open_peers();
    const int64_t server = open_wire(&peers.server, 0);
    const int64_t client = open_wire(&peers.client, 0);
    const int64_t body_size = parse_as == 2 ? 0 : (int64_t)strlen(body);
    const int64_t sent = keel_http_wire_send_parts(server, head, (int64_t)strlen(head),
                                                   body, body_size);
    require(sent == (int64_t)strlen(head) + body_size, "send-parts byte count");
    const size_t expected_size = strlen(head) + (size_t)body_size;
    char* expected = malloc(expected_size + 1);
    require(expected != NULL, "allocate expected response");
    memcpy(expected, head, strlen(head));
    if (body_size) memcpy(expected + strlen(head), body, (size_t)body_size);
    expected[expected_size] = '\0';
    expect_frame(client, expected, parse_as);
    free(expected);
    keel_http_wire_destroy(client);
    keel_http_wire_destroy(server);
    close_peers(&peers);
}

static void test_send_parts(void) {
    check_send_parts("HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 5\r\n"
                     "Connection: keep-alive\r\n\r\n", "hello", 1);
    check_send_parts("HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 5\r\n"
                     "Connection: keep-alive\r\n\r\n", "hello", 2);
}

static void test_send_binary_parts(void) {
    const char payload[] = {'h', '\0', 'b', (char)0xff};
    peers_t peers = open_peers();
    const int64_t fd = peers.server;
    const int64_t wire = open_wire(&peers.server, 0);
    require(keel_http_wire_send_parts(wire, NULL, 0, NULL, 0) == 0, "send empty parts");
    require(keel_http_wire_send_parts(wire, NULL, 0, NULL, 1) == KEEL_HTTP_IO_FAILED,
            "reject null bytes for a nonempty part");
    require(keel_http_wire_send_parts(wire, payload, INT64_MAX, payload, 1) == KEEL_HTTP_IO_FAILED,
            "reject overflowing part lengths");
    require(keel_http_wire_send_parts(wire, payload, 2, payload + 2, 2) == sizeof(payload),
            "send parts with embedded NUL and unsigned bytes");
    char received[sizeof(payload)];
    size_t used = 0;
    while (used < sizeof(received)) {
        int64_t count = keel_tcp_recv_bytes(peers.client, received + used, sizeof(received) - used, 0);
        require(count > 0, "read scatter/gather payload");
        used += (size_t)count;
    }
    require(memcmp(received, payload, sizeof(payload)) == 0, "receive the exact byte concatenation");
#ifdef _WIN32
    require(shutdown((SOCKET)fd, SD_SEND) == 0, "close scatter/gather send side");
#else
    require(shutdown((int)fd, SHUT_WR) == 0, "close scatter/gather send side");
#endif
    require(keel_tcp_recv_bytes(peers.client, received, sizeof(received), 0) == 0,
            "receive EOF immediately after the expected bytes");
    require(keel_http_wire_send_parts(wire, payload, 2, payload + 2, 2) == KEEL_HTTP_IO_FAILED,
            "propagate the terminal scatter/gather error");
    keel_http_wire_destroy(wire);
    close_peers(&peers);
}

static void test_known_byte_bounds(void) {
    const char bytes[] = {'a', '\0', (char)0xff};
    require(keel_str_byte_at_known(bytes, sizeof(bytes), 1) == 0, "read an embedded NUL");
    require(keel_str_byte_at_known(bytes, sizeof(bytes), 2) == 255, "read the last unsigned byte");
    require(keel_str_byte_at_known(bytes, sizeof(bytes), sizeof(bytes)) == -1, "reject past the byte span");
    require(keel_str_byte_at_known(bytes, sizeof(bytes), -1) == -1, "reject a negative index");
    require(keel_str_byte_at_known(bytes, 0, 0) == -1, "reject access into an empty span");
    require(keel_str_byte_at_known(NULL, 1, 0) == -1, "reject null storage");
    require(keel_str_byte_at(bytes, 0) == 'a' && keel_str_byte_at(bytes, 1) == -1 &&
            keel_str_byte_at(bytes, INT64_MAX) == -1, "legacy C string access stops at NUL");
}

static char* make_body(const char* head, size_t body_size, int fill) {
    const size_t head_size = strlen(head);
    char* bytes = malloc(head_size + body_size + 1);
    require(bytes != NULL, "allocate test body");
    memcpy(bytes, head, head_size);
    memset(bytes + head_size, fill, body_size);
    bytes[head_size + body_size] = '\0';
    return bytes;
}

typedef struct {
    int64_t server;
    const char* body;
    int64_t expected_size;
} large_response_t;

static void send_large_response(void* arg) {
    const large_response_t* response = arg;
    const char head[] =
        "HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nContent-Length: 614400\r\n"
        "Connection: keep-alive\r\n\r\n";
    require(keel_http_wire_send_parts(response->server, head, (int64_t)strlen(head),
                                      response->body, (int64_t)strlen(response->body)) ==
                response->expected_size, "send 600 KiB response");
}

static void test_response_writer_large_body(void) {
    const char head[] =
        "HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nContent-Length: 614400\r\n"
        "Connection: keep-alive\r\n\r\n";
    const size_t body_size = 600 * 1024;
    char* body = make_body("", body_size, 'a');
    char* expected = make_body(head, body_size, 'a');
    peers_t peers = open_peers();
    /* This makes the first vector write cross the head/body boundary
     * without fitting the whole response in the socket send buffer. */
    const int send_buffer = 4096;
#ifdef _WIN32
    require(setsockopt((SOCKET)peers.server, SOL_SOCKET, SO_SNDBUF, (const char*)&send_buffer,
                       sizeof(send_buffer)) == 0, "limit scatter/gather send buffer");
#else
    require(setsockopt((int)peers.server, SOL_SOCKET, SO_SNDBUF, &send_buffer,
                       sizeof(send_buffer)) == 0, "limit scatter/gather send buffer");
#endif
    const int64_t server = open_wire(&peers.server, 0);
    const int64_t client = open_wire(&peers.client, 0);
    large_response_t response = {server, body, (int64_t)strlen(expected)};
    worker_t worker;
    start_worker(&worker, send_large_response, &response);
    expect_frame(client, expected, 1);
    join_worker(&worker);
    keel_http_wire_disconnect(server);
    expect_frame(client, "", 1);
    keel_http_wire_destroy(client);
    keel_http_wire_destroy(server);
    close_peers(&peers);
    free(expected);
    free(body);
}

static void test_wire_tail_aliases(void) {
    const char frame[] = "POST /x HTTP/1.1\r\nHost: localhost\r\nContent-Length: 5\r\n\r\nhello";
    const int64_t size = sizeof(frame) - 1;
    const int64_t offset = size - 5;
    const char* tail = keel_http_wire_tail(frame, offset);
    require(tail == frame + offset, "tail aliases the received frame");
    require(strcmp(tail, "hello") == 0, "tail exposes the body bytes");
    require(*keel_http_wire_tail(frame, size) == '\0', "tail at the frame end is empty");
    require(*keel_http_wire_tail(frame, size + 1) == '\0', "tail past the frame end is empty");

    peers_t peers = open_peers();
    const int64_t wire = open_wire(&peers.server, 0);
    require(keel_tcp_send_bytes(peers.client, fixed, sizeof(fixed) - 1) == sizeof(fixed) - 1,
            "write fixed request");
    const char* raw = receive_frame(wire, max_frame, 0);
    require(raw != NULL, "receive request frame");
    const char* separator = strstr(raw, "\r\n\r\n");
    require(separator != NULL, "locate request body");
    const char* body_start = separator + 4;
    const char* body = keel_http_wire_tail(raw, (int64_t)(body_start - raw));
    require(body == body_start, "parsed body aliases the receive buffer");
    require(strcmp(body, "end") == 0, "aliased body is exact");
    free((void*)raw);
    keel_http_wire_destroy(wire);
    close_peers(&peers);
}

static void test_idle_wire_borrows_no_buffer(void) {
    peers_t peers = open_peers();
    const int64_t wire = open_wire(&peers.server, 0);
    require(keel_http_wire_struct_size() < 512, "wire keeps only its small connection state");
    require(keel_http_wire_buffer_capacity(wire) == 0, "idle wire borrows no read buffer");
    require(keel_http_buf_pool_stats().checked_out == 0, "pool starts with no borrowed buffers");

    readiness_t waiter;
    worker_t worker;
    start_readiness_wait(&worker, &waiter, wire);
    require(keel_http_buf_pool_stats().checked_out == 0 && keel_http_wire_buffer_capacity(wire) == 0,
            "readiness wait parks without borrowing a 16 KiB buffer");

    require(keel_tcp_send_bytes(peers.client, fixed, sizeof(fixed) - 1) == sizeof(fixed) - 1,
            "wake blocked readiness wait");
    require(finish_readiness_wait(&worker, &waiter) == 1, "client bytes make the wire readable");
    require(keel_http_wire_buffer_capacity(wire) == 0,
            "readiness check itself does not allocate a read buffer");
    expect_frame(wire, fixed, 0);
    require(keel_http_wire_buffer_capacity(wire) == 0,
            "consumed keep-alive frame returns its buffer immediately");
    require(keel_http_buf_pool_stats().checked_out == 0, "pool has no outstanding buffer after the exchange");

    start_wire_wait(&worker, &waiter, wire, true);
    require(keel_http_buf_pool_stats().checked_out == 0, "direct scan parks without borrowing a read buffer");
    require(keel_tcp_send_bytes(peers.client, fixed, sizeof(fixed) - 1) == sizeof(fixed) - 1,
            "wake blocked direct scan");
    require(finish_readiness_wait(&worker, &waiter) > 0, "direct scan receives the next request");
    expect_frame(wire, fixed, 0);
    require(keel_http_buf_pool_stats().checked_out == 0, "direct scan returns its buffer after consumption");
    keel_http_wire_destroy(wire);
    close_peers(&peers);
}

static void test_oversized_body_grows_and_releases(void) {
    const char head[] = REQUEST_HEAD "Content-Length: 20000\r\n\r\n";
    char* frame = make_body(head, 20000, 'a');
    const int64_t size = (int64_t)strlen(frame);
    peers_t peers = open_peers();
    const int64_t wire = open_wire(&peers.server, 0);
    require(keel_tcp_send_bytes(peers.client, frame, size) == size, "write body larger than the pooled buffer");
    require(keel_http_wire_wait_readable(wire) == 1, "oversized body becomes readable");
    require(keel_http_wire_buffer_capacity(wire) == 0, "wait does not allocate before the read");
    require(frame_equals(receive_frame(wire, max_frame, 0), frame), "oversized body arrives intact");
    require(keel_http_wire_buffer_capacity(wire) == 0,
            "grown buffer is freed after the complete frame is consumed");
    require(keel_http_buf_pool_stats().checked_out == 0, "oversized growth leaves no pooled lease");
    keel_http_wire_destroy(wire);
    close_peers(&peers);
    free(frame);
}

static void expect_timeout(int64_t wire) {
    const uint64_t start = keel_monotonic_now_ns();
    require(!receive_frame(wire, max_frame, 0), "stalled read must fail");
    require(keel_http_wire_error(wire) == KEEL_HTTP_TIMED_OUT, "stalled read must time out");
    const uint64_t elapsed = keel_monotonic_now_ns() - start;
    require(elapsed >= second / 50 && elapsed < second, "read returned at its deadline");
}

static void test_timeout(bool partial_head) {
    peers_t peers = open_peers();
    const int64_t wire = open_wire(&peers.server, 0);
    keel_http_wire_timeouts(wire, timeout_deadline, second);
    if (partial_head) require(keel_tcp_send_str(peers.client, "GET / HTTP/1.1\r\n") > 0, "start header");
    expect_timeout(wire);
    keel_http_wire_destroy(wire);
    close_peers(&peers);
}

static void test_keep_alive_idle_timeout(void) {
    peers_t peers = open_peers();
    const int64_t wire = open_wire(&peers.server, 0);
    require(keel_tcp_send_bytes(peers.client, fixed, sizeof(fixed) - 1) == sizeof(fixed) - 1,
            "start keep-alive exchange");
    expect_frame(wire, fixed, 0);
    keel_http_wire_timeouts(wire, second, idle_deadline);
    expect_timeout(wire);
    keel_http_wire_destroy(wire);
    close_peers(&peers);
}

static void test_request_progress_timeout(const char* prefix) {
    peers_t peers = open_peers();
    const int64_t wire = open_wire(&peers.server, 0);
    keel_http_wire_timeouts(wire, timeout_deadline, timeout_deadline);
    require(keel_tcp_send_str(peers.client, prefix) > 0, "write partial request");
    expect_timeout(wire);
    require(keel_http_wire_buffer_capacity(wire) == 0, "timed-out frame returned its buffer");
    keel_http_wire_destroy(wire);
    close_peers(&peers);
}

typedef struct {
    int64_t fd;
    int size;
    int rounds;
    long delay_us;
} body_trickle_t;

static void send_body_trickle(void* arg) {
    body_trickle_t* trickle = arg;
    char bytes[1024];
    memset(bytes, 0, sizeof(bytes));
    for (int i = 0; i < trickle->rounds; ++i) {
        if (i > 0 || trickle->size <= 1) sleep_us(trickle->delay_us);
        if (keel_tcp_send_bytes(trickle->fd, bytes, trickle->size) != trickle->size) return;
    }
#ifdef _WIN32
    shutdown((SOCKET)trickle->fd, SD_SEND);
#else
    shutdown((int)trickle->fd, SHUT_WR);
#endif
}

/* Consume the header and every body fragment separately, like HttpBodyReader.
 * Idle timeout is deliberately longer than both progress deadlines. The sender
 * is bounded, so bypassing either guard fails rather than hanging the suite. */
static void test_streaming_body_progress(bool chunk_line, bool fast, bool exchange_timeout) {
    peers_t peers = open_peers();
    const int64_t wire = open_wire(&peers.server, 0);
    const char* head = chunk_line ? REQUEST_HEAD "Transfer-Encoding: chunked\r\n\r\n" :
                                   REQUEST_HEAD "Content-Length: 1000000\r\n\r\n";
    const int64_t head_size = (int64_t)strlen(head);
    keel_http_wire_timeouts(wire, happy_path_deadline, happy_path_deadline);
    require(keel_tcp_send_str(peers.client, head) == head_size, "write streaming header");
    int64_t available = keel_http_wire_scan_begin(wire, 1, max_frame);
    require(available > 0, "begin streaming exchange");
    while (available < head_size) {
        available = keel_http_wire_scan_next(wire, 1, max_frame);
        require(available > 0, "finish streaming header");
    }
    const char* header = keel_http_wire_scan_take(wire, head_size);
    require(header != NULL, "consume streaming header");
    free((void*)header);

    body_trickle_t trickle = {peers.client, fast ? 1024 : 1, exchange_timeout ? 850 : 30,
                                 exchange_timeout ? stream_progress_sleep_us : 20000};
    worker_t worker;
    start_worker(&worker, send_body_trickle, &trickle);
    const uint64_t start = keel_monotonic_now_ns();
    int64_t total = 0;
    int64_t count;
    while ((count = chunk_line ? keel_http_wire_scan_next(wire, 0, max_frame) :
                                keel_http_wire_read_to_close(wire, 1024)) > 0) {
        const char* bytes = keel_http_wire_scan_take(wire, count);
        require(bytes && bytes[0] == '\0', "streaming reads preserve embedded NULs");
        total += count;
        free((void*)bytes);
    }
    const uint64_t elapsed = keel_monotonic_now_ns() - start;
    if (fast) {
        require(count == 0 && total == trickle.size * trickle.rounds,
                "consumed bytes retain their rate credit across reads");
        if (exchange_timeout) {
            require(elapsed >= 500 * 1000000,
                    "progressing body is not cut off by a hardcoded exchange limit");
        }
    } else {
        require(count == KEEL_HTTP_TIMED_OUT && keel_http_wire_error(wire) == KEEL_HTTP_TIMED_OUT,
                "streaming body preserves progress timeout");
        require(elapsed < happy_path_deadline,
                "body fails at the rate deadline rather than the idle timeout");
        require(keel_http_wire_buffer_capacity(wire) == 0, "stream timeout releases its buffer");
    }
    keel_http_wire_destroy(wire);
    join_worker(&worker);
    close_peers(&peers);
}

static int64_t open_shutdown(void) {
    const int64_t stop = keel_http_shutdown_open();
    require(stop > 0, "open shutdown controller");
    return stop;
}

static int64_t accept_peer(int64_t stop, int64_t listener) {
    const int64_t peer = keel_http_shutdown_accept(stop, listener);
    require(peer > 0, "accept before shutdown");
    return peer;
}

static void test_drain_deadline(void) {
    const int64_t stop = open_shutdown();
    const int64_t listener = open_socket(keel_tcp_listen_loopback(0));
    const int64_t client = open_socket(keel_tcp_connect_loopback(keel_tcp_local_port(listener)));
    const int64_t wire = open_managed_wire(accept_peer(stop, listener), 0);
    require(keel_tcp_send_bytes(client, fixed, sizeof(fixed) - 1) == sizeof(fixed) - 1,
            "start in-flight exchange");
    expect_frame(wire, fixed, 0);
    require(keel_http_wire_claim(wire) == 1, "claim in-flight request");
    require(keel_http_shutdown_active(stop) == 1, "count in-flight request");
    keel_http_shutdown_signal(stop, (int64_t)(keel_monotonic_now_ns() + second / 20));
    require(keel_http_shutdown_accept(stop, listener) == 0, "stop admission immediately");
    require(keel_http_shutdown_wait(stop) == KEEL_HTTP_TIMED_OUT, "bound the drain wait");
    require(keel_http_wire_send(wire, "reply", 5) == KEEL_HTTP_IO_FAILED,
            "interrupt outstanding transport at the deadline");
    keel_http_wire_destroy(wire);
    require(keel_http_shutdown_active(stop) == 0, "release aborted claim");
    keel_tcp_close(client);
    keel_tcp_close(listener);
    keel_http_shutdown_close(stop);
}


typedef struct {
    int64_t fd;
    const char* head;
    const char* part1;
    const char* part2;
    size_t repeat_len;
    int fill;
} close_sender_t;

static void send_close_delimited_worker(void* arg) {
    close_sender_t* s = arg;
    if (s->head) {
        const int64_t n = (int64_t)strlen(s->head);
        if (keel_tcp_send_bytes(s->fd, s->head, n) != n) return;
    }
    if (s->part1) {
        sleep_us(readiness_sleep_us);
        const int64_t n = (int64_t)strlen(s->part1);
        if (keel_tcp_send_bytes(s->fd, s->part1, n) != n) return;
    }
    if (s->part2) {
        sleep_us(readiness_sleep_us);
        const int64_t n = (int64_t)strlen(s->part2);
        if (keel_tcp_send_bytes(s->fd, s->part2, n) != n) return;
    }
    if (s->repeat_len > 0) {
        char block[16384];
        memset(block, s->fill, sizeof(block));
        size_t remaining = s->repeat_len;
        while (remaining > 0) {
            const size_t chunk = remaining < sizeof(block) ? remaining : sizeof(block);
            if (keel_tcp_send_bytes(s->fd, block, (int64_t)chunk) != (int64_t)chunk) return;
            remaining -= chunk;
        }
    }
#ifdef _WIN32
    shutdown((SOCKET)s->fd, SD_SEND);
#else
    shutdown((int)s->fd, SHUT_WR);
#endif
}

static int64_t step_scan_next_until_ready(int64_t wire, int32_t flags, int64_t limit, bool* parked) {
    for (;;) {
        int64_t wfd = -1;
        uint32_t wev = 0;
        uint64_t wdl = 0;
        const int64_t r = kova_http_step_scan_next(wire, flags, limit, &wfd, &wev, &wdl);
        if (r != -8 && r != -9) return r;
        if (parked) *parked = true;
        require(wfd >= 0 && wev != 0, "stackless scan_next populates wait descriptor");
        const int32_t ready = keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)wfd, wev, NULL, wdl);
        require(ready == KEEL_IO_OK, "reactor wait for stackless scan_next");
    }
}

static void test_close_delimited_responses(void) {
    /* 1. Normal close-delimited response. */
    {
        const char expected[] = "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nConnection: close\r\n\r\nhello close";
        peers_t peers = open_peers();
        const int64_t wire = open_wire(&peers.server, 0);
        require(keel_tcp_send_bytes(peers.client, expected, (int64_t)(sizeof(expected) - 1)) ==
                (int64_t)(sizeof(expected) - 1), "send close-delimited response");
        keel_tcp_close(peers.client);
        peers.client = -1;
        expect_frame(wire, expected, 1);
        require(keel_http_wire_buffer_capacity(wire) == 0 && keel_http_buf_pool_stats().checked_out == 0,
                "close-delimited response releases buffer after take");
        keel_http_wire_destroy(wire);
        close_peers(&peers);
    }

    /* 2. Segmented close-delimited response across multiple reads. */
    {
        const char head[] = "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n";
        const char expected[] = "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\npart-one-part-two";
        peers_t peers = open_peers();
        const int64_t wire = open_wire(&peers.server, 0);
        close_sender_t sender = { peers.client, head, "part-one-", "part-two", 0, 0 };
        worker_t worker;
        start_worker(&worker, send_close_delimited_worker, &sender);
        expect_frame(wire, expected, 1);
        join_worker(&worker);
        require(keel_http_wire_buffer_capacity(wire) == 0, "segmented close-delimited response releases buffer");
        keel_http_wire_destroy(wire);
        close_peers(&peers);
    }

    /* 3. Zero-length close-delimited response, explicit Content-Length: 0, no-length request,
     * and HEAD/1xx/204/205/304 invariants without waiting for EOF. */
    {
        const char empty_close[] = "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n";
        peers_t peers = open_peers();
        const int64_t wire = open_wire(&peers.server, 0);
        require(keel_tcp_send_bytes(peers.client, empty_close, (int64_t)(sizeof(empty_close) - 1)) ==
                (int64_t)(sizeof(empty_close) - 1), "send zero-length close-delimited response");
        keel_tcp_close(peers.client);
        peers.client = -1;
        expect_frame(wire, empty_close, 1);
        keel_http_wire_destroy(wire);
        close_peers(&peers);
    }
    {
        const char cl0[] = "HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n";
        const char next[] = "HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok";
        const char head_close[] = "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n";
        const char info100[] = "HTTP/1.1 100 Continue\r\n\r\n";
        const char r204[] = "HTTP/1.1 204 No Content\r\n\r\n";
        const char r205[] = "HTTP/1.1 205 Reset Content\r\n\r\n";
        const char r304[] = "HTTP/1.1 304 Not Modified\r\n\r\n";
        peers_t peers = open_peers();
        const int64_t wire = open_wire(&peers.server, 0);
        require(keel_tcp_send_str(peers.client, cl0) == (int64_t)(sizeof(cl0) - 1), "send CL:0 response");
        require(keel_tcp_send_str(peers.client, next) == (int64_t)(sizeof(next) - 1), "send follow-up response");
        require(keel_tcp_send_str(peers.client, head_close) == (int64_t)(sizeof(head_close) - 1), "send HEAD response");
        require(keel_tcp_send_str(peers.client, info100) == (int64_t)(sizeof(info100) - 1), "send 100 response");
        require(keel_tcp_send_str(peers.client, r204) == (int64_t)(sizeof(r204) - 1), "send 204 response");
        require(keel_tcp_send_str(peers.client, r205) == (int64_t)(sizeof(r205) - 1), "send 205 response");
        require(keel_tcp_send_str(peers.client, r304) == (int64_t)(sizeof(r304) - 1), "send 304 response");
        expect_frame(wire, cl0, 1);
        expect_frame(wire, next, 1);
        expect_frame(wire, head_close, 2);
        expect_frame(wire, info100, 1);
        expect_frame(wire, r204, 1);
        expect_frame(wire, r205, 1);
        expect_frame(wire, r304, 1);
        keel_http_wire_destroy(wire);
        close_peers(&peers);
    }
    {
        const char req[] = "GET / HTTP/1.1\r\nHost: localhost\r\n\r\n";
        peers_t peers = open_peers();
        const int64_t wire = open_wire(&peers.server, 0);
        require(keel_tcp_send_str(peers.client, req) == (int64_t)(sizeof(req) - 1), "send no-length request");
        expect_frame(wire, req, 0);
        keel_http_wire_destroy(wire);
        close_peers(&peers);
    }

    /* 4. Exact caller frame limit and caller frame limit + 1 byte over. */
    {
        const char exact[] = "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\nexact-body";
        const int64_t exact_len = (int64_t)(sizeof(exact) - 1);
        peers_t peers = open_peers();
        const int64_t wire = open_wire(&peers.server, 0);
        require(keel_tcp_send_bytes(peers.client, exact, exact_len) == exact_len, "send exact-limit response");
        keel_tcp_close(peers.client);
        peers.client = -1;
        require(frame_equals(receive_frame(wire, exact_len, 1), exact), "accept close-delimited response at exact caller limit");
        require(keel_http_wire_buffer_capacity(wire) == 0, "exact-limit response releases buffer");
        keel_http_wire_destroy(wire);
        close_peers(&peers);
    }
    {
        const char over[] = "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\nexact-body!";
        const int64_t over_len = (int64_t)(sizeof(over) - 1);
        peers_t peers = open_peers();
        const int64_t wire = open_wire(&peers.server, 0);
        require(keel_tcp_send_bytes(peers.client, over, over_len) == over_len, "send over-limit response");
        keel_tcp_close(peers.client);
        peers.client = -1;
        require(!receive_frame(wire, over_len - 1, 1), "reject close-delimited response 1 byte over caller limit");
        require(keel_http_wire_error(wire) == KEEL_HTTP_TOO_LARGE, "caller limit overflow reports TOO_LARGE");
        require(keel_http_wire_buffer_capacity(wire) == 0, "over-limit close-delimited response releases buffer");
        keel_http_wire_destroy(wire);
        close_peers(&peers);
    }

    /* 5. Check the default 8 MiB body limit independently of the caller limit. */
    const size_t body_cap = 8 * 1024 * 1024;
    const int64_t frame_cap = (int64_t)body_cap + 32768;
    {
        const char head[] = "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n";
        const size_t head_len = sizeof(head) - 1;
        peers_t peers = open_peers();
        const int64_t wire = open_wire(&peers.server, 0);
        close_sender_t sender = { peers.client, head, NULL, NULL, body_cap, 'm' };
        worker_t worker;
        start_worker(&worker, send_close_delimited_worker, &sender);
        const int64_t count = keel_test_http_frame_length(wire, frame_cap, 1);
        require(count == (int64_t)(head_len + body_cap), "accept close-delimited body at exact max_body_bytes()");
        const char* raw = keel_http_wire_scan_take(wire, count);
        require(raw != NULL && memcmp(raw, head, head_len) == 0 && raw[head_len] == 'm' &&
                raw[head_len + body_cap - 1] == 'm', "take exact max_body_bytes() close-delimited frame");
        free((void*)raw);
        join_worker(&worker);
        require(keel_http_wire_buffer_capacity(wire) == 0, "exact max_body_bytes() releases buffer");
        keel_http_wire_destroy(wire);
        close_peers(&peers);
    }
    {
        const char head[] = "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n";
        const size_t body_over = body_cap + 1;
        peers_t peers = open_peers();
        const int64_t wire = open_wire(&peers.server, 0);
        close_sender_t sender = { peers.client, head, NULL, NULL, body_over, 'm' };
        worker_t worker;
        start_worker(&worker, send_close_delimited_worker, &sender);
        require(!receive_frame(wire, frame_cap, 1), "reject close-delimited body 1 byte over max_body_bytes()");
        require(keel_http_wire_error(wire) == KEEL_HTTP_TOO_LARGE, "max_body_bytes() overflow reports TOO_LARGE");
        require(keel_http_wire_buffer_capacity(wire) == 0, "max_body_bytes() overflow releases buffer");
        keel_http_wire_destroy(wire);
        join_worker(&worker);
        close_peers(&peers);
    }

    /* 6. Premature EOF on fixed-length and chunked responses still fails with INCOMPLETE. */
    {
        const char trunc_fixed[] = "HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nabc";
        peers_t peers = open_peers();
        const int64_t wire = open_wire(&peers.server, 0);
        require(keel_tcp_send_str(peers.client, trunc_fixed) == (int64_t)(sizeof(trunc_fixed) - 1),
                "send truncated fixed response");
        keel_tcp_close(peers.client);
        peers.client = -1;
        require(!receive_frame(wire, max_frame, 1), "reject truncated fixed response");
        require(keel_http_wire_error(wire) == KEEL_HTTP_INCOMPLETE, "truncated fixed response reports INCOMPLETE");
        keel_http_wire_destroy(wire);
        close_peers(&peers);
    }
    {
        const char trunc_chunk[] = "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nabc";
        peers_t peers = open_peers();
        const int64_t wire = open_wire(&peers.server, 0);
        require(keel_tcp_send_str(peers.client, trunc_chunk) == (int64_t)(sizeof(trunc_chunk) - 1),
                "send truncated chunked response");
        keel_tcp_close(peers.client);
        peers.client = -1;
        require(!receive_frame(wire, max_frame, 1), "reject truncated chunked response");
        require(keel_http_wire_error(wire) == KEEL_HTTP_INCOMPLETE, "truncated chunked response reports INCOMPLETE");
        keel_http_wire_destroy(wire);
        close_peers(&peers);
    }

    /* 7. Abortive TCP RST on close-delimited response fails with IO_FAILED, not clean EOF. */
    {
        const char partial[] = "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\npartial";
        peers_t peers = open_peers();
        const int64_t wire = open_wire(&peers.server, 0);
        require(keel_tcp_send_str(peers.client, partial) == (int64_t)(sizeof(partial) - 1),
                "send partial close-delimited response before RST");
        require(keel_http_wire_scan_begin(wire, 0, max_frame) == (int64_t)(sizeof(partial) - 1),
                "buffer partial close-delimited response before RST");
        struct linger rst = { 1, 0 };
#ifdef _WIN32
        require(setsockopt((SOCKET)peers.client, SOL_SOCKET, SO_LINGER, (const char*)&rst, sizeof(rst)) == 0,
                "configure SO_LINGER RST");
#else
        require(setsockopt((int)peers.client, SOL_SOCKET, SO_LINGER, &rst, sizeof(rst)) == 0,
                "configure SO_LINGER RST");
#endif
        keel_tcp_close(peers.client);
        peers.client = -1;
        require(!receive_frame(wire, max_frame, 1), "reject close-delimited response terminated by TCP RST");
        require(keel_http_wire_error(wire) == KEEL_HTTP_IO_FAILED, "TCP RST reports IO_FAILED");
        require(keel_http_wire_buffer_capacity(wire) == 0, "TCP RST releases buffer");
        keel_http_wire_destroy(wire);
        close_peers(&peers);
    }
}

static void test_stackless_close_delimited_scan_next(void) {
    /* Verify stackless kova_http_step_scan_next close-delimited mode (flag 2):
     * pending park, incremental segment accumulation, exact-limit clean EOF preserving buffer,
     * over-limit TOO_LARGE, and standard mode (flag 0) still returning INCOMPLETE on EOF. */
    {
        const char seg1[] = "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\nseg1";
        const char seg2[] = "-seg2";
        const char expected[] = "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\nseg1-seg2";
        const int64_t total = (int64_t)(sizeof(expected) - 1);
        peers_t peers = open_peers();
        const int64_t wire = open_wire(&peers.server, 0);
        require(keel_tcp_send_str(peers.client, seg1) == (int64_t)(sizeof(seg1) - 1), "send first stackless segment");
        require(keel_http_wire_scan_begin(wire, 0, max_frame) == (int64_t)(sizeof(seg1) - 1),
                "begin stackless close-delimited scan");

        int64_t wfd = -1;
        uint32_t wev = 0;
        uint64_t wdl = 0;
        require(kova_http_step_scan_next(wire, 2, total, &wfd, &wev, &wdl) == -8,
                "stackless close-delimited scan_next returns READ_PENDING before next segment");
        require(wfd >= 0 && wev != 0, "stackless pending returns wait fd and events");

        require(keel_tcp_send_str(peers.client, seg2) == (int64_t)(sizeof(seg2) - 1), "send second stackless segment");
        require(step_scan_next_until_ready(wire, 2, total, NULL) == total,
                "stackless close-delimited scan_next accumulates second segment to exact limit");

        keel_tcp_close(peers.client);
        peers.client = -1;
        require(step_scan_next_until_ready(wire, 2, total, NULL) == 0,
                "stackless close-delimited scan_next returns 0 on clean EOF at exact limit");
        require(keel_http_wire_error(wire) == 0, "stackless clean EOF sets no wire error");

        const char* raw = keel_http_wire_scan_take(wire, total);
        require(frame_equals(raw, expected), "stackless clean EOF preserves accumulated buffer for scan_take");
        require(keel_http_wire_buffer_capacity(wire) == 0 && keel_http_buf_pool_stats().checked_out == 0,
                "stackless scan_take releases buffer");
        keel_http_wire_destroy(wire);
        close_peers(&peers);
    }
    {
        const char body[] = "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\nab";
        const int64_t len = (int64_t)(sizeof(body) - 1);
        peers_t peers = open_peers();
        const int64_t wire = open_wire(&peers.server, 0);
        require(keel_tcp_send_bytes(peers.client, body, len - 1) == len - 1, "send up to exact limit");
        require(keel_http_wire_scan_begin(wire, 0, max_frame) == len - 1, "begin stackless over-limit test");
        require(keel_tcp_send_bytes(peers.client, body + len - 1, 1) == 1, "send 1 byte past limit");
        require(step_scan_next_until_ready(wire, 2, len - 1, NULL) == KEEL_HTTP_TOO_LARGE,
                "stackless close-delimited scan_next rejects 1 byte past limit");
        require(keel_http_wire_error(wire) == KEEL_HTTP_TOO_LARGE && keel_http_wire_buffer_capacity(wire) == 0,
                "stackless over-limit records TOO_LARGE and clears buffer");
        keel_http_wire_destroy(wire);
        close_peers(&peers);
    }
    {
        const char fixed_part[] = "HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nab";
        peers_t peers = open_peers();
        const int64_t wire = open_wire(&peers.server, 0);
        require(keel_tcp_send_str(peers.client, fixed_part) == (int64_t)(sizeof(fixed_part) - 1),
                "send truncated fixed body for stackless test");
        require(keel_http_wire_scan_begin(wire, 0, max_frame) == (int64_t)(sizeof(fixed_part) - 1),
                "begin stackless fixed test");
        keel_tcp_close(peers.client);
        peers.client = -1;
        require(step_scan_next_until_ready(wire, 0, max_frame, NULL) == KEEL_HTTP_INCOMPLETE,
                "stackless standard scan_next still reports INCOMPLETE on EOF");
        require(keel_http_wire_error(wire) == KEEL_HTTP_INCOMPLETE && keel_http_wire_buffer_capacity(wire) == 0,
                "stackless INCOMPLETE clears buffer");
        keel_http_wire_destroy(wire);
        close_peers(&peers);
    }
}

static void test_managed_wait_readable_shutdown(void) {
    const int64_t stop = open_shutdown();
    const int64_t listener = open_socket(keel_tcp_listen_loopback(0));
    const int64_t client = open_socket(keel_tcp_connect_loopback(keel_tcp_local_port(listener)));
    const int64_t wire = open_managed_wire(accept_peer(stop, listener), 0);
    require(keel_http_wire_buffer_capacity(wire) == 0, "managed idle wire holds no buffer");
    readiness_t waiter;
    worker_t worker;
    start_readiness_wait(&worker, &waiter, wire);
    keel_http_shutdown_signal(stop, 0);
    require(finish_readiness_wait(&worker, &waiter) == 0, "shutdown wakes a parked managed readiness wait as clean close");
    keel_http_wire_destroy(wire);
    require(keel_http_shutdown_wait(stop) == 0, "closed idle peer drains without a buffer");
    keel_tcp_close(client);
    keel_tcp_close(listener);
    keel_http_shutdown_close(stop);
}

enum { PATH_CAPACITY = 4096 };
static char scratch_dir[PATH_CAPACITY - sizeof("/openssl.log") + 1];

typedef struct {
    char ca[PATH_CAPACITY];
    char other[PATH_CAPACITY];
    char cert[PATH_CAPACITY];
    char key[PATH_CAPACITY];
} certs_t;

static void scratch_path(char* path, size_t capacity, const char* name) {
    const int length = snprintf(path, capacity, "%s/%s", scratch_dir, name);
    require(length >= 0 && (size_t)length < capacity, "format TLS scratch path");
}

static void cleanup_scratch(void) {
    const char* files[] = {
        "ca.pem", "ca.key", "other.pem", "other.key", "server.pem", "server.key",
        "server.csr", "server.ext", "multi.ext", "multi.key", "multi.csr",
        "multi.pem", "openssl.log"
    };
    char path[PATH_CAPACITY];
    for (size_t i = 0; i < sizeof(files) / sizeof(files[0]); ++i) {
        scratch_path(path, sizeof(path), files[i]);
        remove(path);
    }
    scratch_path(path, sizeof(path), "empty");
#ifdef _WIN32
    RemoveDirectoryA(path);
    RemoveDirectoryA(scratch_dir);
#else
    rmdir(path);
    rmdir(scratch_dir);
#endif
}

static void create_scratch(void) {
#ifdef _WIN32
    char base[PATH_CAPACITY];
    const DWORD base_size = GetTempPathA(sizeof(base), base);
    require(base_size > 0 && base_size < sizeof(base), "locate TLS scratch parent");
    const unsigned long pid = GetCurrentProcessId();
    const unsigned long tick = GetTickCount();
    bool created = false;
    for (int attempt = 0; attempt < 8; ++attempt) {
        const int length = snprintf(scratch_dir, sizeof(scratch_dir), "%skeel-http-tls-%lu-%lu-%d",
                                    base, pid, tick, attempt);
        require(length >= 0 && (size_t)length < sizeof(scratch_dir), "format TLS scratch directory");
        if (CreateDirectoryA(scratch_dir, NULL)) {
            created = true;
            break;
        }
        require(GetLastError() == ERROR_ALREADY_EXISTS, "create TLS scratch directory");
    }
    require(created, "create TLS scratch directory");
#else
    const char* base = getenv("TMPDIR");
    if (!base || !*base) base = "/tmp";
    const int length = snprintf(scratch_dir, sizeof(scratch_dir), "%s/keel-http-tls-XXXXXX", base);
    require(length >= 0 && (size_t)length < sizeof(scratch_dir), "format TLS scratch directory");
    require(mkdtemp(scratch_dir) != NULL, "create TLS scratch directory");
#endif
    require(atexit(cleanup_scratch) == 0, "register TLS scratch cleanup");
}

static char* append_openssl_path(char* end, size_t remaining, const char* option, const char* path) {
    const int prefix = snprintf(end, remaining, " %s ", option);
    require(prefix >= 0 && (size_t)prefix < remaining, "format OpenSSL path argument");
    require(remaining - (size_t)prefix >= 4 * strlen(path) + 3, "quote OpenSSL path argument");
    end += prefix;
#ifdef _WIN32
    const char quote = '"';
#else
    const char quote = '\'';
#endif
    *end++ = quote;
    for (const char* byte = path; *byte; ++byte) {
#ifndef _WIN32
        if (*byte == '\'') {
            memcpy(end, "'\\''", 4);
            end += 4;
            continue;
        }
#endif
        *end++ = *byte;
    }
    *end++ = quote;
    *end = '\0';
    return end;
}

typedef struct {
    const char* option;
    const char* name;
} openssl_file_t;

static void run_openssl(const char* cli, const char* args, const openssl_file_t* files) {
    /* Signing uses five file arguments, plus the log redirection. */
    char command[6 * (4 * PATH_CAPACITY + 2) + 512];
    const int prefix = snprintf(command, sizeof(command), "%s %s", cli, args);
    require(prefix >= 0 && (size_t)prefix < sizeof(command), "format OpenSSL command");
    char* end = command + prefix;
    const char* limit = command + sizeof(command);

    char path[PATH_CAPACITY];
    for (; files->name; ++files) {
        scratch_path(path, sizeof(path), files->name);
        end = append_openssl_path(end, (size_t)(limit - end), files->option, path);
    }
    scratch_path(path, sizeof(path), "openssl.log");
    end = append_openssl_path(end, (size_t)(limit - end), ">>", path);
    require((size_t)(limit - end) >= sizeof(" 2>&1"), "format OpenSSL log redirection");
    memcpy(end, " 2>&1", sizeof(" 2>&1"));
    if (system(command) == 0) return;

    FILE* log = fopen(path, "r");
    if (log) {
        char line[512];
        while (fgets(line, sizeof(line), log)) fputs(line, stderr);
        fclose(log);
    }
    require(false, "generate ephemeral HTTP TLS credentials");
}

static void issue_certs(certs_t* certs) {
    const char* cli = "openssl";
#ifdef __APPLE__
    const char* candidates[] = {
        "/opt/homebrew/opt/openssl@3/bin/openssl",
        "/usr/local/opt/openssl@3/bin/openssl"
    };
    for (size_t i = 0; i < sizeof(candidates) / sizeof(candidates[0]); ++i) {
        if (access(candidates[i], F_OK) == 0) {
            cli = candidates[i];
            break;
        }
    }
#endif
    char path[PATH_CAPACITY];
    scratch_path(path, sizeof(path), "server.ext");
    FILE* ext = fopen(path, "w");
    require(ext != NULL, "open test server extensions");
    const int wrote = fputs("basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
                           "extendedKeyUsage=serverAuth\nsubjectAltName=DNS:localhost\n", ext);
    const int closed = fclose(ext);
    require(wrote != EOF && closed == 0, "write test server extensions");

    run_openssl(cli, "req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=KeelHTTP "
                     "-addext basicConstraints=critical,CA:TRUE",
                (const openssl_file_t[]){{"-keyout", "ca.key"}, {"-out", "ca.pem"}, {0}});
    run_openssl(cli, "req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=KeelOther "
                     "-addext basicConstraints=critical,CA:TRUE",
                (const openssl_file_t[]){{"-keyout", "other.key"}, {"-out", "other.pem"}, {0}});
    run_openssl(cli, "req -new -newkey rsa:2048 -nodes -subj /CN=localhost",
                (const openssl_file_t[]){{"-keyout", "server.key"}, {"-out", "server.csr"}, {0}});
    run_openssl(cli, "x509 -req -set_serial 1 -days 1",
                (const openssl_file_t[]){{"-in", "server.csr"}, {"-CA", "ca.pem"},
                                         {"-CAkey", "ca.key"}, {"-extfile", "server.ext"},
                                         {"-out", "server.pem"}, {0}});
    scratch_path(certs->ca, sizeof(certs->ca), "ca.pem");
    scratch_path(certs->other, sizeof(certs->other), "other.pem");
    scratch_path(certs->cert, sizeof(certs->cert), "server.pem");
    scratch_path(certs->key, sizeof(certs->key), "server.key");
}

#define HEAD_REPLY "HTTP/1.1 200 OK\r\nContent-Length: 99\r\n\r\n"
#define NO_CONTENT_REPLY "HTTP/1.1 204 No Content\r\n\r\n"
#define CACHED_REPLY "HTTP/1.1 304 Not Modified\r\nTransfer-Encoding: chunked\r\n\r\n"
#define CHUNKED_REPLY "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nok\r\n0\r\n\r\n"

typedef struct {
    int64_t* fd;
    const certs_t* certs;
    uint64_t deadline;
    bool trusted;
} https_server_t;

static void serve_https(void* arg) {
    const https_server_t* server = arg;
    const int64_t tls = keel_tls_accept_fd(*server->fd, server->certs->cert, server->certs->key, server->deadline);
    if (!server->trusted) {
        require(tls == KEEL_TLS_HANDSHAKE_FAILED, "peer rejected certificate");
        return;
    }
    require(tls > 0, "TLS server handshake");
    const int64_t wire = open_wire(server->fd, tls);
    expect_frame(wire, chunked, 0);
    expect_frame(wire, fixed, 0);
    send_frame(wire, HEAD_REPLY NO_CONTENT_REPLY CACHED_REPLY CHUNKED_REPLY);
    keel_http_wire_timeouts(wire, second, second / 20);
    expect_timeout(wire);
    keel_http_wire_destroy(wire);
}

static void test_https(const certs_t* certs, const char* host, const char* ca, bool trusted) {
    peers_t peers = open_peers();
    const uint64_t deadline = keel_monotonic_now_ns() + happy_path_deadline;
    https_server_t server = {&peers.server, certs, deadline, trusted};
    worker_t worker;
    start_worker(&worker, serve_https, &server);

    const int64_t tls = keel_tls_connect_fd(peers.client, host, ca, deadline);
    if (trusted) {
        require(tls > 0, "verified TLS client handshake");
        const int64_t fd = peers.client;
        const int64_t wire = open_wire(&peers.client, tls);
        send_frame(wire, request_pipeline);
        expect_frame(wire, HEAD_REPLY, 2);
        expect_frame(wire, NO_CONTENT_REPLY, 1);
        expect_frame(wire, CACHED_REPLY, 1);
        expect_frame(wire, CHUNKED_REPLY, 1);
        expect_frame(wire, "", 1);
        require(keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)fd, KEEL_REACTOR_READ, NULL,
                                     keel_monotonic_now_ns() + second / 100) == KEEL_IO_WOULD_BLOCK,
                "HTTP TLS close keeps TCP open for the peer close_notify");
        keel_http_wire_destroy(wire);
        join_worker(&worker);
    } else {
        require(tls == KEEL_TLS_VERIFICATION_FAILED, "verify client trust and hostname");
        join_worker(&worker);
    }
    close_peers(&peers);
}

typedef struct {
#ifdef _WIN32
    HANDLE event;
#else
    pthread_mutex_t mutex;
    pthread_cond_t cond;
    bool signaled;
#endif
} tls_send_gate_t;

static void tls_send_gate_init(tls_send_gate_t* gate) {
#ifdef _WIN32
    gate->event = CreateEventA(NULL, TRUE, FALSE, NULL);
    require(gate->event != NULL, "create TLS send test gate");
#else
    gate->signaled = false;
    require(pthread_mutex_init(&gate->mutex, NULL) == 0, "init TLS send test mutex");
    require(pthread_cond_init(&gate->cond, NULL) == 0, "init TLS send test cond");
#endif
}

static void tls_send_gate_signal(tls_send_gate_t* gate) {
#ifdef _WIN32
    require(SetEvent(gate->event) != 0, "signal TLS send test gate");
#else
    pthread_mutex_lock(&gate->mutex);
    gate->signaled = true;
    pthread_cond_signal(&gate->cond);
    pthread_mutex_unlock(&gate->mutex);
#endif
}

static void tls_send_gate_wait(tls_send_gate_t* gate) {
#ifdef _WIN32
    require(WaitForSingleObject(gate->event, INFINITE) == WAIT_OBJECT_0, "wait TLS send test gate");
#else
    pthread_mutex_lock(&gate->mutex);
    while (!gate->signaled) {
        require(pthread_cond_wait(&gate->cond, &gate->mutex) == 0, "wait TLS send test cond");
    }
    pthread_mutex_unlock(&gate->mutex);
#endif
}

static void tls_send_gate_destroy(tls_send_gate_t* gate) {
#ifdef _WIN32
    CloseHandle(gate->event);
#else
    pthread_cond_destroy(&gate->cond);
    pthread_mutex_destroy(&gate->mutex);
#endif
}

static void set_socket_buffer(int64_t fd, int option, int size) {
#ifdef _WIN32
    require(setsockopt((SOCKET)fd, SOL_SOCKET, option, (const char*)&size, sizeof(size)) == 0,
            "configure TLS test socket buffer");
#else
    require(setsockopt((int)fd, SOL_SOCKET, option, &size, sizeof(size)) == 0,
            "configure TLS test socket buffer");
#endif
}

typedef struct {
    int64_t* fd;
    const certs_t* certs;
    uint64_t deadline;
    size_t expected_total;
    size_t read_chunk;
    long initial_delay_us;
    long step_delay_us;
    size_t sleep_every_reads;
    bool stall_only;
    const char* expected_head;
    size_t expected_head_len;
    char expected_fill;
    tls_send_gate_t* release_gate;
    volatile int server_error_status;
    volatile size_t server_bytes_read;
    volatile size_t server_read_calls;
    volatile uint64_t server_last_read_ns;
    volatile uint64_t server_first_read_ns;
} https_send_server_t;

static void serve_https_send_test(void* arg) {
    https_send_server_t* server = arg;
    const int64_t tls = keel_tls_accept_fd(*server->fd, server->certs->cert, server->certs->key, server->deadline);
    if (tls <= 0) server->server_error_status = 1;
    require(tls > 0, "TLS send test server handshake");
    *server->fd = -1;

    if (server->stall_only) {
        tls_send_gate_wait(server->release_gate);
        (void)keel_tls_close(tls, 1);
        return;
    }

    if (server->release_gate) {
        tls_send_gate_wait(server->release_gate);
    }

    if (server->initial_delay_us > 0) {
        sleep_us(server->initial_delay_us);
    }

    char* chunk = malloc(server->read_chunk);
    if (!chunk) server->server_error_status = 2;
    require(chunk != NULL, "allocate TLS send test receive buffer");
    size_t received = 0;
    size_t reads_since_sleep = 0;
    while (received < server->expected_total) {
        size_t want = server->expected_total - received;
        if (want > server->read_chunk) want = server->read_chunk;
        const uint64_t read_deadline = keel_monotonic_now_ns() + happy_path_deadline;
        const int64_t count = keel_tls_read(tls, chunk, (int64_t)want, read_deadline);
        server->server_read_calls++;
        const uint64_t read_ns = keel_monotonic_now_ns();
        if (!server->server_first_read_ns) server->server_first_read_ns = read_ns;
        server->server_last_read_ns = read_ns;
        if (count <= 0) server->server_error_status = 3;
        require(count > 0, "read TLS partial-write payload");
        for (int64_t i = 0; i < count; ++i) {
            const size_t pos = received + (size_t)i;
            const char expected = pos < server->expected_head_len
                                      ? server->expected_head[pos]
                                      : server->expected_fill;
            if (chunk[i] != expected) server->server_error_status = 4;
            require(chunk[i] == expected, "TLS partial-write payload byte matches");
        }
        received += (size_t)count;
        server->server_bytes_read = received;
        reads_since_sleep++;
        if (received < server->expected_total && server->step_delay_us > 0 &&
            (server->sleep_every_reads == 0 ||
             reads_since_sleep >= server->sleep_every_reads)) {
            sleep_us(server->step_delay_us);
            reads_since_sleep = 0;
        }
    }
    free(chunk);
    (void)keel_tls_close(tls, keel_monotonic_now_ns() + happy_path_deadline);
}

static void require_https_send(bool condition, const char* message, bool use_step,
                               int64_t sent, int64_t expected_total, uint64_t elapsed_ns,
                               const https_send_server_t* server, int64_t raw_client_fd,
                               uint64_t start_ns) {
    if (condition) return;
    fprintf(stderr,
            "FAIL: %s (use_step=%s sent=%lld expected_total=%lld elapsed_ns=%llu "
            "server_error_status=%d server_bytes_read=%zu server_read_calls=%zu "
            "first_read_offset_ms=%.3f last_read_offset_ms=%.3f now_offset_ms=%.3f)\n",
            message, use_step ? "true" : "false", (long long)sent,
            (long long)expected_total, (unsigned long long)elapsed_ns,
            server->server_error_status, server->server_bytes_read, server->server_read_calls,
            server->server_first_read_ns
                ? (double)(server->server_first_read_ns - start_ns) / 1000000.0
                : -1.0,
            server->server_last_read_ns
                ? (double)(server->server_last_read_ns - start_ns) / 1000000.0
                : -1.0,
            (double)(keel_monotonic_now_ns() - start_ns) / 1000000.0);
#ifndef _WIN32
    int sndbuf = 0;
    int rcvbuf = 0;
    int sndlowat = 0;
    int so_error = 0;
    socklen_t option_len = sizeof(int);
    const int sndbuf_status = getsockopt((int)raw_client_fd, SOL_SOCKET, SO_SNDBUF,
                                         &sndbuf, &option_len);
    option_len = sizeof(int);
    const int rcvbuf_status = getsockopt((int)raw_client_fd, SOL_SOCKET, SO_RCVBUF,
                                         &rcvbuf, &option_len);
    option_len = sizeof(int);
    const int sndlowat_status = getsockopt((int)raw_client_fd, SOL_SOCKET, SO_SNDLOWAT,
                                           &sndlowat, &option_len);
    option_len = sizeof(int);
    const int so_error_status = getsockopt((int)raw_client_fd, SOL_SOCKET, SO_ERROR,
                                           &so_error, &option_len);
    struct pollfd pfd = {.fd = (int)raw_client_fd, .events = POLLIN | POLLOUT, .revents = 0};
    const int poll_status = poll(&pfd, 1, 0);
    int fionread = -1;
    int fionread_status = -1;
#ifdef FIONREAD
    fionread_status = ioctl((int)raw_client_fd, FIONREAD, &fionread);
#endif
    fprintf(stderr,
            "TLS failure socket (fd=%lld sndbuf=%d/%d rcvbuf=%d/%d sndlowat=%d/%d "
            "so_error=%d/%d poll=%d revents=0x%x fionread=%d/%d)\n",
            (long long)raw_client_fd, sndbuf, sndbuf_status, rcvbuf, rcvbuf_status,
            sndlowat, sndlowat_status, so_error, so_error_status, poll_status,
            pfd.revents, fionread, fionread_status);
#endif
    exit(EXIT_FAILURE);
}

static void test_https_send_partial_write_refresh(const certs_t* certs, bool use_step) {
    const char head[] = "HTTP/1.1 200 OK\r\nContent-Length: 4194304\r\n\r\n";
    const size_t head_len = sizeof(head) - 1;
    const size_t body_size = 4 * 1024 * 1024;
    // Leave scheduling slack around Darwin's small-buffer TLS backpressure
    // while keeping the paced transfer longer than twice the idle window.
    const int64_t expected_total = (int64_t)(head_len + body_size);
    const uint64_t idle_ns = 500 * 1000000ULL;
    char* body = malloc(body_size);
    require(body != NULL, "allocate TLS partial-write body");
    memset(body, 't', body_size);

    peers_t peers = open_peers();
    // Linux doubles SO_SNDBUF, while Darwin keeps the requested size. Use the
    // same effective lower bound on both platforms for TLS record framing.
    set_socket_buffer(peers.client, SO_SNDBUF, 32768);
    set_socket_buffer(peers.server, SO_RCVBUF, 16384);
    const uint64_t deadline = keel_monotonic_now_ns() + happy_path_deadline;
    https_send_server_t server = {
        .fd = &peers.server,
        .certs = certs,
        .deadline = deadline,
        .expected_total = (size_t)expected_total,
        // Keep each receive request within one TLS application record. OpenSSL
        // can otherwise wait for the next record after returning a partial
        // record, which couples the reader to the writer's backpressure.
        .read_chunk = 8192,
        .initial_delay_us = 0,
        .step_delay_us = 35000,
        .sleep_every_reads = 16,
        .stall_only = false,
        .expected_head = head,
        .expected_head_len = head_len,
        .expected_fill = 't',
        .release_gate = NULL,
        .server_error_status = 0,
        .server_bytes_read = 0,
        .server_read_calls = 0,
        .server_last_read_ns = 0,
        .server_first_read_ns = 0,
    };
    worker_t worker;
    start_worker(&worker, serve_https_send_test, &server);

    const int64_t tls = keel_tls_connect_fd(peers.client, "localhost", certs->ca, deadline);
    require(tls > 0, "verified TLS client handshake for partial-write refresh test");
    const int64_t raw_client_fd = peers.client;
    const int64_t wire = open_wire(&peers.client, tls);
    keel_http_wire_timeouts(wire, second, idle_ns);

    const uint64_t start_ns = keel_monotonic_now_ns();
    int64_t sent = 0;
    if (use_step) {
        int64_t step_sent = 0;
        int64_t prev_sent = 0;
        int64_t out_fd = -1;
        uint32_t out_events = 0;
        uint64_t out_deadline = 0;
        int pending_steps = 0;
        for (;;) {
            sent = kova_http_step_send_parts(wire, head, (int64_t)head_len, body, (int64_t)body_size,
                                             &step_sent, out_deadline, &out_fd, &out_events, &out_deadline);
            if (sent != -2) break;
            pending_steps++;
            require(out_fd >= 0 && (out_events == KEEL_REACTOR_READ || out_events == KEEL_REACTOR_WRITE),
                    "nonblocking TLS step send reports valid reactor fd and event");
            require(out_deadline > 0, "nonblocking TLS step send reports idle deadline");
            require(step_sent >= prev_sent && step_sent < expected_total,
                    "nonblocking TLS step send preserves monotonic offset");
            prev_sent = step_sent;
            require(keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)out_fd, out_events,
                                         NULL, out_deadline) == KEEL_IO_OK,
                    "reactor wait completes for nonblocking TLS step send");
        }
        require(pending_steps > 0, "nonblocking TLS step send yields SOCKET_PENDING under backpressure");
        require(step_sent == expected_total, "nonblocking TLS step send commits full progress");
    } else {
        sent = keel_http_wire_send_parts(wire, head, (int64_t)head_len, body, (int64_t)body_size);
    }
    const uint64_t elapsed_ns = keel_monotonic_now_ns() - start_ns;
    require_https_send(sent == expected_total,
                       "TLS partial writes refresh idle deadline and send full payload",
                       use_step, sent, expected_total, elapsed_ns, &server, raw_client_fd, start_ns);
    require_https_send(elapsed_ns > 2 * idle_ns,
                       "TLS partial-write transfer exceeded 2x idle timeout",
                       use_step, sent, expected_total, elapsed_ns, &server, raw_client_fd, start_ns);

    join_worker(&worker);
    keel_http_wire_destroy(wire);
    close_peers(&peers);
    free(body);
}

static void test_https_send_stalled_timeout(const certs_t* certs) {
    const char head[] = "HTTP/1.1 200 OK\r\nContent-Length: 2097152\r\n\r\n";
    const size_t head_len = sizeof(head) - 1;
    const size_t body_size = 2 * 1024 * 1024;
    const uint64_t idle_ns = 40 * 1000000ULL;
    char* body = malloc(body_size);
    require(body != NULL, "allocate TLS stalled-send body");
    memset(body, 's', body_size);

    tls_send_gate_t release_gate;
    tls_send_gate_init(&release_gate);
    peers_t peers = open_peers();
    set_socket_buffer(peers.client, SO_SNDBUF, 4096);
    set_socket_buffer(peers.server, SO_RCVBUF, 4096);
    const uint64_t deadline = keel_monotonic_now_ns() + happy_path_deadline;
    https_send_server_t server = {
        .fd = &peers.server,
        .certs = certs,
        .deadline = deadline,
        .expected_total = 0,
        .read_chunk = 0,
        .initial_delay_us = 0,
        .step_delay_us = 0,
        .stall_only = true,
        .expected_head = NULL,
        .expected_head_len = 0,
        .expected_fill = 0,
        .release_gate = &release_gate,
    };
    worker_t worker;
    start_worker(&worker, serve_https_send_test, &server);

    const int64_t tls = keel_tls_connect_fd(peers.client, "localhost", certs->ca, deadline);
    require(tls > 0, "verified TLS client handshake for stalled-send timeout test");
    const int64_t wire = open_wire(&peers.client, tls);
    keel_http_wire_timeouts(wire, second, idle_ns);

    const int64_t sent = keel_http_wire_send_parts(wire, head, (int64_t)head_len,
                                                   body, (int64_t)body_size);
    require(sent == KEEL_HTTP_TIMED_OUT, "stalled TLS send returns KEEL_HTTP_TIMED_OUT");

    tls_send_gate_signal(&release_gate);
    keel_http_wire_destroy(wire);
    join_worker(&worker);
    tls_send_gate_destroy(&release_gate);
    close_peers(&peers);
    free(body);
}

static void test_https_send_idle_disabled(const certs_t* certs) {
    const char head[] = "HTTP/1.1 200 OK\r\nContent-Length: 524288\r\n\r\n";
    const size_t head_len = sizeof(head) - 1;
    const size_t body_size = 512 * 1024;
    const int64_t expected_total = (int64_t)(head_len + body_size);
    char* body = malloc(body_size);
    require(body != NULL, "allocate TLS idle-disabled body");
    memset(body, 'z', body_size);

    peers_t peers = open_peers();
    set_socket_buffer(peers.client, SO_SNDBUF, 4096);
    set_socket_buffer(peers.server, SO_RCVBUF, 4096);
    const uint64_t deadline = keel_monotonic_now_ns() + happy_path_deadline;
    https_send_server_t server = {
        .fd = &peers.server,
        .certs = certs,
        .deadline = deadline,
        .expected_total = (size_t)expected_total,
        .read_chunk = 32768,
        .initial_delay_us = 200000,
        .step_delay_us = 0,
        .stall_only = false,
        .expected_head = head,
        .expected_head_len = head_len,
        .expected_fill = 'z',
        .release_gate = NULL,
    };
    worker_t worker;
    start_worker(&worker, serve_https_send_test, &server);

    const int64_t tls = keel_tls_connect_fd(peers.client, "localhost", certs->ca, deadline);
    require(tls > 0, "verified TLS client handshake for idle-disabled test");
    const int64_t wire = open_wire(&peers.client, tls);
    keel_http_wire_timeouts(wire, second, 0);

    const int64_t sent = keel_http_wire_send_parts(wire, head, (int64_t)head_len,
                                                   body, (int64_t)body_size);
    require(sent == expected_total, "TLS send with idle_ns == 0 completes without idle timeout");

    join_worker(&worker);
    keel_http_wire_destroy(wire);
    close_peers(&peers);
    free(body);
}

static int64_t raw_recv(int64_t fd, char* buf, size_t len) {
#ifdef _WIN32
    u_long nonblocking = 1;
    ioctlsocket((SOCKET)fd, FIONBIO, &nonblocking);
    return (int64_t)recv((SOCKET)fd, buf, (int)len, 0);
#else
    return (int64_t)recv((int)fd, buf, len, MSG_DONTWAIT);
#endif
}

static size_t fill_socket_send_buffer(int64_t fd) {
    size_t filled = 0;
    char chunk[16384];
    memset(chunk, 'f', sizeof(chunk));
    for (;;) {
#ifdef _WIN32
        const int count = send((SOCKET)fd, chunk, (int)sizeof(chunk), 0);
        if (count >= 0) {
            filled += (size_t)count;
            continue;
        }
        require(WSAGetLastError() == WSAEWOULDBLOCK, "fill Windows socket send buffer");
#else
        const ssize_t count = send((int)fd, chunk, sizeof(chunk), MSG_DONTWAIT);
        if (count >= 0) {
            filled += (size_t)count;
            continue;
        }
        require(errno == EAGAIN || errno == EWOULDBLOCK, "fill socket send buffer");
#endif
        return filled;
    }
}

static void test_plain_step_send_no_progress_deadline(void) {
    const char head[] = "HTTP/1.1 200 OK\r\nContent-Length: 2097152\r\n\r\n";
    const size_t head_len = sizeof(head) - 1;
    const size_t body_size = 2 * 1024 * 1024;
    const int64_t expected_total = (int64_t)(head_len + body_size);
    const uint64_t idle_ns = 200 * 1000000ULL;
    char* body = malloc(body_size);
    require(body != NULL, "allocate plaintext step-send body");
    memset(body, 'p', body_size);

    peers_t peers = open_peers();
    set_socket_buffer(peers.client, SO_SNDBUF, 4096);
    set_socket_buffer(peers.server, SO_RCVBUF, 4096);
    fill_socket_send_buffer(peers.client);
    const int64_t wire = open_wire(&peers.client, 0);
    keel_http_wire_timeouts(wire, second, idle_ns);

    int64_t step_sent = 0;
    int64_t out_fd = -1;
    uint32_t out_events = 0;
    uint64_t out_deadline = 1; /* Expired non-zero sentinel; out_deadline must be write-only. */
    require(kova_http_step_send_parts(wire, head, (int64_t)head_len, body, (int64_t)body_size,
                                      NULL, 0, &out_fd, &out_events, &out_deadline) == KEEL_HTTP_IO_FAILED,
            "plaintext step send rejects non-empty payload with null sent_inout");
    require(kova_http_step_send_parts(wire, NULL, 0, NULL, 0,
                                      NULL, 0, &out_fd, &out_events, &out_deadline) == 0,
            "plaintext step send allows empty payload with null sent_inout");

    const int64_t r1 = kova_http_step_send_parts(wire, head, (int64_t)head_len,
                                                 body, (int64_t)body_size,
                                                 &step_sent, 0, &out_fd, &out_events, &out_deadline);
    require(r1 == -2, "plaintext step send yields SOCKET_PENDING under backpressure");
    require(out_fd >= 0 && out_events == KEEL_REACTOR_WRITE && out_deadline > 1,
            "plaintext step send reports WRITE_READY and fresh deadline");
    require(step_sent < expected_total, "plaintext step send stops before total under backpressure");

    bool observed_no_progress = false;
    for (int attempt = 0; attempt < 8 && !observed_no_progress; ++attempt) {
        const int64_t saved_sent = step_sent;
        const uint64_t saved_deadline = out_deadline;
        out_deadline = 0;
        const int64_t r2 = kova_http_step_send_parts(wire, head, (int64_t)head_len,
                                                     body, (int64_t)body_size,
                                                     &step_sent, saved_deadline, &out_fd, &out_events, &out_deadline);
        require(r2 == -2, "plaintext no-progress re-entry still yields SOCKET_PENDING");
        require(step_sent >= saved_sent, "plaintext step send offset never retreats");
        require(step_sent < expected_total, "plaintext step send remains pending before total");
        if (step_sent == saved_sent) {
            require(out_deadline == saved_deadline,
                    "plaintext no-progress re-entry preserves deadline");
            observed_no_progress = true;
        }
    }
    require(observed_no_progress, "plaintext no-progress re-entry keeps offset and deadline");

    sleep_us(260000);
    const uint64_t last_deadline = out_deadline;
    /* A fresh operation at the same offset must not inherit an abandoned
     * frame's deadline, even before the old operation reports its timeout. */
    int64_t fresh_sent = step_sent;
    const int64_t fresh = kova_http_step_send_parts(wire, head, (int64_t)head_len,
                                                   body, (int64_t)body_size,
                                                   &fresh_sent, 0, &out_fd, &out_events, &out_deadline);
    require(fresh == -2 && out_deadline > last_deadline,
            "fresh send does not inherit an expired pending deadline");

    out_deadline = 0;
    const int64_t r3 = kova_http_step_send_parts(wire, head, (int64_t)head_len,
                                                 body, (int64_t)body_size,
                                                 &step_sent, last_deadline, &out_fd, &out_events, &out_deadline);
    require(r3 == KEEL_HTTP_TIMED_OUT, "plaintext step send times out after preserved deadline expires");

    keel_http_wire_destroy(wire);
    close_peers(&peers);

    /* Keep-alive reuse: a subsequent step send on the same wire after > idle_ns
     * must succeed even when the caller reuses a stale out_deadline variable. */
    peers_t ka_peers = open_peers();
    set_socket_buffer(ka_peers.client, SO_SNDBUF, 4096);
    /* Keep the peer receive window larger than the clamped client send buffer
     * so Linux TCP loopback does not stall in 3 x ~208 ms zero-window persist
     * backoffs while draining ka_filler before ka_idle_ns (500 ms) expires. */
    set_socket_buffer(ka_peers.server, SO_RCVBUF, 65536);
    const size_t ka_filler = fill_socket_send_buffer(ka_peers.client);
    const int64_t ka_wire = open_wire(&ka_peers.client, 0);
    const uint64_t ka_idle_ns = 500 * 1000000ULL;
    keel_http_wire_timeouts(ka_wire, happy_path_deadline, ka_idle_ns);

    const char ka_first[] = "FIRST-KA:";
    const size_t ka_first_head = sizeof(ka_first) - 1;
    const size_t ka_first_body = 64 * 1024;
    const int64_t ka_first_total = (int64_t)(ka_first_head + ka_first_body);
    int64_t ka_sent = 0;
    int64_t ka_fd = -1;
    uint32_t ka_ev = 0;
    uint64_t ka_dl = 0;
    uint64_t stale_dl = 0;
    size_t ka_filler_drained = 0;
    size_t ka_drained = 0;
    char drain_buf[16384];
    for (;;) {
        const int64_t step = kova_http_step_send_parts(ka_wire, ka_first, (int64_t)ka_first_head,
                                                       body, (int64_t)ka_first_body,
                                                       &ka_sent, ka_dl, &ka_fd, &ka_ev, &ka_dl);
        if (step != -2) {
            require(step == ka_first_total && ka_sent == ka_first_total,
                    "plaintext keep-alive first step send completes");
            break;
        }
        stale_dl = ka_dl;
        while (ka_filler_drained < ka_filler) {
            const size_t rem = ka_filler - ka_filler_drained;
            const size_t want = rem < sizeof(drain_buf) ? rem : sizeof(drain_buf);
            require(keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)ka_peers.server,
                                         KEEL_REACTOR_READ, NULL, keel_monotonic_now_ns() + happy_path_deadline) == KEEL_IO_OK,
                    "wait for plaintext keep-alive socket filler");
            const int64_t got = raw_recv(ka_peers.server, drain_buf, want);
#ifndef _WIN32
            if (got < 0 && (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK)) continue;
#else
            if (got < 0 && WSAGetLastError() == WSAEWOULDBLOCK) continue;
#endif
            require(got > 0, "drain plaintext keep-alive socket filler");
            ka_filler_drained += (size_t)got;
        }
        const uint64_t ready_deadline = keel_monotonic_now_ns() + happy_path_deadline;
        for (;;) {
            while (ka_drained < (size_t)ka_first_total) {
                const int64_t got = raw_recv(ka_peers.server, drain_buf, sizeof(drain_buf));
                if (got > 0) {
                    ka_drained += (size_t)got;
                    continue;
                }
#ifndef _WIN32
                if (got < 0 && errno == EINTR) continue;
#endif
                break;
            }
            const uint64_t now = keel_monotonic_now_ns();
            const uint64_t slice = now + 2 * 1000000ULL;
            const uint64_t wait_until = slice < ready_deadline ? slice : ready_deadline;
            const keel_io_err_t w = keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)ka_fd,
                                                         ka_ev, NULL, wait_until);
            if (w == KEEL_IO_OK) break;
            require(w == KEEL_IO_WOULD_BLOCK && now < ready_deadline,
                    "wait for plaintext keep-alive send readiness");
        }
    }
    require(stale_dl > 0, "plaintext keep-alive first send observed SOCKET_PENDING");
    while (ka_drained < (size_t)ka_first_total) {
        require(keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)ka_peers.server,
                                     KEEL_REACTOR_READ, NULL, keel_monotonic_now_ns() + happy_path_deadline) == KEEL_IO_OK,
                "wait to finish draining plaintext keep-alive first send");
        const int64_t got = raw_recv(ka_peers.server, drain_buf, sizeof(drain_buf));
        require(got > 0, "drain remaining bytes of plaintext keep-alive first send");
        ka_drained += (size_t)got;
    }

    sleep_us(550000);
    ka_sent = 0;
    ka_dl = stale_dl; /* Deliberately pass expired deadline from previous send. */
    const char ka_second[] = "PING";
    const int64_t ka_r2 = kova_http_step_send_parts(ka_wire, ka_second, 4, NULL, 0,
                                                    &ka_sent, 0, &ka_fd, &ka_ev, &ka_dl);
    require(ka_r2 == 4 && ka_sent == 4,
            "plaintext keep-alive second send ignores stale out_deadline after idle pause");
    char ping_buf[4] = {0};
    size_t ping_got = 0;
    while (ping_got < 4) {
        require(keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)ka_peers.server,
                                     KEEL_REACTOR_READ, NULL, keel_monotonic_now_ns() + happy_path_deadline) == KEEL_IO_OK,
                "wait for plaintext keep-alive second send");
        const int64_t got = raw_recv(ka_peers.server, ping_buf + ping_got, 4 - ping_got);
        require(got > 0, "read plaintext keep-alive second send");
        ping_got += (size_t)got;
    }
    require(memcmp(ping_buf, ka_second, 4) == 0, "plaintext keep-alive second send bytes match");

    keel_http_wire_destroy(ka_wire);
    close_peers(&ka_peers);
    free(body);
}

static void test_https_step_send_backpressure_and_deadline(const certs_t* certs) {
    /* Part 1: stalled TLS send yields SOCKET_PENDING nonblockingly, preserves deadline
     * across no-progress re-entry, times out on expiry, and enforces post-error close. */
    {
        const char head[] = "HTTP/1.1 200 OK\r\nContent-Length: 2097152\r\n\r\n";
        const size_t head_len = sizeof(head) - 1;
        const size_t body_size = 2 * 1024 * 1024;
        const int64_t expected_total = (int64_t)(head_len + body_size);
        const uint64_t idle_ns = 50 * 1000000ULL;
        char* body = malloc(body_size);
        require(body != NULL, "allocate TLS step-send stall body");
        memset(body, 'q', body_size);

        tls_send_gate_t release_gate;
        tls_send_gate_init(&release_gate);
        peers_t peers = open_peers();
        set_socket_buffer(peers.client, SO_SNDBUF, 4096);
        set_socket_buffer(peers.server, SO_RCVBUF, 4096);
        const uint64_t deadline = keel_monotonic_now_ns() + happy_path_deadline;
        https_send_server_t server = {
            .fd = &peers.server,
            .certs = certs,
            .deadline = deadline,
            .expected_total = 0,
            .read_chunk = 0,
            .initial_delay_us = 0,
            .step_delay_us = 0,
            .stall_only = true,
            .expected_head = NULL,
            .expected_head_len = 0,
            .expected_fill = 0,
            .release_gate = &release_gate,
        };
        worker_t worker;
        start_worker(&worker, serve_https_send_test, &server);

        const int64_t tls = keel_tls_connect_fd(peers.client, "localhost", certs->ca, deadline);
        require(tls > 0, "verified TLS client handshake for step-send backpressure test");
        char probe = 0;
        require(keel_tls_read_step(tls, &probe, 1, deadline) == KEEL_TLS_WANT_READ,
                "nonblocking TLS read_step returns KEEL_TLS_WANT_READ without failing stream");
        const int64_t wire = open_wire(&peers.client, tls);
        keel_http_wire_timeouts(wire, second, idle_ns);

        int64_t step_sent = 0;
        int64_t out_fd = -1;
        uint32_t out_events = 0;
        uint64_t out_deadline = 1; /* Expired non-zero sentinel; out_deadline must be write-only. */
        require(kova_http_step_send_parts(wire, head, (int64_t)head_len, body, (int64_t)body_size,
                                          NULL, 0, &out_fd, &out_events, &out_deadline) == KEEL_HTTP_IO_FAILED,
                "TLS step send rejects non-empty payload with null sent_inout");

        const int64_t r1 = kova_http_step_send_parts(wire, head, (int64_t)head_len,
                                                     body, (int64_t)body_size,
                                                     &step_sent, 0, &out_fd, &out_events, &out_deadline);
        require(r1 == -2, "TLS step send yields SOCKET_PENDING without blocking carrier");
        require(out_fd >= 0 && out_events == KEEL_REACTOR_WRITE && out_deadline > 1,
                "TLS step send reports WRITE_READY and fresh deadline on WANT_WRITE");
        require(step_sent < expected_total, "TLS step send pauses before total under backpressure");

        const int64_t saved_sent = step_sent;
        const uint64_t saved_deadline = out_deadline;
        out_deadline = 0;
        const int64_t r2 = kova_http_step_send_parts(wire, head, (int64_t)head_len,
                                                     body, (int64_t)body_size,
                                                     &step_sent, saved_deadline, &out_fd, &out_events, &out_deadline);
        require(r2 == -2, "TLS step send no-progress re-entry still yields SOCKET_PENDING");
        require(step_sent == saved_sent, "TLS step send no-progress re-entry keeps offset");
        require(out_deadline == saved_deadline, "TLS step send no-progress re-entry does not renew deadline");

        sleep_us(70000);
        out_deadline = 0;
        const int64_t r3 = kova_http_step_send_parts(wire, head, (int64_t)head_len,
                                                     body, (int64_t)body_size,
                                                     &step_sent, saved_deadline, &out_fd, &out_events, &out_deadline);
        require(r3 == KEEL_HTTP_TIMED_OUT, "TLS step send returns KEEL_HTTP_TIMED_OUT after deadline expiry");
        require(keel_tls_write_step(tls, "x", 1, keel_monotonic_now_ns() + happy_path_deadline) == KEEL_TLS_IO_FAILED,
                "TLS stream rejects further writes after error until closed");

        tls_send_gate_signal(&release_gate);
        keel_http_wire_destroy(wire);
        join_worker(&worker);
        tls_send_gate_destroy(&release_gate);
        close_peers(&peers);
        free(body);
    }

    /* Part 2: direct keel_tls_write_step hits KEEL_TLS_WANT_WRITE under backpressure,
     * then resumes after reactor readiness and delivers exact bytes without duplication. */
    {
        const char head[] = "HEAD-STEP-TLS:";
        const size_t head_len = sizeof(head) - 1;
        const size_t body_size = 512 * 1024;
        const size_t total = head_len + body_size;
        char* payload = malloc(total);
        require(payload != NULL, "allocate direct keel_tls_write_step payload");
        memcpy(payload, head, head_len);
        memset(payload + head_len, 'w', body_size);

        tls_send_gate_t release_gate;
        tls_send_gate_init(&release_gate);
        peers_t peers = open_peers();
        set_socket_buffer(peers.client, SO_SNDBUF, 4096);
        set_socket_buffer(peers.server, SO_RCVBUF, 4096);
        const uint64_t deadline = keel_monotonic_now_ns() + happy_path_deadline;
        https_send_server_t server = {
            .fd = &peers.server,
            .certs = certs,
            .deadline = deadline,
            .expected_total = total,
            .read_chunk = 32768,
            .initial_delay_us = 0,
            .step_delay_us = 0,
            .stall_only = false,
            .expected_head = head,
            .expected_head_len = head_len,
            .expected_fill = 'w',
            .release_gate = &release_gate,
        };
        worker_t worker;
        start_worker(&worker, serve_https_send_test, &server);

        const int64_t tls_fd = peers.client;
        const int64_t tls = keel_tls_connect_fd(peers.client, "localhost", certs->ca, deadline);
        require(tls > 0, "verified TLS client handshake for direct keel_tls_write_step test");
        peers.client = -1;

        size_t sent = 0;
        bool saw_want_write = false;
        while (sent < total) {
            const int64_t n = keel_tls_write_step(tls, payload + sent, (int64_t)(total - sent), deadline);
            if (n > 0) {
                sent += (size_t)n;
                continue;
            }
            require(n == KEEL_TLS_WANT_WRITE || n == KEEL_TLS_WANT_READ,
                    "keel_tls_write_step returns waitable WANT_WRITE/WANT_READ status");
            if (n == KEEL_TLS_WANT_WRITE && !saw_want_write) {
                saw_want_write = true;
                tls_send_gate_signal(&release_gate);
            }
            const unsigned ev = (n == KEEL_TLS_WANT_READ) ? KEEL_REACTOR_READ : KEEL_REACTOR_WRITE;
            require(keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)tls_fd, ev,
                                         NULL, deadline) == KEEL_IO_OK,
                    "reactor wait succeeds for direct keel_tls_write_step");
        }
        require(saw_want_write, "direct keel_tls_write_step observed KEEL_TLS_WANT_WRITE");
        require(keel_tls_close(tls, deadline) == KEEL_TLS_OK, "close direct keel_tls_write_step stream");
        join_worker(&worker);
        tls_send_gate_destroy(&release_gate);
        close_peers(&peers);
        free(payload);
    }

    /* Part 3: keep-alive reuse on TLS wire after SOCKET_PENDING and > idle_ns pause
     * succeeds even when caller reuses stale out_deadline variable. */
    {
        const char head[] = "TLS-KA:";
        const size_t head_len = sizeof(head) - 1;
        const size_t body_size = 256 * 1024;
        const size_t first_total = head_len + body_size;
        const char second_msg[] = "kkkk";
        const uint64_t idle_ns = 50 * 1000000ULL;
        char* body = malloc(body_size);
        require(body != NULL, "allocate TLS keep-alive body");
        memset(body, 'k', body_size);

        tls_send_gate_t release_gate;
        tls_send_gate_init(&release_gate);
        peers_t peers = open_peers();
        set_socket_buffer(peers.client, SO_SNDBUF, 4096);
        set_socket_buffer(peers.server, SO_RCVBUF, 4096);
        const uint64_t deadline = keel_monotonic_now_ns() + happy_path_deadline;
        https_send_server_t server = {
            .fd = &peers.server,
            .certs = certs,
            .deadline = deadline,
            .expected_total = first_total + 4,
            .read_chunk = 32768,
            .initial_delay_us = 0,
            .step_delay_us = 0,
            .stall_only = false,
            .expected_head = head,
            .expected_head_len = head_len,
            .expected_fill = 'k',
            .release_gate = &release_gate,
        };
        worker_t worker;
        start_worker(&worker, serve_https_send_test, &server);

        const int64_t tls = keel_tls_connect_fd(peers.client, "localhost", certs->ca, deadline);
        require(tls > 0, "verified TLS client handshake for keep-alive reuse test");
        const int64_t wire = open_wire(&peers.client, tls);
        keel_http_wire_timeouts(wire, second, idle_ns);

        int64_t step_sent = 0;
        int64_t out_fd = -1;
        uint32_t out_events = 0;
        uint64_t out_deadline = 0;
        uint64_t stale_deadline = 0;
        bool signaled = false;
        for (;;) {
            const int64_t r = kova_http_step_send_parts(wire, head, (int64_t)head_len,
                                                        body, (int64_t)body_size,
                                                        &step_sent, out_deadline, &out_fd, &out_events, &out_deadline);
            if (r != -2) {
                require(r == (int64_t)first_total && step_sent == (int64_t)first_total,
                        "TLS keep-alive first step send completes");
                break;
            }
            stale_deadline = out_deadline;
            if (!signaled) {
                signaled = true;
                tls_send_gate_signal(&release_gate);
            }
            require(keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)out_fd, out_events,
                                         NULL, out_deadline) == KEEL_IO_OK,
                    "reactor wait completes for TLS keep-alive first send");
        }
        require(stale_deadline > 0, "TLS keep-alive first send observed SOCKET_PENDING");

        sleep_us(70000);
        step_sent = 0;
        uint64_t pending_deadline = 0;
        out_deadline = stale_deadline; /* Deliberately reuse expired deadline from first send. */
        for (;;) {
            const int64_t r = kova_http_step_send_parts(wire, second_msg, 4, NULL, 0,
                                                        &step_sent, pending_deadline, &out_fd, &out_events, &out_deadline);
            if (r != -2) {
                require(r == 4 && step_sent == 4,
                        "TLS keep-alive second step send succeeds despite stale out_deadline");
                break;
            }
            pending_deadline = out_deadline;
            require(keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)out_fd, out_events,
                                         NULL, keel_monotonic_now_ns() + happy_path_deadline) == KEEL_IO_OK,
                    "reactor wait completes for TLS keep-alive second send");
        }

        join_worker(&worker);
        keel_http_wire_destroy(wire);
        tls_send_gate_destroy(&release_gate);
        close_peers(&peers);
        free(body);
    }
}

#if !defined(KEEL_TLS_STATIC_AWS_LC)
typedef struct {
#if !defined(KEEL_TLS_STATIC_OPENSSL)
#ifdef _WIN32
    HMODULE ssl_mod;
#else
    void* ssl_mod;
#endif
#endif
    const void* (*TLS_server_method)(void);
    void* (*SSL_CTX_new)(const void*);
    void (*SSL_CTX_free)(void*);
    long (*SSL_CTX_ctrl)(void*, int, long, void*);
    uint64_t (*SSL_CTX_clear_options)(void*, uint64_t);
    int (*SSL_CTX_use_certificate_chain_file)(void*, const char*);
    int (*SSL_CTX_use_PrivateKey_file)(void*, const char*, int);
    void* (*SSL_new)(void*);
    void (*SSL_free)(void*);
    int (*SSL_set_fd)(void*, int);
    int (*SSL_accept)(void*);
    int (*SSL_renegotiate)(void*);
    int (*SSL_do_handshake)(void*);
    int (*SSL_read_ex)(void*, void*, size_t, size_t*);
    int (*SSL_get_error)(const void*, int);
    int (*SSL_shutdown)(void*);
} test_ossl_t;

#if defined(KEEL_TLS_STATIC_OPENSSL)
extern const void* TLS_server_method(void);
extern void* SSL_CTX_new(const void*);
extern void SSL_CTX_free(void*);
extern long SSL_CTX_ctrl(void*, int, long, void*);
extern uint64_t SSL_CTX_clear_options(void*, uint64_t);
extern int SSL_CTX_use_certificate_chain_file(void*, const char*);
extern int SSL_CTX_use_PrivateKey_file(void*, const char*, int);
extern void* SSL_new(void*);
extern void SSL_free(void*);
extern int SSL_set_fd(void*, int);
extern int SSL_accept(void*);
extern int SSL_renegotiate(void*);
extern int SSL_do_handshake(void*);
extern int SSL_read_ex(void*, void*, size_t, size_t*);
extern int SSL_get_error(const void*, int);
extern int SSL_shutdown(void*);

static bool test_ossl_load(test_ossl_t* api) {
    memset(api, 0, sizeof(*api));
    api->TLS_server_method = TLS_server_method;
    api->SSL_CTX_new = SSL_CTX_new;
    api->SSL_CTX_free = SSL_CTX_free;
    api->SSL_CTX_ctrl = SSL_CTX_ctrl;
    api->SSL_CTX_clear_options = SSL_CTX_clear_options;
    api->SSL_CTX_use_certificate_chain_file = SSL_CTX_use_certificate_chain_file;
    api->SSL_CTX_use_PrivateKey_file = SSL_CTX_use_PrivateKey_file;
    api->SSL_new = SSL_new;
    api->SSL_free = SSL_free;
    api->SSL_set_fd = SSL_set_fd;
    api->SSL_accept = SSL_accept;
    api->SSL_renegotiate = SSL_renegotiate;
    api->SSL_do_handshake = SSL_do_handshake;
    api->SSL_read_ex = SSL_read_ex;
    api->SSL_get_error = SSL_get_error;
    api->SSL_shutdown = SSL_shutdown;
    return true;
}

static void test_ossl_unload(test_ossl_t* api) {
    (void)api;
}
#else
static bool test_ossl_try_open(test_ossl_t* api, const char* dir, const char* name) {
    char path[1024];
#ifdef _WIN32
    int len = snprintf(path, sizeof(path), "%s\\%s", dir, name);
    if (len <= 0 || (size_t)len >= sizeof(path)) return false;
    HMODULE mod = LoadLibraryExA(path, NULL, LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_DEFAULT_DIRS);
    if (!mod) return false;
#define TEST_OSSL_SYM(fn) do {     FARPROC sym = GetProcAddress(mod, #fn);     if (!sym) { FreeLibrary(mod); return false; }     memcpy(&api->fn, &sym, sizeof(sym)); } while (0)
#else
    int len = snprintf(path, sizeof(path), "%s/%s", dir, name);
    if (len <= 0 || (size_t)len >= sizeof(path)) return false;
    void* mod = dlopen(path, RTLD_NOW | RTLD_LOCAL);
    if (!mod) return false;
#define TEST_OSSL_SYM(fn) do {     void* sym = dlsym(mod, #fn);     if (!sym) { dlclose(mod); return false; }     memcpy(&api->fn, &sym, sizeof(sym)); } while (0)
#endif
    TEST_OSSL_SYM(TLS_server_method);
    TEST_OSSL_SYM(SSL_CTX_new);
    TEST_OSSL_SYM(SSL_CTX_free);
    TEST_OSSL_SYM(SSL_CTX_ctrl);
    TEST_OSSL_SYM(SSL_CTX_clear_options);
    TEST_OSSL_SYM(SSL_CTX_use_certificate_chain_file);
    TEST_OSSL_SYM(SSL_CTX_use_PrivateKey_file);
    TEST_OSSL_SYM(SSL_new);
    TEST_OSSL_SYM(SSL_free);
    TEST_OSSL_SYM(SSL_set_fd);
    TEST_OSSL_SYM(SSL_accept);
    TEST_OSSL_SYM(SSL_renegotiate);
    TEST_OSSL_SYM(SSL_do_handshake);
    TEST_OSSL_SYM(SSL_read_ex);
    TEST_OSSL_SYM(SSL_get_error);
    TEST_OSSL_SYM(SSL_shutdown);
#undef TEST_OSSL_SYM
    api->ssl_mod = mod;
    return true;
}

static bool test_ossl_load(test_ossl_t* api) {
    memset(api, 0, sizeof(*api));
#if defined(_WIN32)
#if defined(_M_ARM64) || defined(__aarch64__)
#define TEST_OSSL_ARCH "-arm64"
#elif defined(_WIN64)
#define TEST_OSSL_ARCH "-x64"
#else
#define TEST_OSSL_ARCH ""
#endif
    char app[MAX_PATH];
    char sys[MAX_PATH];
    const char* dirs[] = { NULL, NULL, "C:\\Program Files\\OpenSSL-Win64\\bin",
                           "C:\\Program Files\\OpenSSL-Win32\\bin" };
    DWORD alen = GetModuleFileNameA(NULL, app, sizeof(app));
    if (alen && alen < sizeof(app)) {
        char* end = strrchr(app, '\\');
        if (end) { *end = '\0'; dirs[0] = app; }
    }
    UINT slen = GetSystemDirectoryA(sys, sizeof(sys));
    if (slen && slen < sizeof(sys)) dirs[1] = sys;
    for (size_t i = 0; i < sizeof(dirs) / sizeof(dirs[0]); ++i) {
        if (dirs[i] &&
            (test_ossl_try_open(api, dirs[i], "libssl-3" TEST_OSSL_ARCH ".dll") ||
             test_ossl_try_open(api, dirs[i], "libssl-3.dll"))) return true;
    }
#undef TEST_OSSL_ARCH
    return false;
#elif defined(__APPLE__)
    const char* dirs[] = { "/opt/homebrew/opt/openssl@3/lib", "/usr/local/opt/openssl@3/lib",
                           "/opt/local/libexec/openssl3/lib", "/usr/lib", "/usr/local/lib" };
    for (size_t i = 0; i < sizeof(dirs) / sizeof(dirs[0]); ++i) {
        if (test_ossl_try_open(api, dirs[i], "libssl.3.dylib") ||
            test_ossl_try_open(api, dirs[i], "libssl.dylib")) return true;
    }
    return false;
#else
    const char* dirs[] = {
#if defined(__x86_64__)
        "/usr/lib/x86_64-linux-gnu", "/lib/x86_64-linux-gnu",
#elif defined(__aarch64__)
        "/usr/lib/aarch64-linux-gnu", "/lib/aarch64-linux-gnu",
#endif
        "/usr/lib64", "/lib64", "/usr/lib", "/lib", "/usr/local/lib", "/usr/local/lib64",
    };
    for (size_t i = 0; i < sizeof(dirs) / sizeof(dirs[0]); ++i) {
        if (test_ossl_try_open(api, dirs[i], "libssl.so.3")) return true;
    }
    return false;
#endif
}

static void test_ossl_unload(test_ossl_t* api) {
    if (!api->ssl_mod) return;
#ifdef _WIN32
    FreeLibrary(api->ssl_mod);
#else
    dlclose(api->ssl_mod);
#endif
    api->ssl_mod = NULL;
}
#endif

typedef struct {
    const test_ossl_t* ossl;
    int64_t fd;
    const certs_t* certs;
    uint64_t deadline;
    const char* expected_head;
    size_t expected_head_len;
    const char* expected_body;
    size_t expected_body_len;
    tls_send_gate_t* hello_sent_gate;
    tls_send_gate_t* release_gate;
} tls_reneg_server_t;

static void serve_tls_write_want_read(void* arg) {
    enum {
        OSSL_TLS1_2_VERSION = 0x0303,
        OSSL_CTRL_SET_MIN_PROTO = 123,
        OSSL_CTRL_SET_MAX_PROTO = 124,
        OSSL_FILETYPE_PEM = 1,
        OSSL_ERROR_WANT_READ = 2,
        OSSL_ERROR_WANT_WRITE = 3,
    };
    const uint64_t ossl_op_no_reneg = UINT64_C(1) << 30;
    const tls_reneg_server_t* s = arg;
    const test_ossl_t* ossl = s->ossl;

    void* ctx = ossl->SSL_CTX_new(ossl->TLS_server_method());
    require(ctx != NULL, "create TLS 1.2 renegotiation server SSL_CTX");
    require(ossl->SSL_CTX_ctrl(ctx, OSSL_CTRL_SET_MIN_PROTO, OSSL_TLS1_2_VERSION, NULL) == 1,
            "set server min TLS version to 1.2");
    require(ossl->SSL_CTX_ctrl(ctx, OSSL_CTRL_SET_MAX_PROTO, OSSL_TLS1_2_VERSION, NULL) == 1,
            "set server max TLS version to 1.2");
    (void)ossl->SSL_CTX_clear_options(ctx, ossl_op_no_reneg);
    require(ossl->SSL_CTX_use_certificate_chain_file(ctx, s->certs->cert) == 1,
            "load server cert for WANT_READ renegotiation test");
    require(ossl->SSL_CTX_use_PrivateKey_file(ctx, s->certs->key, OSSL_FILETYPE_PEM) == 1,
            "load server key for WANT_READ renegotiation test");

    void* ssl = ossl->SSL_new(ctx);
    require(ssl != NULL, "create server SSL for WANT_READ renegotiation test");
    require(ossl->SSL_set_fd(ssl, (int)s->fd) == 1, "bind server socket fd for WANT_READ test");

    for (;;) {
        int r = ossl->SSL_accept(ssl);
        if (r == 1) break;
        int err = ossl->SSL_get_error(ssl, r);
        require(err == OSSL_ERROR_WANT_READ || err == OSSL_ERROR_WANT_WRITE,
                "server TLS 1.2 accept completes");
        unsigned ev = (err == OSSL_ERROR_WANT_READ) ? KEEL_REACTOR_READ : KEEL_REACTOR_WRITE;
        require(keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)s->fd, ev,
                                     NULL, s->deadline) == KEEL_IO_OK,
                "wait during server TLS 1.2 accept");
    }

    require(ossl->SSL_renegotiate(ssl) == 1, "initiate TLS 1.2 server renegotiation");
    for (;;) {
        int r = ossl->SSL_do_handshake(ssl);
        if (r == 1) break;
        int err = ossl->SSL_get_error(ssl, r);
        require(err == OSSL_ERROR_WANT_READ || err == OSSL_ERROR_WANT_WRITE,
                "server sends TLS 1.2 HelloRequest");
        unsigned ev = (err == OSSL_ERROR_WANT_READ) ? KEEL_REACTOR_READ : KEEL_REACTOR_WRITE;
        require(keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)s->fd, ev,
                                     NULL, s->deadline) == KEEL_IO_OK,
                "wait while sending HelloRequest");
    }

    /* Notify client that HelloRequest is sent, then pause before reading ClientHello
     * so client write attempts deterministically observe SSL_ERROR_WANT_READ. */
    tls_send_gate_signal(s->hello_sent_gate);
    tls_send_gate_wait(s->release_gate);

    const size_t total = s->expected_head_len + s->expected_body_len;
    char* received_buf = malloc(total);
    require(received_buf != NULL, "allocate WANT_READ server receive buffer");
    size_t received = 0;
    while (received < total) {
        size_t got = 0;
        int r = ossl->SSL_read_ex(ssl, received_buf + received, total - received, &got);
        if (r == 1) {
            received += got;
            continue;
        }
        int err = ossl->SSL_get_error(ssl, r);
        require(err == OSSL_ERROR_WANT_READ || err == OSSL_ERROR_WANT_WRITE,
                "server completes renegotiation and reads application payload");
        unsigned ev = (err == OSSL_ERROR_WANT_READ) ? KEEL_REACTOR_READ : KEEL_REACTOR_WRITE;
        require(keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)s->fd, ev,
                                     NULL, s->deadline) == KEEL_IO_OK,
                "wait during server renegotiation and read");
    }
    require(memcmp(received_buf, s->expected_head, s->expected_head_len) == 0 &&
            memcmp(received_buf + s->expected_head_len, s->expected_body, s->expected_body_len) == 0,
            "server received exact payload without duplication after WANT_READ write resume");
    free(received_buf);
    (void)ossl->SSL_shutdown(ssl);
    ossl->SSL_free(ssl);
    ossl->SSL_CTX_free(ctx);
}

static void test_https_step_send_want_read(const certs_t* certs) {
    test_ossl_t ossl;
    require(test_ossl_load(&ossl), "load OpenSSL 3 library for write-path WANT_READ test");

    const char head[] = "POST /reneg HTTP/1.1\r\nContent-Length: 24\r\n\r\n";
    const size_t head_len = sizeof(head) - 1;
    const char body[] = "0123456789abcdefABCDEF99";
    const size_t body_len = sizeof(body) - 1;
    const int64_t expected_total = (int64_t)(head_len + body_len);

    tls_send_gate_t hello_sent_gate;
    tls_send_gate_t release_gate;
    tls_send_gate_init(&hello_sent_gate);
    tls_send_gate_init(&release_gate);
    peers_t peers = open_peers();
    const uint64_t deadline = keel_monotonic_now_ns() + happy_path_deadline;
    tls_reneg_server_t server = {
        .ossl = &ossl,
        .fd = peers.server,
        .certs = certs,
        .deadline = deadline,
        .expected_head = head,
        .expected_head_len = head_len,
        .expected_body = body,
        .expected_body_len = body_len,
        .hello_sent_gate = &hello_sent_gate,
        .release_gate = &release_gate,
    };
    worker_t worker;
    start_worker(&worker, serve_tls_write_want_read, &server);

    const int64_t client_fd = peers.client;
    const int64_t tls = keel_tls_connect_fd(peers.client, "localhost", certs->ca, deadline);
    require(tls > 0, "verified TLS 1.2 client handshake for write-path WANT_READ test");
    const int64_t wire = open_wire(&peers.client, tls);
    keel_http_wire_timeouts(wire, happy_path_deadline, happy_path_deadline);

    /* Wait for server HelloRequest, then consume it via read_step so the client
     * sends ClientHello and enters renegotiation waiting to read ServerHello. */
    tls_send_gate_wait(&hello_sent_gate);
    require(keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)client_fd,
                                 KEEL_REACTOR_READ, NULL, deadline) == KEEL_IO_OK,
            "client receives server HelloRequest");
    char probe = 0;
    require(keel_tls_read_step(tls, &probe, 1, deadline) == KEEL_TLS_WANT_READ,
            "client read_step digests HelloRequest and waits for ServerHello");

    /* Direct write_step and kova_http_step_send_parts must deterministically
     * report WANT_READ and KEEL_REACTOR_READ while renegotiation awaits ServerHello. */
    require(keel_tls_write_step(tls, head, (int64_t)head_len, deadline) == KEEL_TLS_WANT_READ,
            "keel_tls_write_step returns KEEL_TLS_WANT_READ during TLS 1.2 renegotiation");

    int64_t step_sent = 0;
    int64_t out_fd = -1;
    uint32_t out_events = 0;
    uint64_t out_deadline = 1;
    const int64_t r1 = kova_http_step_send_parts(wire, head, (int64_t)head_len,
                                                 body, (int64_t)body_len,
                                                 &step_sent, 0, &out_fd, &out_events, &out_deadline);
    require(r1 == -2, "kova_http_step_send_parts yields SOCKET_PENDING on TLS WANT_READ");
    require(out_fd == client_fd && out_events == KEEL_REACTOR_READ,
            "kova_http_step_send_parts maps TLS_WANT_READ to KEEL_REACTOR_READ");
    require(step_sent == 0 && out_deadline > 1,
            "kova_http_step_send_parts preserves zero progress and writes deadline on WANT_READ");

    /* Release server to complete renegotiation; client wakes on KEEL_REACTOR_READ
     * and finishes sending the complete head + body without duplication. */
    tls_send_gate_signal(&release_gate);
    require(keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)out_fd, out_events,
                                 NULL, out_deadline) == KEEL_IO_OK,
            "client reactor wait on KEEL_REACTOR_READ wakes when ServerHello arrives");

    int64_t sent = -2;
    for (;;) {
        sent = kova_http_step_send_parts(wire, head, (int64_t)head_len,
                                         body, (int64_t)body_len,
                                         &step_sent, out_deadline, &out_fd, &out_events, &out_deadline);
        if (sent != -2) break;
        require(out_fd == client_fd &&
                (out_events == KEEL_REACTOR_READ || out_events == KEEL_REACTOR_WRITE),
                "renegotiation resume reports valid reactor event");
        require(keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)out_fd, out_events,
                                     NULL, out_deadline) == KEEL_IO_OK,
                "reactor wait succeeds while completing renegotiated write");
    }
    require(sent == expected_total && step_sent == expected_total,
            "kova_http_step_send_parts delivers full payload after WANT_READ resume");

    join_worker(&worker);
    keel_http_wire_destroy(wire);
    tls_send_gate_destroy(&hello_sent_gate);
    tls_send_gate_destroy(&release_gate);
    close_peers(&peers);
    test_ossl_unload(&ossl);
}
#endif

static void test_https_send_empty_parts(const certs_t* certs) {
    const char expected[] = "bodyhead";
    peers_t peers = open_peers();
    const uint64_t deadline = keel_monotonic_now_ns() + happy_path_deadline;
    https_send_server_t server = {
        .fd = &peers.server,
        .certs = certs,
        .deadline = deadline,
        .expected_total = sizeof(expected) - 1,
        .read_chunk = 32,
        .initial_delay_us = 0,
        .step_delay_us = 0,
        .stall_only = false,
        .expected_head = expected,
        .expected_head_len = sizeof(expected) - 1,
        .expected_fill = 0,
        .release_gate = NULL,
    };
    worker_t worker;
    start_worker(&worker, serve_https_send_test, &server);

    const int64_t tls = keel_tls_connect_fd(peers.client, "localhost", certs->ca, deadline);
    require(tls > 0, "verified TLS client handshake for empty-parts test");
    const int64_t wire = open_wire(&peers.client, tls);
    keel_http_wire_timeouts(wire, happy_path_deadline, happy_path_deadline);

    int64_t step_sent = 0;
    int64_t out_fd = -1;
    uint32_t out_events = 0;
    uint64_t out_deadline = 0;
    require(keel_http_wire_send_parts(wire, NULL, 0, NULL, 0) == 0,
            "TLS send with null empty head and body returns 0");
    require(keel_http_wire_send_parts(wire, "", 0, "", 0) == 0,
            "TLS send with empty head and body returns 0");
    require(kova_http_step_send_parts(wire, NULL, 0, NULL, 0,
                                      &step_sent, 0, &out_fd, &out_events, &out_deadline) == 0,
            "TLS step send with empty head and body returns 0");
    require(keel_http_wire_send_parts(wire, NULL, 0, "body", 4) == 4,
            "TLS send with empty head returns body length");
    require(keel_http_wire_send_parts(wire, "head", 4, NULL, 0) == 4,
            "TLS send with empty body returns head length");

    join_worker(&worker);
    keel_http_wire_destroy(wire);
    close_peers(&peers);
}

static void test_relative_tls_paths(void) {
    const certs_t relative = { .ca = "ca.pem", .cert = "server.pem", .key = "server.key" };
    char original[PATH_CAPACITY];
    char empty[PATH_CAPACITY];
    scratch_path(empty, sizeof(empty), "empty");
#ifdef _WIN32
    DWORD length = GetCurrentDirectoryA(sizeof(original), original);
    require(length > 0 && length < sizeof(original), "save current directory");
    require(CreateDirectoryA(empty, NULL), "create empty TLS directory");
    require(SetCurrentDirectoryA(scratch_dir), "enter TLS credential directory");
#else
    require(getcwd(original, sizeof(original)) != NULL, "save current directory");
    require(mkdir(empty, 0700) == 0, "create empty TLS directory");
    require(chdir(scratch_dir) == 0, "enter TLS credential directory");
#endif
    test_https(&relative, "localhost", relative.ca, true);

#ifdef _WIN32
    require(SetCurrentDirectoryA("empty"), "enter empty TLS directory");
#else
    require(chdir("empty") == 0, "enter empty TLS directory");
#endif
    peers_t peers = open_peers();
    const uint64_t deadline = keel_monotonic_now_ns() + second;
    const int64_t server = keel_tls_accept_fd(peers.server, relative.cert, relative.key, deadline);
    const int64_t client = keel_tls_connect_fd(peers.client, "localhost", relative.ca,
                                               keel_monotonic_now_ns() + happy_path_deadline);
    close_peers(&peers);
#ifdef _WIN32
    require(SetCurrentDirectoryA(original), "restore current directory");
#else
    require(chdir(original) == 0, "restore current directory");
#endif
    require(server == KEEL_TLS_BAD_CONFIG, "relative cert and key are resolved in the current directory");
    require(client == KEEL_TLS_BAD_CONFIG, "relative CA is resolved in the current directory");
}

static const char managed_reply[] = "HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n";

typedef struct {
    int64_t stop;
    int64_t listener;
    const certs_t* certs;
    uint64_t deadline;
} managed_https_server_t;

static void serve_managed_https(void* arg) {
    const managed_https_server_t* server = arg;
    const int64_t peer = accept_peer(server->stop, server->listener);
    const int64_t tls = keel_tls_accept_fd(keel_http_peer_fd(peer), server->certs->cert,
                                           server->certs->key, server->deadline);
    if (tls <= 0) keel_http_peer_close(peer);
    require(tls > 0, "managed TLS handshake");
    const int64_t wire = open_managed_wire(peer, tls);
    expect_frame(wire, fixed, 0);
    require(keel_http_wire_claim(wire) == 1, "admit TLS request");
    send_frame(wire, managed_reply);
    /* Shutdown can race completion and prevent the next idle read. */
    if (keel_http_wire_complete(wire)) expect_frame(wire, "", 0);
    keel_http_wire_destroy(wire);
}


typedef struct {
    int64_t* fd;
    const certs_t* certs;
    uint64_t deadline;
    const char* response;
    bool clean_close;
} https_close_server_t;

static void serve_https_close_delimited(void* arg) {
    const https_close_server_t* server = arg;
    const int64_t tls = keel_tls_accept_fd(*server->fd, server->certs->cert, server->certs->key, server->deadline);
    require(tls > 0, "TLS close-delimited server handshake");
    *server->fd = -1;
    const int64_t len = (int64_t)strlen(server->response);
    require(keel_tls_write(tls, server->response, len, server->deadline) == len,
            "write TLS close-delimited response");
    if (server->clean_close) {
        require(keel_tls_close(tls, server->deadline) == KEEL_TLS_OK,
                "send TLS close_notify for close-delimited response");
    } else {
        /* Expired deadline skips SSL_shutdown and closes TCP without close_notify. */
        (void)keel_tls_close(tls, 1);
    }
}

static void test_https_close_delimited(const certs_t* certs, bool clean_close) {
    const char response[] = "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nConnection: close\r\n\r\ntls close body";
    peers_t peers = open_peers();
    const uint64_t deadline = keel_monotonic_now_ns() + happy_path_deadline;
    https_close_server_t server = { &peers.server, certs, deadline, response, clean_close };
    worker_t worker;
    start_worker(&worker, serve_https_close_delimited, &server);

    const int64_t tls = keel_tls_connect_fd(peers.client, "localhost", certs->ca, deadline);
    require(tls > 0, "verified TLS client handshake for close-delimited test");
    const int64_t wire = open_wire(&peers.client, tls);
    if (clean_close) {
        expect_frame(wire, response, 1);
        require(keel_http_wire_buffer_capacity(wire) == 0, "clean TLS close-delimited response releases buffer");
    } else {
        require(!receive_frame(wire, max_frame, 1), "reject TLS close-delimited response without close_notify");
        require(keel_http_wire_error(wire) == KEEL_HTTP_IO_FAILED,
                "abnormal TLS close without close_notify reports IO_FAILED");
        require(keel_http_wire_buffer_capacity(wire) == 0, "abnormal TLS close releases buffer");
    }
    keel_http_wire_destroy(wire);
    join_worker(&worker);
    close_peers(&peers);
}

static void test_idle_https_shutdown(const certs_t* certs) {
    const int64_t stop = open_shutdown();
    const int64_t listener = open_socket(keel_tcp_listen_loopback(0));
    int64_t socket = open_socket(keel_tcp_connect_loopback(keel_tcp_local_port(listener)));
    const uint64_t deadline = keel_monotonic_now_ns() + happy_path_deadline;
    managed_https_server_t server = {stop, listener, certs, deadline};
    worker_t worker;
    start_worker(&worker, serve_managed_https, &server);

    const int64_t tls = keel_tls_connect_fd(socket, "localhost", certs->ca, deadline);
    require(tls > 0, "verified handshake for managed TLS");
    const int64_t client = open_wire(&socket, tls);
    send_frame(client, fixed);
    expect_frame(client, managed_reply, 1);
    keel_http_shutdown_signal(stop, (int64_t)deadline);
    expect_frame(client, "", 1); /* TLS read returns clean EOF only on close_notify. */
    join_worker(&worker);
    require(keel_http_shutdown_wait(stop) == 0, "drain managed TLS");
    require(keel_http_shutdown_active(stop) == 0, "no active TLS requests");
    keel_http_wire_destroy(client);
    keel_tcp_close(listener);
    keel_http_shutdown_close(stop);
}

typedef struct {
    int64_t fd;
    int64_t config;
    uint64_t deadline;
    int64_t stream;
} prepared_accept_t;

static void accept_prepared(void* arg) {
    prepared_accept_t* accept = arg;
    accept->stream = keel_tls_accept_config(accept->fd, accept->config, accept->deadline);
}

static void expect_alpn(int64_t stream) {
    char protocol[2];
    require(keel_tls_selected_alpn(stream, NULL, 0) == sizeof(protocol), "query negotiated ALPN size");
    require(keel_tls_selected_alpn(stream, protocol, sizeof(protocol)) == sizeof(protocol) &&
            memcmp(protocol, "h2", sizeof(protocol)) == 0, "negotiate server-preferred ALPN");
}

static void test_prepared_alpn(const certs_t* certs) {
    const int64_t alpn = keel_bytes_create_owned(9);
    require(alpn > 0, "allocate ALPN offer");
    memcpy(keel_bytes_data(alpn), "\x02" "h2", 3);
    keel_bytes_commit(alpn, 3);
    const int64_t server = keel_tls_server_config_create(certs->cert, certs->key, NULL,
                                                         KEEL_TLS_VERSION_1_3, alpn);
    require(server > 0, "prepare h2-only server");
    memcpy(keel_bytes_data(alpn), "\x08" "http/1.1", 9);
    keel_bytes_commit(alpn, 9);

    for (int offer = 0; offer <= 1; ++offer) {
        const int64_t client = keel_tls_client_config_create("localhost", certs->ca, NULL, NULL,
                                                             KEEL_TLS_VERSION_1_3, offer ? alpn : 0);
        require(client > 0, "prepare client for ALPN handshake");
        peers_t peers = open_peers();
        const uint64_t deadline = keel_monotonic_now_ns() + happy_path_deadline;
        prepared_accept_t accept = { peers.server, server, deadline, 0 };
        worker_t worker;
        start_worker(&worker, accept_prepared, &accept);
        const int64_t stream = keel_tls_connect_config(peers.client, client, deadline);
        join_worker(&worker);
        if (offer) {
            require(stream == KEEL_TLS_HANDSHAKE_FAILED && accept.stream == KEEL_TLS_HANDSHAKE_FAILED,
                    "reject disjoint ALPN offers");
        } else {
            require(stream > 0 && accept.stream > 0, "handshake without a client ALPN offer");
            require(keel_tls_selected_alpn(stream, NULL, 0) == 0 &&
                    keel_tls_selected_alpn(accept.stream, NULL, 0) == 0, "report absent ALPN selection");
            /* Drain the TLS 1.3 session tickets before closing the client. */
            char payload = 0;
            require(keel_tls_write(accept.stream, "x", 1, deadline) == 1 &&
                    keel_tls_read(stream, &payload, 1, deadline) == 1 && payload == 'x',
                    "exchange application data without negotiated ALPN");
            require(keel_tls_close(stream, deadline) == KEEL_TLS_OK, "shut down client without ALPN");
            require(keel_tls_close(accept.stream, deadline) == KEEL_TLS_OK, "shut down server without ALPN");
            peers.client = -1;
            peers.server = -1;
        }
        close_peers(&peers);
        keel_tls_config_release(client);
    }
    keel_bytes_destroy(alpn);
    keel_tls_config_release(server);
}

static void test_prepared_tls(const certs_t* certs) {
    const char protocols[] = "\x02" "h2" "\x08" "http/1.1";
    const char offered[] = "\x08" "http/1.1" "\x02" "h2";
    const int64_t alpn = keel_bytes_create_owned(sizeof(protocols) - 1);
    require(alpn > 0, "allocate ALPN list");
    memcpy(keel_bytes_data(alpn), protocols, sizeof(protocols) - 1);
    keel_bytes_commit(alpn, sizeof(protocols) - 2);
    require(keel_tls_server_config_create(certs->cert, certs->key, NULL, KEEL_TLS_VERSION_1_3,
                                           alpn) == KEEL_TLS_BAD_CONFIG, "reject truncated ALPN list");
    keel_bytes_commit(alpn, sizeof(protocols) - 1);

    char parked_key[PATH_CAPACITY];
    scratch_path(parked_key, sizeof(parked_key), "retry.key");
    require(rename(certs->key, parked_key) == 0, "hide key for failed config construction");
    const int64_t missing_key = keel_tls_server_config_create(certs->cert, certs->key, NULL,
                                                               KEEL_TLS_VERSION_1_3, alpn);
    require(rename(parked_key, certs->key) == 0, "restore key for config retry");
    require(missing_key == KEEL_TLS_BAD_CONFIG, "reject missing private key after loading certificate");

    const int64_t server = keel_tls_server_config_create(certs->cert, certs->key, NULL,
                                                          KEEL_TLS_VERSION_1_3, alpn);
    require(server > 0, "retry server config after restoring its key");
    memcpy(keel_bytes_data(alpn), offered, sizeof(offered) - 1);
    const int64_t client = keel_tls_client_config_create("localhost", certs->ca, NULL, NULL,
                                                          KEEL_TLS_VERSION_1_3, alpn);
    require(client > 0, "prepare verified client config");
    keel_bytes_destroy(alpn);
    require(remove(certs->cert) == 0 && remove(certs->key) == 0 && remove(certs->ca) == 0,
            "unlink credentials and trust fixture before opening connections");
    require(keel_tls_server_config_create(certs->cert, certs->key, NULL, KEEL_TLS_VERSION_1_3, 0)
                == KEEL_TLS_BAD_CONFIG,
            "fresh server config still requires credentials");
    require(keel_tls_client_config_create("localhost", certs->ca, NULL, NULL, KEEL_TLS_VERSION_1_3, 0)
                == KEEL_TLS_BAD_CONFIG,
            "fresh verified client config still requires its CA");

    const int64_t listener = open_socket(keel_tcp_listen_loopback(0));
    const int64_t port = keel_tcp_local_port(listener);
    keel_tls_config_retain(server);
    keel_tls_config_release(server);
    for (int connection = 0; connection < 3; ++connection) {
        const int64_t fd = open_socket(keel_tcp_connect_loopback(port));
        const uint64_t deadline = keel_monotonic_now_ns() + happy_path_deadline;
        prepared_accept_t accept = { open_socket(keel_tcp_accept(listener)), server, deadline, 0 };
        worker_t worker;
        start_worker(&worker, accept_prepared, &accept);
        int64_t stream = keel_tls_connect_config(fd, client, deadline);
        join_worker(&worker);
        require(stream > 0 && accept.stream > 0, "handshake using prepared TLS contexts");
        require(keel_tls_session_reused(stream) == (connection != 0) &&
                keel_tls_session_reused(accept.stream) == (connection != 0), "resume the TLS 1.3 session");
        if (connection == 2) {
            keel_tls_config_release(server);
            keel_tls_config_release(client);
        }
        expect_alpn(stream);
        expect_alpn(accept.stream);
        /* Reading an application record processes the preceding TLS 1.3 tickets. */
        char payload = 0;
        require(keel_tls_write(accept.stream, "x", 1, deadline) == 1 &&
                keel_tls_read(stream, &payload, 1, deadline) == 1 && payload == 'x',
                "exchange application data after handshake and process session tickets");
        require(keel_tls_close(stream, deadline) == KEEL_TLS_OK, "shut down prepared client");
        require(keel_tls_close(accept.stream, deadline) == KEEL_TLS_OK, "shut down prepared server");
    }
    keel_tcp_close(listener);
}


static void test_https_moving_write_buffer(const certs_t* certs) {
    const char head[] = "MOVE-BUF:";
    const size_t head_len = sizeof(head) - 1;
    const size_t body_size = 256 * 1024;
    const size_t total = head_len + body_size;
    char* payload = malloc(total);
    require(payload != NULL, "allocate moving-buffer TLS payload");
    memcpy(payload, head, head_len);
    memset(payload + head_len, 'm', body_size);

    tls_send_gate_t release_gate;
    tls_send_gate_init(&release_gate);
    peers_t peers = open_peers();
    set_socket_buffer(peers.client, SO_SNDBUF, 16384);
    set_socket_buffer(peers.server, SO_RCVBUF, 16384);
    const uint64_t deadline = keel_monotonic_now_ns() + happy_path_deadline;
    https_send_server_t server = {
        .fd = &peers.server,
        .certs = certs,
        .deadline = deadline,
        .expected_total = total,
        .read_chunk = 32768,
        .initial_delay_us = 0,
        .step_delay_us = 0,
        .stall_only = false,
        .expected_head = head,
        .expected_head_len = head_len,
        .expected_fill = 'm',
        .release_gate = &release_gate,
    };
    worker_t worker;
    start_worker(&worker, serve_https_send_test, &server);

    const int64_t tls_fd = peers.client;
    const int64_t tls = keel_tls_connect_fd(peers.client, "localhost", certs->ca, deadline);
    require(tls > 0, "moving-buffer TLS handshake succeeds");
    peers.client = -1;

    size_t sent = 0;
    bool moved_after_want_write = false;
    char* current_buf = malloc(total);
    require(current_buf != NULL, "allocate initial write buffer");
    memcpy(current_buf, payload, total);
    size_t current_len = total;

    while (sent < total) {
        const int64_t n = keel_tls_write_step(tls, current_buf, (int64_t)current_len, deadline);
        if (n > 0) {
            sent += (size_t)n;
            if (sent < total) {
                current_len = total - sent;
                memmove(current_buf, payload + sent, current_len);
            }
            continue;
        }
        require(n == KEEL_TLS_WANT_WRITE || n == KEEL_TLS_WANT_READ,
                "moving-buffer keel_tls_write_step returns waitable status");
        if (n == KEEL_TLS_WANT_WRITE && !moved_after_want_write) {
            /* Relocate the pending write slice to a fresh heap address and poison/free the old buffer. */
            char* relocated = malloc(current_len);
            require(relocated != NULL, "allocate relocated write buffer");
            memcpy(relocated, current_buf, current_len);
            memset(current_buf, 0xA5, current_len);
            free(current_buf);
            current_buf = relocated;
            moved_after_want_write = true;
            tls_send_gate_signal(&release_gate);
        }
        const unsigned ev = (n == KEEL_TLS_WANT_READ) ? KEEL_REACTOR_READ : KEEL_REACTOR_WRITE;
        require(keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)tls_fd, ev,
                                     NULL, deadline) == KEEL_IO_OK,
                "reactor wait succeeds for moving-buffer keel_tls_write_step");
    }
    require(moved_after_want_write, "moving-buffer test observed KEEL_TLS_WANT_WRITE and relocated buffer");
    join_worker(&worker);
    (void)keel_tls_close(tls, deadline);
    tls_send_gate_destroy(&release_gate);
    close_peers(&peers);
    free(current_buf);
    free(payload);
}

typedef struct {
    int64_t* fd;
    const char* cert;
    const char* key;
    uint64_t deadline;
    bool expect_ok;
} simple_tls_accept_t;

static void simple_tls_accept_run(void* arg) {
    simple_tls_accept_t* s = (simple_tls_accept_t*)arg;
    const int64_t fd = *s->fd;
    const int64_t tls = keel_tls_accept_fd(fd, s->cert, s->key, s->deadline);
    if (s->expect_ok) {
        require(tls > 0, "multi-host TLS server accept succeeds");
        *s->fd = -1;
        char buf[16];
        const int64_t n = keel_tls_read(tls, buf, sizeof(buf), s->deadline);
        require(n == 4 && memcmp(buf, "ping", 4) == 0, "multi-host TLS server reads ping");
        require(keel_tls_write(tls, "pong", 4, s->deadline) == 4, "multi-host TLS server writes pong");
        require(keel_tls_close(tls, s->deadline) == KEEL_TLS_OK, "multi-host TLS server close");
    } else if (tls > 0) {
        *s->fd = -1;
        (void)keel_tls_close(tls, s->deadline);
    }
}

static void test_https_default_trust_cache_multi_host_isolation(const certs_t* certs) {
    const char* cli = "openssl";
#ifdef __APPLE__
    const char* candidates[] = {
        "/opt/homebrew/opt/openssl@3/bin/openssl",
        "/usr/local/opt/openssl@3/bin/openssl"
    };
    for (size_t i = 0; i < sizeof(candidates) / sizeof(candidates[0]); ++i) {
        if (access(candidates[i], F_OK) == 0) {
            cli = candidates[i];
            break;
        }
    }
#endif
    char ext_path[PATH_CAPACITY];
    scratch_path(ext_path, sizeof(ext_path), "multi.ext");
    FILE* ext = fopen(ext_path, "w");
    require(ext != NULL, "open multi-host server ext");
    require(fputs("basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
                  "extendedKeyUsage=serverAuth\nsubjectAltName=DNS:*.multi.test\n", ext) != EOF &&
            fclose(ext) == 0, "write multi-host server ext");
    run_openssl(cli, "req -new -newkey rsa:2048 -nodes -subj /CN=multi.test",
                (const openssl_file_t[]){{"-keyout", "multi.key"}, {"-out", "multi.csr"}, {0}});
    run_openssl(cli, "x509 -req -set_serial 2 -days 1",
                (const openssl_file_t[]){{"-in", "multi.csr"}, {"-CA", "ca.pem"},
                                         {"-CAkey", "ca.key"}, {"-extfile", "multi.ext"},
                                         {"-out", "multi.pem"}, {0}});
    char multi_cert[PATH_CAPACITY];
    char multi_key[PATH_CAPACITY];
    scratch_path(multi_cert, sizeof(multi_cert), "multi.pem");
    scratch_path(multi_key, sizeof(multi_key), "multi.key");

    const char* prev_cert_file = getenv("SSL_CERT_FILE");
    const char* prev_cert_dir = getenv("SSL_CERT_DIR");
    char saved_cert_file[PATH_CAPACITY] = {0};
    char saved_cert_dir[PATH_CAPACITY] = {0};
    const bool had_cert_file = prev_cert_file != NULL;
    const bool had_cert_dir = prev_cert_dir != NULL;
    if (had_cert_file) snprintf(saved_cert_file, sizeof(saved_cert_file), "%s", prev_cert_file);
    if (had_cert_dir) snprintf(saved_cert_dir, sizeof(saved_cert_dir), "%s", prev_cert_dir);

#ifdef _WIN32
    require(_putenv_s("SSL_CERT_FILE", certs->ca) == 0, "set SSL_CERT_FILE");
    require(_putenv_s("SSL_CERT_DIR", "") == 0, "clear SSL_CERT_DIR");
#else
    require(setenv("SSL_CERT_FILE", certs->ca, 1) == 0, "set SSL_CERT_FILE");
    require(unsetenv("SSL_CERT_DIR") == 0, "unset SSL_CERT_DIR");
#endif

    const uint64_t deadline = keel_monotonic_now_ns() + happy_path_deadline;
    /* Connect to 20 distinct hostnames (> TLS_CACHE_CAPACITY=16) using default trust (ca_file == NULL). */
    for (int i = 0; i < 20; ++i) {
        char host[64];
        snprintf(host, sizeof(host), "h%d.multi.test", i);
        peers_t peers = open_peers();
        simple_tls_accept_t srv = {
            .fd = &peers.server,
            .cert = multi_cert,
            .key = multi_key,
            .deadline = deadline,
            .expect_ok = true,
        };
        worker_t worker;
        start_worker(&worker, simple_tls_accept_run, &srv);
        const int64_t tls = keel_tls_connect_fd(peers.client, host, NULL, deadline);
        require(tls > 0, "multi-host default-trust TLS handshake succeeds");
        peers.client = -1;
        require(keel_tls_session_reused(tls) == 0,
                "distinct hostnames must not share TLS session tickets");
        require(keel_tls_write(tls, "ping", 4, deadline) == 4, "multi-host TLS write ping");
        char reply[16] = {0};
        require(keel_tls_read(tls, reply, sizeof(reply), deadline) == 4 &&
                memcmp(reply, "pong", 4) == 0, "multi-host TLS read pong");
        require(keel_tls_close(tls, deadline) == KEEL_TLS_OK, "multi-host TLS client close");
        join_worker(&worker);
        close_peers(&peers);
    }

    /* Hostname mismatch must still be rejected with KEEL_TLS_VERIFICATION_FAILED. */
    {
        peers_t peers = open_peers();
        simple_tls_accept_t srv = {
            .fd = &peers.server,
            .cert = multi_cert,
            .key = multi_key,
            .deadline = deadline,
            .expect_ok = false,
        };
        worker_t worker;
        start_worker(&worker, simple_tls_accept_run, &srv);
        const int64_t tls = keel_tls_connect_fd(peers.client, "wrong.other.test", NULL, deadline);
        require(tls == KEEL_TLS_VERIFICATION_FAILED,
                "mismatched hostname must fail verification with cached default trust store");
        join_worker(&worker);
        close_peers(&peers);
    }

#ifdef _WIN32
    require(_putenv_s("SSL_CERT_FILE", had_cert_file ? saved_cert_file : "") == 0, "restore SSL_CERT_FILE");
    require(_putenv_s("SSL_CERT_DIR", had_cert_dir ? saved_cert_dir : "") == 0, "restore SSL_CERT_DIR");
#else
    if (had_cert_file) require(setenv("SSL_CERT_FILE", saved_cert_file, 1) == 0, "restore SSL_CERT_FILE");
    else require(unsetenv("SSL_CERT_FILE") == 0, "restore unset SSL_CERT_FILE");
    if (had_cert_dir) require(setenv("SSL_CERT_DIR", saved_cert_dir, 1) == 0, "restore SSL_CERT_DIR");
    else require(unsetenv("SSL_CERT_DIR") == 0, "restore unset SSL_CERT_DIR");
#endif
}

#if !defined(_WIN32)
static size_t capture_tls_timeout_stderr(const certs_t* certs, char* out, size_t out_cap) {
    tls_send_gate_t release_gate;
    tls_send_gate_init(&release_gate);
    peers_t peers = open_peers();
    const uint64_t handshake_deadline = keel_monotonic_now_ns() + happy_path_deadline;
    https_send_server_t server = {
        .fd = &peers.server,
        .certs = certs,
        .deadline = handshake_deadline,
        .stall_only = true,
        .release_gate = &release_gate,
    };
    worker_t worker;
    start_worker(&worker, serve_https_send_test, &server);

    const int64_t tls = keel_tls_connect_fd(peers.client, "localhost", certs->ca, handshake_deadline);
    require(tls > 0, "timeout-debug TLS handshake succeeds");
    peers.client = -1;

    int pipe_fds[2];
    require(pipe(pipe_fds) == 0, "create stderr capture pipe");
    fflush(stderr);
    int saved_stderr = dup(STDERR_FILENO);
    require(saved_stderr >= 0, "save stderr fd");
    require(dup2(pipe_fds[1], STDERR_FILENO) >= 0, "redirect stderr to capture pipe");
    close(pipe_fds[1]);

    char buf[64];
    const uint64_t short_deadline = keel_monotonic_now_ns() + UINT64_C(30) * 1000000ULL;
    const int64_t rc = keel_tls_read(tls, buf, (int64_t)sizeof(buf), short_deadline);
    fflush(stderr);

    require(dup2(saved_stderr, STDERR_FILENO) >= 0, "restore stderr fd");
    close(saved_stderr);

    size_t total = 0;
    while (total + 1 < out_cap) {
        ssize_t n = read(pipe_fds[0], out + total, out_cap - 1 - total);
        if (n < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (n == 0) break;
        total += (size_t)n;
    }
    out[total] = '\0';
    close(pipe_fds[0]);

    require(rc == KEEL_TLS_TIMED_OUT, "stalled TLS read hits KEEL_TLS_TIMED_OUT");
    tls_send_gate_signal(&release_gate);
    join_worker(&worker);
    (void)keel_tls_close(tls, 1);
    tls_send_gate_destroy(&release_gate);
    close_peers(&peers);
    return total;
}

static void test_https_timeout_debug_logging_dynamic(const certs_t* certs) {
    char captured[1024];

    /* 1. Unset: timeout slow path must stay silent on stderr. */
    require(unsetenv("KOVA_TLS_DEBUG_TIMEOUT") == 0, "unset KOVA_TLS_DEBUG_TIMEOUT");
    size_t n_unset = capture_tls_timeout_stderr(certs, captured, sizeof(captured));
    require(n_unset == 0 && captured[0] == '\0',
            "TLS timeout must not log to stderr when KOVA_TLS_DEBUG_TIMEOUT is unset");

    /* 2. Dynamically set in the same process: timeout slow path must emit full diagnostic line. */
    require(setenv("KOVA_TLS_DEBUG_TIMEOUT", "1", 1) == 0, "set KOVA_TLS_DEBUG_TIMEOUT=1");
    size_t n_set = capture_tls_timeout_stderr(certs, captured, sizeof(captured));
    require(n_set > 0, "TLS timeout must log diagnostic line when KOVA_TLS_DEBUG_TIMEOUT=1");
    require(strstr(captured, "TLS timeout (input != NULL=false length=64 last_ssl_error=") != NULL,
            "TLS timeout diagnostic must include input/length/last_ssl_error fields");
    require(strstr(captured, "wait_iterations=") != NULL &&
            strstr(captured, "bio_eagain_count=") != NULL &&
            strstr(captured, "bio_partial_count=") != NULL,
            "TLS timeout diagnostic must include wait/bio counters");

    /* 3. Dynamically unset again: timeout slow path must return to silent. */
    require(unsetenv("KOVA_TLS_DEBUG_TIMEOUT") == 0, "re-unset KOVA_TLS_DEBUG_TIMEOUT");
    size_t n_reset = capture_tls_timeout_stderr(certs, captured, sizeof(captured));
    require(n_reset == 0 && captured[0] == '\0',
            "TLS timeout must be silent again after unsetting KOVA_TLS_DEBUG_TIMEOUT");
}
static volatile sig_atomic_t g_stdio_sigpipe_handler_hits = 0;

static void stdio_sigpipe_test_handler(int signo) {
    (void)signo;
    g_stdio_sigpipe_handler_hits++;
}

static void run_stdio_broken_pipe_child(int mode) {
    pid_t pid = fork();
    require(pid >= 0, "fork for stdio SIGPIPE test");
    if (pid == 0) {
        int fds[2];
        if (pipe(fds) != 0) _exit(11);
        close(fds[0]);
        if (dup2(fds[1], STDERR_FILENO) < 0) _exit(12);
        close(fds[1]);
        const char msg[] = "ping";
        if (mode == 0) {
            if (signal(SIGPIPE, SIG_IGN) == SIG_ERR) _exit(10);
            int64_t r1 = keel_stdio_transfer(2, (uintptr_t)msg, 4);
            int64_t r2 = keel_stdio_transfer(2, (uintptr_t)msg, 4);
            _exit((r1 == -1 && r2 == -1) ? 0 : 13);
        } else if (mode == 1) {
            if (signal(SIGPIPE, SIG_DFL) == SIG_ERR) _exit(10);
            int64_t r1 = keel_stdio_transfer(2, (uintptr_t)msg, 4);
            int64_t r2 = keel_stdio_transfer(2, (uintptr_t)msg, 4);
            _exit((r1 == -1 && r2 == -1) ? 0 : 14);
        } else if (mode == 2) {
            /* Same-process SIG_IGN -> SIG_DFL transition must NOT crash with SIGPIPE. */
            if (signal(SIGPIPE, SIG_IGN) == SIG_ERR) _exit(10);
            int64_t r1 = keel_stdio_transfer(2, (uintptr_t)msg, 4);
            if (r1 != -1) _exit(15);
            if (signal(SIGPIPE, SIG_DFL) == SIG_ERR) _exit(16);
            int64_t r2 = keel_stdio_transfer(2, (uintptr_t)msg, 4);
            int64_t r3 = keel_stdio_transfer(2, (uintptr_t)msg, 4);
            _exit((r2 == -1 && r3 == -1) ? 0 : 17);
        } else {
            /* Same-process SIG_IGN -> custom handler transition must NOT invoke handler. */
            g_stdio_sigpipe_handler_hits = 0;
            if (signal(SIGPIPE, SIG_IGN) == SIG_ERR) _exit(10);
            int64_t r1 = keel_stdio_transfer(2, (uintptr_t)msg, 4);
            if (r1 != -1) _exit(18);
            struct sigaction sa;
            memset(&sa, 0, sizeof(sa));
            sa.sa_handler = stdio_sigpipe_test_handler;
            sigemptyset(&sa.sa_mask);
            if (sigaction(SIGPIPE, &sa, NULL) != 0) _exit(19);
            int64_t r2 = keel_stdio_transfer(2, (uintptr_t)msg, 4);
            _exit((r2 == -1 && g_stdio_sigpipe_handler_hits == 0) ? 0 : 20);
        }
    }
    int status = 0;
    require(waitpid(pid, &status, 0) == pid, "waitpid for stdio SIGPIPE test");
    require(WIFEXITED(status) && WEXITSTATUS(status) == 0,
            "stdio SIGPIPE child must exit cleanly without signal termination");
}

static void test_stdio_sigpipe_fast_path_and_dfl(void) {
    run_stdio_broken_pipe_child(0);
    run_stdio_broken_pipe_child(1);
    run_stdio_broken_pipe_child(2);
    run_stdio_broken_pipe_child(3);
}
#endif

int main(void) {
    require(keel_net_dns_burst_for_test() == 256, "complete all 256 queued DNS requests");
    test_writer_after_wire_destroy();
    test_pipelined(chunked);
    test_fragmented_pipeline();
    test_rejection();
    test_receive_binary_chunk();
    test_send_parts();
    test_send_binary_parts();
    test_known_byte_bounds();
    test_response_writer_large_body();
    test_wire_tail_aliases();
    test_idle_wire_borrows_no_buffer();
    test_oversized_body_grows_and_releases();
    test_timeout(false);
    test_timeout(true);
    test_keep_alive_idle_timeout();
    test_request_progress_timeout("GET / HTTP/1.1\r\nHost: localhost");
    test_request_progress_timeout("POST / HTTP/1.1\r\nHost: localhost\r\nContent-Length: 8\r\n\r\na");
    test_request_progress_timeout("POST / HTTP/1.1\r\nHost: localhost\r\nTransfer-Encoding: chunked\r\n\r\n8\r\na");
    test_streaming_body_progress(false, false, false);
    test_streaming_body_progress(true, false, false);
    test_streaming_body_progress(false, true, false);
    test_streaming_body_progress(false, true, true);
    test_drain_deadline();
    test_close_delimited_responses();
    test_stackless_close_delimited_scan_next();
    test_plain_step_send_no_progress_deadline();
    test_managed_wait_readable_shutdown();
#if !defined(_WIN32)
    test_stdio_sigpipe_fast_path_and_dfl();
#endif

    const char* disabled = getenv("KEEL_TLS_DISABLE");
    if (disabled && strcmp(disabled, "1") == 0) {
        require(keel_tls_backend_status() == KEEL_TLS_BACKEND_UNAVAILABLE, "TLS disabled by environment");
        puts("HTTPS skipped with KEEL_TLS_DISABLE=1");
    } else if (keel_tls_backend_status() == KEEL_TLS_OK) {
        certs_t certs;
        create_scratch();
        issue_certs(&certs);
        test_https(&certs, "localhost", certs.ca, true);
        test_https(&certs, "localhost", certs.other, false);
        test_https(&certs, "wrong.localhost", certs.ca, false);
#ifdef _WIN32
        require(_putenv_s("KOVA_TLS_DEBUG_TIMEOUT", "1") == 0,
                "enable TLS timeout diagnostics");
#else
        require(setenv("KOVA_TLS_DEBUG_TIMEOUT", "1", 1) == 0,
                "enable TLS timeout diagnostics");
#endif
        test_https_send_partial_write_refresh(&certs, false);
        test_https_send_partial_write_refresh(&certs, true);
#ifdef _WIN32
        require(_putenv_s("KOVA_TLS_DEBUG_TIMEOUT", "") == 0,
                "disable TLS timeout diagnostics");
#else
        require(unsetenv("KOVA_TLS_DEBUG_TIMEOUT") == 0,
                "disable TLS timeout diagnostics");
#endif
        test_https_send_stalled_timeout(&certs);
        test_https_step_send_backpressure_and_deadline(&certs);
#if !defined(KEEL_TLS_STATIC_AWS_LC)
        test_https_step_send_want_read(&certs);
#endif
        test_https_send_idle_disabled(&certs);
        test_https_send_empty_parts(&certs);
        test_https_close_delimited(&certs, true);
        test_https_close_delimited(&certs, false);
        test_idle_https_shutdown(&certs);
        test_relative_tls_paths();
        test_prepared_alpn(&certs);
        test_https_moving_write_buffer(&certs);
        test_https_default_trust_cache_multi_host_isolation(&certs);
#if !defined(_WIN32)
        test_https_timeout_debug_logging_dynamic(&certs);
#endif
        test_prepared_tls(&certs);
    } else {
        puts("HTTPS skipped because the dynamic OpenSSL 3 backend is unavailable");
    }
    puts("HTTP framing and deadline tests passed");
    return EXIT_SUCCESS;
}
