#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#elif !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif

#include "keel/runtime/rt_http_tls.h"
#include "keel/runtime/rt_tls_dyn.h"

#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
#include <process.h>
#include <windows.h>
#else
#include <errno.h>
#include <pthread.h>
#include <time.h>
#include <unistd.h>
#endif

/*
 * Assertion mapping from tests/test_rt_http_tls.cpp at 8f4419a4.
 *
 * - test_chunk_codec and the pipeline tests retain the codec checks and
 *   compare exact frames with coalesced and split reads.
 * - test_rejection -> reject_frame, with all ten inputs in source order.
 * - test_response_writer_bytes -> check_response, with all nine expected
 *   byte sequences and parse modes. test_response_writer_rejects and
 *   test_response_writer_large_body retain the status and count checks.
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

/* The rt_io.h and rt_internal.h include chains require C11. Use only their
 * scalar ABI declarations here, plus the response writer and tail symbols. */
int64_t keel_tcp_listen_loopback(int64_t port_hint);
int64_t keel_tcp_local_port(int64_t fd);
int64_t keel_tcp_connect_loopback(int64_t port);
int64_t keel_tcp_accept(int64_t listen_fd);
int64_t keel_tcp_send_str(int64_t fd, const char* text);
int64_t keel_tcp_send_bytes(int64_t fd, const char* data, int64_t len);
void keel_tcp_close(int64_t fd);
uint64_t keel_monotonic_now_ns(void);
int64_t keel_http_wire_send_response(int64_t handle, int64_t status, const char* reason,
                                    const char* content_type, const char* body,
                                    int32_t keep_alive, int32_t head_only,
                                    const char* extra_headers, const char* allow);
const char* keel_http_wire_tail(const char* text, int64_t start);

#define REQUEST_HEAD "POST / HTTP/1.1\r\nHost: localhost\r\n"
#define CHUNKED_REQUEST REQUEST_HEAD "Transfer-Encoding: Chunked\r\n\r\n" \
    "3;tag=\"a\\\"b\"\r\none\r\n03\r\ntwo\r\n0\r\nX-Trace: done\r\n\r\n"
#define FIXED_REQUEST REQUEST_HEAD "Content-Length: 3\r\n\r\nend"

static const char chunked[] = CHUNKED_REQUEST;
static const char fixed[] = FIXED_REQUEST;
static const char request_pipeline[] = CHUNKED_REQUEST FIXED_REQUEST;
static const uint64_t second = 1000000000;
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
    int32_t result;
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
    state->result = keel_http_wire_wait_readable(state->wire);
}

static void start_readiness_wait(worker_t* worker, readiness_t* state, int64_t wire) {
    state->wire = wire;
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
    sleep_us(20000);
}

static int32_t finish_readiness_wait(worker_t* worker, readiness_t* state) {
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
    keel_http_wire_timeouts(wire, second, second);
    return wire;
}

static int64_t open_managed_wire(int64_t peer, int64_t tls) {
    const int64_t wire = keel_http_wire_open_peer(peer, tls);
    require(wire > 0, "open managed HTTP wire");
    keel_http_wire_timeouts(wire, second, second);
    return wire;
}

static bool frame_equals(const char* raw, const char* expected) {
    const bool equal = raw && strcmp(raw, expected) == 0;
    /* Clean EOF is a borrowed empty string. Nonempty frames are owned. */
    if (raw && *raw) free((void*)raw);
    return equal;
}

