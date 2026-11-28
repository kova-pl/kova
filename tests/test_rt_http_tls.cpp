#include "keel/runtime/rt_http_tls.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_io.h"
#include "keel/runtime/rt_tls_dyn.h"

#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <future>
#include <random>
#include <stdexcept>
#include <string>
#include <string_view>
#include <thread>

#include <utility>

namespace {

using namespace std::literals;
namespace fs = std::filesystem;

constexpr auto chunked = "POST / HTTP/1.1\r\nHost: localhost\r\nTransfer-Encoding: Chunked\r\n\r\n"
                         "3;tag=\"a\\\"b\"\r\none\r\n03\r\ntwo\r\n0\r\nX-Trace: done\r\n\r\n"sv;
constexpr auto fixed = "POST / HTTP/1.1\r\nHost: localhost\r\nContent-Length: 3\r\n\r\nend"sv;
constexpr uint64_t second = 1000000000;
constexpr int64_t max_frame = 1048576 + 32768;

void require(bool condition, const char* message) {
    if (!condition) throw std::runtime_error(message);
}

struct Socket {
    int64_t fd;
    explicit Socket(int64_t value) : fd(value) { require(fd >= 0, "open socket"); }
    ~Socket() { keel_tcp_close(fd); }
    Socket(const Socket&) = delete;
    Socket& operator=(const Socket&) = delete;
    int64_t release() { return std::exchange(fd, -1); }
};

struct Wire {
    int64_t handle;
    explicit Wire(Socket& socket, int64_t tls = 0)
        : handle(keel_http_wire_open(socket.release(), tls, nullptr)) {
        require(handle > 0, "open HTTP wire");
        keel_http_wire_timeouts(handle, second, second);
    }
    explicit Wire(int64_t peer, int64_t tls = 0) : handle(keel_http_wire_open_peer(peer, tls)) {
        require(handle > 0, "open managed HTTP wire");
        keel_http_wire_timeouts(handle, second, second);
    }
    ~Wire() { keel_http_wire_destroy(handle); }
    Wire(const Wire&) = delete;
    Wire& operator=(const Wire&) = delete;

    void expect(std::string_view expected, int32_t response = 0) const {
        const char* raw = keel_http_wire_recv(handle, max_frame, response);
        const bool equal = raw && std::string_view(raw) == expected;
        if (raw && *raw) std::free(const_cast<char*>(raw));
        require(equal, "unexpected HTTP frame");
    }
    void send(std::string_view bytes) const {
        require(keel_http_wire_send(handle, bytes.data(), bytes.size()) == static_cast<int64_t>(bytes.size()),
                "write HTTP frame");
    }
};

struct Peers {
    Socket listener{keel_tcp_listen_loopback(0)};
    Socket client{keel_tcp_connect_loopback(keel_tcp_local_port(listener.fd))};
    Socket server{keel_tcp_accept(listener.fd)};
};

/* The response writer and body-tail ABI live in rt_http_tls.c; the public
 * header is shared with other lanes, so declare the lane symbols here. */
extern "C" int64_t keel_http_wire_send_response(int64_t handle, int64_t status, const char* reason,
                                                const char* content_type, const char* body,
                                                int32_t keep_alive, int32_t head_only,
                                                const char* extra_headers, const char* allow);
extern "C" const char* keel_http_wire_tail(const char* text, int64_t start);

void test_chunk_codec() {
    char output[64];
    auto input = chunked.substr(chunked.find("\r\n\r\n") + 4);
    require(keel_http_chunk_decode(input.data(), input.size(), output, sizeof(output)) == 6,
            "decode multiple chunks with extensions and trailers");
    require(std::string_view(output, 6) == "onetwo", "decoded chunk bytes");
    require(keel_http_chunk_encode("hello", 5, output, sizeof(output)) == 15 &&
                std::string_view(output, 15) == "5\r\nhello\r\n0\r\n\r\n", "encode a chunked body");
    require(keel_http_chunk_encode("", 0, output, sizeof(output)) == 5 &&
                std::string_view(output, 5) == "0\r\n\r\n", "encode an empty chunked body");
}

void test_pipelined(bool fragmented) {
    Peers peers;
    Wire wire(peers.server);
    auto sender = std::async(std::launch::async, [&] {
        const std::string pipeline = std::string(chunked) + std::string(fixed);
        if (!fragmented) {
            require(keel_tcp_send_bytes(peers.client.fd, pipeline.data(), pipeline.size()) ==
                        static_cast<int64_t>(pipeline.size()), "write pipelined requests");
            return;
        }
        for (char byte : pipeline) {
            require(keel_tcp_send_bytes(peers.client.fd, &byte, 1) == 1, "write fragmented request");
            std::this_thread::sleep_for(std::chrono::microseconds(200));
        }
    });
    wire.expect(chunked);
    wire.expect(fixed);
    sender.get();
}

void reject(std::string_view bytes, int32_t expected, int64_t limit = max_frame) {
    Peers peers;
    Wire wire(peers.server);
    require(keel_tcp_send_bytes(peers.client.fd, bytes.data(), bytes.size()) ==
                static_cast<int64_t>(bytes.size()), "write rejected frame");
    keel_tcp_close(peers.client.release());
    require(!keel_http_wire_recv(wire.handle, limit, 0), "reject invalid frame");
    require(keel_http_wire_error(wire.handle) == expected, "specific framing error");
}

void test_rejection() {
    const std::string head = "POST / HTTP/1.1\r\nHost: localhost\r\n";
    const std::string te = "Transfer-Encoding: chunked\r\n";
    const std::string cl = "Content-Length: 0\r\n";
    reject(head + te + cl + "\r\n0\r\n\r\n", KEEL_HTTP_MALFORMED);
    reject(head + cl + te + "\r\n0\r\n\r\n", KEEL_HTTP_MALFORMED);
    reject(head + cl + cl + "\r\n", KEEL_HTTP_MALFORMED);
    reject(head + te + "\r\ng\r\n", KEEL_HTTP_MALFORMED);
    reject(head + te + "\r\n1\r\na\n0\r\n\r\n", KEEL_HTTP_MALFORMED);
    reject(head + te + "\r\n" + std::string("1\r\n\0\r\n0\r\n\r\n"sv), KEEL_HTTP_MALFORMED);
    reject(head + te + "\r\n0\r\n" + cl + "\r\n", KEEL_HTTP_MALFORMED);
    reject(head + te + "\r\n100001\r\n", KEEL_HTTP_TOO_LARGE);
    reject(chunked, KEEL_HTTP_TOO_LARGE, chunked.size() - 1);
    reject(head + te + "\r\n0\r\n", KEEL_HTTP_INCOMPLETE);
}

void test_response_writer_bytes() {
    auto check = [](std::string_view expected, int32_t parse_as, int64_t status, const char* reason,
                    const char* content_type, const char* body, int32_t keep_alive, int32_t head_only,
                    const char* extra, const char* allow) {
        Peers peers;
        Wire server(peers.server);
        Wire client(peers.client);
        const int64_t sent = keel_http_wire_send_response(server.handle, status, reason, content_type, body,
                                                          keep_alive, head_only, extra, allow);
        require(sent == static_cast<int64_t>(expected.size()), "response writer byte count");
        client.expect(expected, parse_as);
    };

    check("HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 5\r\n"
          "Connection: keep-alive\r\n\r\nhello"sv,
          1, 200, "OK", "text/plain", "hello", 1, 0, "", "");
    check("HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 5\r\n"
          "Connection: close\r\n\r\nhello"sv,
          1, 200, "OK", "text/plain", "hello", 0, 0, "", "");
    // HEAD keeps the advertised length but sends no body.
    check("HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 5\r\n"
          "Connection: keep-alive\r\n\r\n"sv,
          2, 200, "OK", "text/plain", "hello", 1, 1, "", "");
    check("HTTP/1.1 201 Created\r\nContent-Length: 0\r\nConnection: keep-alive\r\n\r\n"sv,
          1, 201, "Created", "", "", 1, 0, "", "");
    check("HTTP/1.1 204 No Content\r\nConnection: keep-alive\r\n\r\n"sv,
          1, 204, "No Content", "", "", 1, 0, "", "");
    check("HTTP/1.1 304 Not Modified\r\nConnection: keep-alive\r\n\r\n"sv,
          1, 304, "Not Modified", "", "", 1, 0, "", "");
    // 205 resets content but still frames an explicit zero length.
    check("HTTP/1.1 205 Reset Content\r\nContent-Length: 0\r\nConnection: keep-alive\r\n\r\n"sv,
          1, 205, "Reset Content", "", "", 1, 0, "", "");
    check("HTTP/1.1 405 Method Not Allowed\r\nContent-Type: text/plain\r\nContent-Length: 0\r\n"
          "X-Trace: abc\r\nAllow: GET, POST\r\nConnection: keep-alive\r\n\r\n"sv,
          1, 405, "Method Not Allowed", "text/plain", "", 1, 0, "X-Trace: abc\r\n", "GET, POST");
    // NULL optional fields default to empty strings instead of being rejected.
    check("HTTP/1.1 200 \r\nContent-Length: 0\r\nConnection: keep-alive\r\n\r\n"sv,
          1, 200, nullptr, nullptr, nullptr, 1, 0, nullptr, nullptr);
}

void test_response_writer_rejects() {
    Peers peers;
    Wire server(peers.server);
    const auto send = [&](int64_t status, const char* reason, const char* content_type, const char* body,
                          const char* extra, const char* allow) {
        return keel_http_wire_send_response(server.handle, status, reason, content_type, body, 1, 0, extra,
                                            allow);
    };
    require(send(200, "OK", "text/plain\r\nX-Evil: 1", "", "", "") == KEEL_HTTP_MALFORMED,
            "reject CRLF in content type");
    require(send(200, "OK", "text/plain", "", "", "GET\r\nX-Evil: 1") == KEEL_HTTP_MALFORMED,
            "reject CRLF in Allow");
    require(send(200, "OK", "text/plain", "", "X-Trace: 1\n", "") == KEEL_HTTP_MALFORMED,
            "reject bare LF in extra headers");
    require(send(200, "OK", "text/plain", "", "X-Trace: 1", "") == KEEL_HTTP_MALFORMED,
            "reject unterminated extra headers");
    require(send(200, "OK", "text/plain", "", "X-Trace: 1\rX-Evil: 2\r\n", "") == KEEL_HTTP_MALFORMED,
            "reject a bare CR inside extra headers");
    require(send(200, "OK", "text/plain", "", "X-Trace: 1\r\n\r\n", "") == KEEL_HTTP_MALFORMED,
            "reject an empty extra-header line");
    require(send(200, "OK", "text/plain", "", "\r\nX-Trace: 1\r\n", "") == KEEL_HTTP_MALFORMED,
            "reject a leading empty extra-header line");
    require(send(200, "OK", "text/plain", "", "MissingColon\r\n", "") == KEEL_HTTP_MALFORMED,
            "reject an extra-header line without a colon");
    require(send(200, "OK", "text/plain", "", ": value\r\n", "") == KEEL_HTTP_MALFORMED,
            "reject an empty extra-header name");
    require(send(200, "OK", "text/plain", "", "Bad Name: value\r\n", "") == KEEL_HTTP_MALFORMED,
            "reject whitespace in an extra-header name");
    require(send(200, "OK", "text/plain", "", "X-Trace: 1\r\nX-Other: 2\r\n", "") > 0,
            "accept well-formed extra headers");
    require(send(99, "OK", "", "", "", "") == KEEL_HTTP_MALFORMED, "reject low status");
    require(send(600, "OK", "", "", "", "") == KEEL_HTTP_MALFORMED, "reject high status");
    require(send(204, "No Content", "", "body", "", "") == KEEL_HTTP_MALFORMED,
            "reject body on no-content status");
    const std::string oversized(1048576 + 1, 'x');
    require(send(200, "OK", "", oversized.c_str(), "", "") == KEEL_HTTP_TOO_LARGE,
            "reject body larger than the wire budget");
}

void test_response_writer_large_body() {
    const std::string body(600 * 1024, 'a');
    const std::string expected =
        "HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nContent-Length: 614400\r\n"
        "Connection: keep-alive\r\n\r\n" +
        body;
    Peers peers;
    Wire server(peers.server);
    Wire client(peers.client);
    auto sender = std::async(std::launch::async, [&] {
        require(keel_http_wire_send_response(server.handle, 200, "OK", "application/octet-stream",
                                             body.c_str(), 1, 0, "", "") ==
                    static_cast<int64_t>(expected.size()),
                "send 600 KiB response");
    });
    client.expect(expected, 1);
    sender.get();
}

void test_wire_tail_aliases() {
    constexpr auto frame = "POST /x HTTP/1.1\r\nHost: localhost\r\nContent-Length: 5\r\n\r\nhello"sv;
    const int64_t offset = static_cast<int64_t>(frame.size() - 5);
    const char* tail = keel_http_wire_tail(frame.data(), offset);
    require(tail == frame.data() + offset, "tail aliases the received frame");
    require(std::string_view(tail) == "hello", "tail exposes the body bytes");
    require(*keel_http_wire_tail(frame.data(), static_cast<int64_t>(frame.size())) == '\0',
            "tail at the frame end is empty");
    require(*keel_http_wire_tail(frame.data(), static_cast<int64_t>(frame.size()) + 1) == '\0',
            "tail past the frame end is empty");

    Peers peers;
    Wire wire(peers.server);
    require(keel_tcp_send_bytes(peers.client.fd, fixed.data(), fixed.size()) ==
                static_cast<int64_t>(fixed.size()), "write fixed request");
    const char* raw = keel_http_wire_recv(wire.handle, max_frame, 0);
    require(raw != nullptr, "receive request frame");
    const size_t body_offset = std::string_view(raw).find("\r\n\r\n") + 4;
    const char* body = keel_http_wire_tail(raw, static_cast<int64_t>(body_offset));
    require(body == raw + body_offset, "parsed body aliases the receive buffer");
    require(std::string_view(body) == "end", "aliased body is exact");
    std::free(const_cast<char*>(raw));
}

void test_idle_wire_borrows_no_buffer() {
    Peers peers;
    Wire wire(peers.server);
    require(keel_http_wire_struct_size() < 512, "wire keeps only its small header and inline response head");
    require(keel_http_wire_buffer_capacity(wire.handle) == 0, "idle wire borrows no read buffer");
    const auto baseline = keel_http_buf_pool_stats();
    require(baseline.checked_out == 0, "pool starts with no borrowed buffers");

    std::atomic<bool> parked{false};
    auto waiter = std::async(std::launch::async, [&] {
        parked.store(true);
        return keel_http_wire_wait_readable(wire.handle);
    });
    while (!parked.load()) std::this_thread::yield();
    std::this_thread::sleep_for(std::chrono::milliseconds(20));
    const auto waiting = keel_http_buf_pool_stats();
    require(waiting.checked_out == 0 && keel_http_wire_buffer_capacity(wire.handle) == 0,
            "readiness wait parks without borrowing a 16 KiB buffer");

    require(keel_tcp_send_bytes(peers.client.fd, fixed.data(), fixed.size()) ==
                static_cast<int64_t>(fixed.size()), "wake blocked readiness wait");
    require(waiter.get() == 1, "client bytes make the wire readable");
    require(keel_http_wire_buffer_capacity(wire.handle) == 0,
            "readiness check itself does not allocate a read buffer");
    wire.expect(fixed);
    require(keel_http_wire_buffer_capacity(wire.handle) == 0,
            "consumed keep-alive frame returns its buffer immediately");
    require(keel_http_buf_pool_stats().checked_out == 0, "pool has no outstanding buffer after the exchange");
}

void test_oversized_body_grows_and_releases() {
    const std::string body(20000, 'a');
    const std::string frame = "POST / HTTP/1.1\r\nHost: localhost\r\nContent-Length: 20000\r\n\r\n" + body;
    Peers peers;
    Wire wire(peers.server);
    require(keel_tcp_send_bytes(peers.client.fd, frame.data(), frame.size()) ==
                static_cast<int64_t>(frame.size()), "write body larger than the pooled buffer");
    require(keel_http_wire_wait_readable(wire.handle) == 1, "oversized body becomes readable");
    require(keel_http_wire_buffer_capacity(wire.handle) == 0, "wait does not allocate before the read");
    const char* raw = keel_http_wire_recv(wire.handle, max_frame, 0);
    require(raw && std::string_view(raw) == frame, "oversized body arrives intact");
    std::free(const_cast<char*>(raw));
    require(keel_http_wire_buffer_capacity(wire.handle) == 0,
            "grown buffer is freed after the complete frame is consumed");
    require(keel_http_buf_pool_stats().checked_out == 0, "oversized growth leaves no pooled lease");
}

void expect_timeout(const Wire& wire, int32_t response = 0) {
    const auto start = keel_monotonic_now_ns();
    require(!keel_http_wire_recv(wire.handle, max_frame, response), "stalled read must fail");
    require(keel_http_wire_error(wire.handle) == KEEL_HTTP_TIMED_OUT, "stalled read must time out");
    const auto elapsed = keel_monotonic_now_ns() - start;
    require(elapsed >= second / 25 && elapsed < 2 * second, "read returned at its deadline");
}

void test_timeout(bool partial_head) {
    Peers peers;
    Wire wire(peers.server);
    keel_http_wire_timeouts(wire.handle, second / 20, second);
    if (partial_head) require(keel_tcp_send_str(peers.client.fd, "GET / HTTP/1.1\r\n") > 0, "start header");
    expect_timeout(wire);
}

void test_keep_alive_idle_timeout() {
    Peers peers;
    Wire wire(peers.server);
    require(keel_tcp_send_bytes(peers.client.fd, fixed.data(), fixed.size()) ==
                static_cast<int64_t>(fixed.size()), "start keep-alive exchange");
    wire.expect(fixed);
    keel_http_wire_timeouts(wire.handle, second, second / 20);
    expect_timeout(wire);
}

struct Shutdown {
    int64_t handle = keel_http_shutdown_open();
    Shutdown() { require(handle > 0, "open shutdown controller"); }
    ~Shutdown() { keel_http_shutdown_close(handle); }
    Shutdown(const Shutdown&) = delete;
    Shutdown& operator=(const Shutdown&) = delete;