static void expect_frame(int64_t wire, const char* expected, int32_t response) {
    const char* raw = keel_http_wire_recv(wire, max_frame, response);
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

static void test_chunk_codec(void) {
    char output[64];
    const char* input = strstr(chunked, "\r\n\r\n") + 4;
    require(keel_http_chunk_decode(input, (int64_t)strlen(input), output, sizeof(output)) == 6,
            "decode multiple chunks with extensions and trailers");
    require(memcmp(output, "onetwo", 6) == 0, "decoded chunk bytes");
    require(keel_http_chunk_encode("hello", 5, output, sizeof(output)) == 15 &&
                memcmp(output, "5\r\nhello\r\n0\r\n\r\n", 15) == 0, "encode a chunked body");
    require(keel_http_chunk_encode("", 0, output, sizeof(output)) == 5 &&
                memcmp(output, "0\r\n\r\n", 5) == 0, "encode an empty chunked body");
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
    require(!keel_http_wire_recv(wire, limit, 0), "reject invalid frame");
    require(keel_http_wire_error(wire) == expected, "specific framing error");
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
    REJECT(REQUEST_HEAD TE "\r\n1\r\n\0\r\n0\r\n\r\n", KEEL_HTTP_MALFORMED);
    REJECT(REQUEST_HEAD TE "\r\n0\r\n" CL "\r\n", KEEL_HTTP_MALFORMED);
    REJECT(REQUEST_HEAD TE "\r\n100001\r\n", KEEL_HTTP_TOO_LARGE);
    reject_frame(chunked, sizeof(chunked) - 1, KEEL_HTTP_TOO_LARGE, sizeof(chunked) - 2);
    REJECT(REQUEST_HEAD TE "\r\n0\r\n", KEEL_HTTP_INCOMPLETE);

#undef REJECT
#undef CL
#undef TE
}

static void check_response(const char* expected, int32_t parse_as, int64_t status, const char* reason,
                           const char* content_type, const char* body, int32_t keep_alive, int32_t head_only,
                           const char* extra, const char* allow) {
    peers_t peers = open_peers();
    const int64_t server = open_wire(&peers.server, 0);
    const int64_t client = open_wire(&peers.client, 0);
    const int64_t sent = keel_http_wire_send_response(server, status, reason, content_type, body,
                                                     keep_alive, head_only, extra, allow);
    require(sent == (int64_t)strlen(expected), "response writer byte count");
    expect_frame(client, expected, parse_as);
    keel_http_wire_destroy(client);
    keel_http_wire_destroy(server);
    close_peers(&peers);
}

static void test_response_writer_bytes(void) {
    check_response("HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 5\r\n"
                   "Connection: keep-alive\r\n\r\nhello",
                   1, 200, "OK", "text/plain", "hello", 1, 0, "", "");
    check_response("HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 5\r\n"
                   "Connection: close\r\n\r\nhello",
                   1, 200, "OK", "text/plain", "hello", 0, 0, "", "");
    /* HEAD advertises the same length and sends no body. */
    check_response("HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 5\r\n"
                   "Connection: keep-alive\r\n\r\n",
                   2, 200, "OK", "text/plain", "hello", 1, 1, "", "");
    check_response("HTTP/1.1 201 Created\r\nContent-Length: 0\r\nConnection: keep-alive\r\n\r\n",
                   1, 201, "Created", "", "", 1, 0, "", "");
    check_response("HTTP/1.1 204 No Content\r\nConnection: keep-alive\r\n\r\n",
                   1, 204, "No Content", "", "", 1, 0, "", "");
    check_response("HTTP/1.1 304 Not Modified\r\nConnection: keep-alive\r\n\r\n",
                   1, 304, "Not Modified", "", "", 1, 0, "", "");
    /* 205 frames an explicit zero length. */
    check_response("HTTP/1.1 205 Reset Content\r\nContent-Length: 0\r\nConnection: keep-alive\r\n\r\n",
                   1, 205, "Reset Content", "", "", 1, 0, "", "");
    check_response("HTTP/1.1 405 Method Not Allowed\r\nContent-Type: text/plain\r\nContent-Length: 0\r\n"
                   "X-Trace: abc\r\nAllow: GET, POST\r\nConnection: keep-alive\r\n\r\n",
                   1, 405, "Method Not Allowed", "text/plain", "", 1, 0, "X-Trace: abc\r\n", "GET, POST");
    check_response("HTTP/1.1 200 \r\nContent-Length: 0\r\nConnection: keep-alive\r\n\r\n",
                   1, 200, NULL, NULL, NULL, 1, 0, NULL, NULL);
}

static int64_t send_response(int64_t wire, int64_t status, const char* reason, const char* content_type,
                             const char* body, const char* extra, const char* allow) {
    return keel_http_wire_send_response(wire, status, reason, content_type, body, 1, 0, extra, allow);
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

static void test_response_writer_rejects(void) {
    peers_t peers = open_peers();
    const int64_t server = open_wire(&peers.server, 0);
    require(send_response(server, 200, "OK", "text/plain\r\nX-Evil: 1", "", "", "") == KEEL_HTTP_MALFORMED,
            "reject CRLF in content type");
    require(send_response(server, 200, "OK", "text/plain", "", "", "GET\r\nX-Evil: 1") == KEEL_HTTP_MALFORMED,
            "reject CRLF in Allow");
    require(send_response(server, 200, "OK", "text/plain", "", "X-Trace: 1\n", "") == KEEL_HTTP_MALFORMED,
            "reject bare LF in extra headers");
    require(send_response(server, 200, "OK", "text/plain", "", "X-Trace: 1", "") == KEEL_HTTP_MALFORMED,
            "reject unterminated extra headers");
    require(send_response(server, 200, "OK", "text/plain", "", "X-Trace: 1\rX-Evil: 2\r\n", "") == KEEL_HTTP_MALFORMED,
            "reject a bare CR inside extra headers");
    require(send_response(server, 200, "OK", "text/plain", "", "X-Trace: 1\r\n\r\n", "") == KEEL_HTTP_MALFORMED,
            "reject an empty extra-header line");
    require(send_response(server, 200, "OK", "text/plain", "", "\r\nX-Trace: 1\r\n", "") == KEEL_HTTP_MALFORMED,
            "reject a leading empty extra-header line");
    require(send_response(server, 200, "OK", "text/plain", "", "MissingColon\r\n", "") == KEEL_HTTP_MALFORMED,
            "reject an extra-header line without a colon");
    require(send_response(server, 200, "OK", "text/plain", "", ": value\r\n", "") == KEEL_HTTP_MALFORMED,
            "reject an empty extra-header name");
    require(send_response(server, 200, "OK", "text/plain", "", "Bad Name: value\r\n", "") == KEEL_HTTP_MALFORMED,
            "reject whitespace in an extra-header name");
    require(send_response(server, 200, "OK", "text/plain", "", "X-Trace: 1\r\nX-Other: 2\r\n", "") > 0,
            "accept well-formed extra headers");
    require(send_response(server, 99, "OK", "", "", "", "") == KEEL_HTTP_MALFORMED, "reject low status");
    require(send_response(server, 600, "OK", "", "", "", "") == KEEL_HTTP_MALFORMED, "reject high status");
    require(send_response(server, 204, "No Content", "", "body", "", "") == KEEL_HTTP_MALFORMED,
            "reject body on no-content status");
    char* oversized = make_body("", 1048576 + 1, 'x');
    require(send_response(server, 200, "OK", "", oversized, "", "") == KEEL_HTTP_TOO_LARGE,
            "reject body larger than the wire budget");
    free(oversized);
    keel_http_wire_destroy(server);
    close_peers(&peers);
}

typedef struct {
    int64_t server;
    const char* body;
    int64_t expected_size;
} large_response_t;

static void send_large_response(void* arg) {
    const large_response_t* response = arg;
    require(send_response(response->server, 200, "OK", "application/octet-stream", response->body, "", "") ==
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
    const int64_t server = open_wire(&peers.server, 0);
    const int64_t client = open_wire(&peers.client, 0);
    large_response_t response = {server, body, (int64_t)strlen(expected)};
    worker_t worker;
    start_worker(&worker, send_large_response, &response);
    expect_frame(client, expected, 1);
    join_worker(&worker);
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
    const char* raw = keel_http_wire_recv(wire, max_frame, 0);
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
    require(keel_http_wire_struct_size() < 512, "wire keeps only its small header and inline response head");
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
    require(frame_equals(keel_http_wire_recv(wire, max_frame, 0), frame), "oversized body arrives intact");
    require(keel_http_wire_buffer_capacity(wire) == 0,
            "grown buffer is freed after the complete frame is consumed");
    require(keel_http_buf_pool_stats().checked_out == 0, "oversized growth leaves no pooled lease");
    keel_http_wire_destroy(wire);
    close_peers(&peers);
    free(frame);
}

static void expect_timeout(int64_t wire) {
    const uint64_t start = keel_monotonic_now_ns();
    require(!keel_http_wire_recv(wire, max_frame, 0), "stalled read must fail");
    require(keel_http_wire_error(wire) == KEEL_HTTP_TIMED_OUT, "stalled read must time out");
    const uint64_t elapsed = keel_monotonic_now_ns() - start;
    require(elapsed >= second / 25 && elapsed < 2 * second, "read returned at its deadline");
}

static void test_timeout(bool partial_head) {
    peers_t peers = open_peers();
    const int64_t wire = open_wire(&peers.server, 0);
    keel_http_wire_timeouts(wire, second / 20, second);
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
    keel_http_wire_timeouts(wire, second, second / 20);
    expect_timeout(wire);
    keel_http_wire_destroy(wire);
    close_peers(&peers);
}

static void test_request_progress_timeout(const char* prefix) {
    peers_t peers = open_peers();
    const int64_t wire = open_wire(&peers.server, 0);
    keel_http_wire_timeouts(wire, 5 * second, 5 * second);
    require(keel_tcp_send_str(peers.client, prefix) > 0, "write partial request");
    expect_timeout(wire);
    require(keel_http_wire_buffer_capacity(wire) == 0, "timed-out frame returned its buffer");
    keel_http_wire_destroy(wire);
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
        "server.csr", "server.ext", "openssl.log"
    };
    char path[PATH_CAPACITY];
    for (size_t i = 0; i < sizeof(files) / sizeof(files[0]); ++i) {
        scratch_path(path, sizeof(path), files[i]);
        remove(path);
    }
#ifdef _WIN32
    RemoveDirectoryA(scratch_dir);
#else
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
    const uint64_t deadline = keel_monotonic_now_ns() + 5 * second;
    https_server_t server = {&peers.server, certs, deadline, trusted};
    worker_t worker;
    start_worker(&worker, serve_https, &server);

    const int64_t tls = keel_tls_connect_fd(peers.client, host, ca, deadline);
    if (trusted) {
        require(tls > 0, "verified TLS client handshake");
        const int64_t wire = open_wire(&peers.client, tls);
        send_frame(wire, request_pipeline);
        expect_frame(wire, HEAD_REPLY, 2);
        expect_frame(wire, NO_CONTENT_REPLY, 1);
        expect_frame(wire, CACHED_REPLY, 1);
        expect_frame(wire, CHUNKED_REPLY, 1);
        join_worker(&worker);
        keel_http_wire_destroy(wire);
    } else {
        require(tls == KEEL_TLS_VERIFICATION_FAILED, "verify client trust and hostname");
        join_worker(&worker);
    }
    close_peers(&peers);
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

static void test_idle_https_shutdown(const certs_t* certs) {
    const int64_t stop = open_shutdown();
    const int64_t listener = open_socket(keel_tcp_listen_loopback(0));
    int64_t socket = open_socket(keel_tcp_connect_loopback(keel_tcp_local_port(listener)));
    const uint64_t deadline = keel_monotonic_now_ns() + 5 * second;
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

int main(void) {
    test_chunk_codec();
    test_pipelined(chunked);
    test_fragmented_pipeline();
    test_rejection();
    test_response_writer_bytes();
    test_response_writer_rejects();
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
    test_drain_deadline();
    test_managed_wait_readable_shutdown();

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
        test_idle_https_shutdown(&certs);
    } else {
        puts("HTTPS skipped because the dynamic OpenSSL 3 backend is unavailable");
    }
    puts("HTTP framing and deadline tests passed");
    return EXIT_SUCCESS;
}