    int64_t accept(const Socket& listener) const {
        auto peer = keel_http_shutdown_accept(handle, listener.fd);
        require(peer > 0, "accept before shutdown");
        return peer;
    }
};

void test_drain_deadline() {
    Shutdown stop;
    Socket listener(keel_tcp_listen_loopback(0));
    Socket client(keel_tcp_connect_loopback(keel_tcp_local_port(listener.fd)));
    {
        Wire wire(stop.accept(listener));
        require(keel_tcp_send_bytes(client.fd, fixed.data(), fixed.size()) ==
                    static_cast<int64_t>(fixed.size()), "start in-flight exchange");
        wire.expect(fixed);
        require(keel_http_wire_claim(wire.handle) == 1, "claim in-flight request");
        require(keel_http_shutdown_active(stop.handle) == 1, "count in-flight request");
        keel_http_shutdown_signal(stop.handle, static_cast<int64_t>(keel_monotonic_now_ns() + second / 20));
        require(keel_http_shutdown_accept(stop.handle, listener.fd) == 0, "stop admission immediately");
        require(keel_http_shutdown_wait(stop.handle) == KEEL_HTTP_TIMED_OUT, "bound the drain wait");
        require(keel_http_wire_send(wire.handle, "reply", 5) == KEEL_HTTP_IO_FAILED,
                "interrupt outstanding transport at the deadline");
    }
    require(keel_http_shutdown_active(stop.handle) == 0, "release aborted claim");
}

void test_managed_wait_readable_shutdown() {
    Shutdown stop;
    Socket listener(keel_tcp_listen_loopback(0));
    Socket client(keel_tcp_connect_loopback(keel_tcp_local_port(listener.fd)));
    {
        Wire wire(stop.accept(listener));
        require(keel_http_wire_buffer_capacity(wire.handle) == 0, "managed idle wire holds no buffer");
        std::atomic<bool> parked{false};
        auto waiter = std::async(std::launch::async, [&] {
            parked.store(true);
            return keel_http_wire_wait_readable(wire.handle);
        });
        while (!parked.load()) std::this_thread::yield();
        std::this_thread::sleep_for(std::chrono::milliseconds(20));
        keel_http_shutdown_signal(stop.handle, 0);
        require(waiter.get() == 0, "shutdown wakes a parked managed readiness wait as clean close");
    }
    require(keel_http_shutdown_wait(stop.handle) == 0, "closed idle peer drains without a buffer");
}

struct Scratch {
    fs::path path;
    Scratch() {
        std::random_device random;
        for (int attempt = 0; attempt < 8; ++attempt) {
            path = fs::temp_directory_path() / ("keel-http-tls-" + std::to_string(random()));
            if (fs::create_directory(path)) {
#ifndef _WIN32
                fs::permissions(path, fs::perms::owner_all);
#endif
                return;
            }
        }
        throw std::runtime_error("create TLS scratch directory");
    }
    ~Scratch() {
        std::error_code error;
        fs::remove_all(path, error);
    }
};

std::string shell_path(const fs::path& path) {
#ifdef _WIN32
    return "\"" + path.string() + "\"";
#else
    std::string result = "'";
    for (char byte : path.string()) result += byte == '\'' ? "'\\''" : std::string(1, byte);
    return result + "'";
#endif
}

struct Certs {
    std::string ca;
    std::string other;
    std::string cert;
    std::string key;
};

Certs issue_certs(const fs::path& dir) {
    std::string cli = "openssl";
#ifdef __APPLE__
    for (const char* candidate : {"/opt/homebrew/opt/openssl@3/bin/openssl",
                                  "/usr/local/opt/openssl@3/bin/openssl"}) {
        if (fs::exists(candidate)) { cli = candidate; break; }
    }
#endif
    auto config = dir / "server.ext";
    std::ofstream ext(config);
    ext << "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
           "extendedKeyUsage=serverAuth\nsubjectAltName=DNS:localhost\n";
    ext.close();
    require(ext.good(), "write test server extensions");
    const auto path = [&](const char* name) { return shell_path(dir / name); };
    const auto run = [&](const std::string& args) {
        const auto command = cli + " " + args + " >> " + path("openssl.log") + " 2>&1";
        if (std::system(command.c_str()) == 0) return;
        std::ifstream log(dir / "openssl.log");
        for (std::string line; std::getline(log, line);) std::fprintf(stderr, "%s\n", line.c_str());
        throw std::runtime_error("generate ephemeral HTTP TLS credentials");
    };
    const auto ca = [&](const char* cert, const char* key, const char* cn) {
        run(std::string("req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=") + cn +
            " -addext basicConstraints=critical,CA:TRUE -keyout " + path(key) + " -out " + path(cert));
    };
    ca("ca.pem", "ca.key", "KeelHTTP");
    ca("other.pem", "other.key", "KeelOther");
    run("req -new -newkey rsa:2048 -nodes -subj /CN=localhost -keyout " + path("server.key") +
        " -out " + path("server.csr"));
    run("x509 -req -set_serial 1 -days 1 -in " + path("server.csr") + " -CA " + path("ca.pem") +
        " -CAkey " + path("ca.key") + " -extfile " + shell_path(config) + " -out " + path("server.pem"));
    return {(dir / "ca.pem").string(), (dir / "other.pem").string(),
            (dir / "server.pem").string(), (dir / "server.key").string()};
}

void test_https(const Certs& certs, const char* host, const std::string& ca, bool trusted) {
    constexpr auto head = "HTTP/1.1 200 OK\r\nContent-Length: 99\r\n\r\n"sv;
    constexpr auto no_content = "HTTP/1.1 204 No Content\r\n\r\n"sv;
    constexpr auto cached = "HTTP/1.1 304 Not Modified\r\nTransfer-Encoding: chunked\r\n\r\n"sv;
    constexpr auto response = "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nok\r\n0\r\n\r\n"sv;
    constexpr auto binary = "\xff\0A"sv;
    constexpr auto binary_response = "HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\n"
                                     "Content-Length: 3\r\nConnection: keep-alive\r\n\r\n\xff\0A"sv;
    Peers peers;
    const auto deadline = keel_monotonic_now_ns() + 5 * second;
    auto server = std::async(std::launch::async, [&] {
        auto tls = keel_tls_accept_fd(peers.server.fd, certs.cert.c_str(), certs.key.c_str(), deadline);
        if (!trusted) {
            require(tls == KEEL_TLS_HANDSHAKE_FAILED, "peer rejected certificate");
            return;
        }
        require(tls > 0, "TLS server handshake");
        Wire wire(peers.server, tls);
        wire.expect(chunked);
        wire.expect(fixed);
        wire.send(std::string(head) + std::string(no_content) + std::string(cached) + std::string(response));
        wire.expect(fixed);
        const auto sent = keel_http_wire_send_response_bytes(wire.handle, 200, "OK", "application/octet-stream",
                                                            binary.data(), binary.size(), 1, 0, "", "");
        require(sent == static_cast<int64_t>(binary_response.size()), "send counted HTTPS response");
        keel_http_wire_timeouts(wire.handle, second, second / 20);
        expect_timeout(wire);
    });
    auto tls = keel_tls_connect_fd(peers.client.fd, host, ca.c_str(), deadline);
    if (trusted) {
        require(tls > 0, "verified TLS client handshake");
        Wire wire(peers.client, tls);
        wire.send(std::string(chunked) + std::string(fixed));
        wire.expect(head, 2);
        wire.expect(no_content, 1);
        wire.expect(cached, 1);
        wire.expect(response, 1);
        wire.send(fixed);
        std::string raw(binary_response.size(), '\0');
        size_t offset = 0;
        while (offset < raw.size()) {
            const auto n = keel_tls_read(tls, raw.data() + offset, raw.size() - offset, deadline);
            require(n > 0, "read counted HTTPS response");
            offset += static_cast<size_t>(n);
        }
        require(raw == binary_response, "HTTPS preserves binary body and length");
        server.get();
    } else {
        require(tls == KEEL_TLS_VERIFICATION_FAILED, "verify client trust and hostname");
        server.get();
    }
}

void test_idle_https_shutdown(const Certs& certs) {
    constexpr auto reply = "HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"sv;
    Shutdown stop;
    Socket listener(keel_tcp_listen_loopback(0));
    Socket socket(keel_tcp_connect_loopback(keel_tcp_local_port(listener.fd)));
    const auto deadline = keel_monotonic_now_ns() + 5 * second;
    auto server = std::async(std::launch::async, [&] {
        const auto peer = stop.accept(listener);
        const auto tls = keel_tls_accept_fd(keel_http_peer_fd(peer), certs.cert.c_str(), certs.key.c_str(), deadline);
        if (tls <= 0) keel_http_peer_close(peer);
        require(tls > 0, "managed TLS handshake");
        Wire wire(peer, tls);
        wire.expect(fixed);
        require(keel_http_wire_claim(wire.handle) == 1, "admit TLS request");
        wire.send(reply);
        // Stop can race final-response completion, which only affects
        // whether the connection enters its next idle read.
        if (keel_http_wire_complete(wire.handle)) wire.expect("");
    });
    const auto tls = keel_tls_connect_fd(socket.fd, "localhost", certs.ca.c_str(), deadline);
    require(tls > 0, "verified handshake for managed TLS");
    Wire client(socket, tls);
    client.send(fixed);
    client.expect(reply, 1);
    keel_http_shutdown_signal(stop.handle, static_cast<int64_t>(deadline));
    client.expect("", 1); // TLS read returns clean EOF only on close_notify.
    server.get();
    require(keel_http_shutdown_wait(stop.handle) == 0, "drain managed TLS");
    require(keel_http_shutdown_active(stop.handle) == 0, "no active TLS requests");
}

} // namespace

int main() {
    try {
        test_chunk_codec();
        test_pipelined(false);
        test_pipelined(true);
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
        test_drain_deadline();
        test_managed_wait_readable_shutdown();
        if (const char* disabled = std::getenv("KEEL_TLS_DISABLE"); disabled && std::string_view(disabled) == "1") {
            require(keel_tls_backend_status() == KEEL_TLS_BACKEND_UNAVAILABLE, "TLS disabled by environment");
            std::puts("HTTPS skipped with KEEL_TLS_DISABLE=1");
        } else if (keel_tls_backend_status() == KEEL_TLS_OK) {
            Scratch scratch;
            const auto certs = issue_certs(scratch.path);
            test_https(certs, "localhost", certs.ca, true);
            test_https(certs, "localhost", certs.other, false);
            test_https(certs, "wrong.localhost", certs.ca, false);
            test_idle_https_shutdown(certs);
        } else {
            std::puts("HTTPS skipped because the dynamic OpenSSL 3 backend is unavailable");
        }
        std::puts("HTTP framing and deadline tests passed");
        return 0;
    } catch (const std::exception& error) {
        std::fprintf(stderr, "FAIL: %s\n", error.what());
        return 1;
    }
}
